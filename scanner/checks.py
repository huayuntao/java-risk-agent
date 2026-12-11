"""规则层：在语法树上找候选位置，并收集“事实”（facts）供模型判断。规则只负责召回，不下最终结论。

规则 ID（三层分类：类别 / 子类 / 规则）：
    MQ.STREAM.ACK_KEY_MISMATCH      Stream 确认消息用的 key 和读取用的 key 不一致
    TX.LOCK.RELEASE_BEFORE_COMMIT   在 @Transactional 方法内部加锁和释放锁：锁先于事务提交释放
    TX.PROXY.SELF_INVOCATION        同类内部直接调用 @Transactional 方法：绕过代理，事务不生效
    TX.MISSING.MULTI_WRITE          扣库存和写订单在同一方法里，但整条调用路径上没有事务
    IDEMP.ONE_PER_USER.CHECK_THEN_INSERT  一人一单只靠“先查后插”，库表没有唯一索引
    CONC.THREADLOCAL.NOT_REMOVED    拦截器往 ThreadLocal 里放了用户信息，却从未（或不在 afterCompletion 里）清理
"""
from __future__ import annotations

import re

from javaindex import Repo, args_of, text, walk

WRITE_CALLS = {"save", "insert", "saveBatch", "insertOrder", "insertSelective"}
LOCK_CALLS = {"lock", "tryLock"}


def snippet(m, around=None, pad=3, max_lines=60):
    jf = m.cls.file
    if around is None:
        return jf.lines(m.line, min(m.end_line, m.line + max_lines))
    return jf.lines(max(around - pad, m.line), min(around + pad, m.end_line))


def cand(repo_id, rule, m, line, facts, code):
    return {"repo": repo_id, "rule": rule, "path": m.cls.file.rel, "line": line,
            "class": m.cls.name, "method": m.name, "facts": facts, "code": code}


# ---------------------------------------------------------------- MQ.STREAM.ACK_KEY_MISMATCH
def check_stream_ack(repo: Repo, rid: str):
    out = []
    for jf in repo.files:
        reads, acks = [], []
        for n in walk(jf.tree.root_node):
            if n.type != "method_invocation":
                continue
            name = text(n.child_by_field_name("name"))
            if name in ("create", "fromStart", "latest") and text(n.child_by_field_name("object")) == "StreamOffset":
                a = args_of(n)
                if a:
                    m = repo.method_of(n)
                    reads.append((repo.resolve_str(a[0], m), text(a[0]), n.start_point[0] + 1))
            elif name == "acknowledge":
                a = args_of(n)
                m = repo.method_of(n)
                if m is not None:
                    acks.append((n, a, m))
        if not reads:
            continue
        read_keys = {k for k, _, _ in reads if k is not None}
        for n, a, m in acks:
            line = n.start_point[0] + 1
            if len(a) >= 3:
                key_expr = text(a[0])
                key = repo.resolve_str(a[0], m)
                if key is not None and read_keys and key not in read_keys:
                    out.append(cand(rid, "MQ.STREAM.ACK_KEY_MISMATCH", m, line, {
                        "read_keys": sorted(read_keys), "ack_key": key, "ack_key_expr": key_expr,
                        "read_sites": [l for _, _, l in reads],
                    }, snippet(m)))
    return out


# ---------------------------------------------------------------- 事务相关
def _calls_named(m, names):
    return [n for n in m.invocations() if text(n.child_by_field_name("name")) in names]


def _has_sync(m):
    b = m.body
    return b is not None and any(n.type == "synchronized_statement" for n in walk(b))


def check_tx(repo: Repo, rid: str):
    out = []
    for c in repo.classes():
        top = c.top()
        tx_methods = [m for m in c.methods if "Transactional" in m.annotations]
        # TX.LOCK.RELEASE_BEFORE_COMMIT
        for m in c.methods:
            if not m.is_transactional():
                continue
            locks = _calls_named(m, LOCK_CALLS)
            unlocks = _calls_named(m, {"unlock"})
            if _has_sync(m) or (locks and unlocks):
                line = (unlocks[0].start_point[0] + 1) if unlocks else m.line
                out.append(cand(rid, "TX.LOCK.RELEASE_BEFORE_COMMIT", m, line, {
                    "lock_kind": "synchronized" if _has_sync(m) else "lock/unlock",
                    "tx_on": "method" if "Transactional" in m.annotations else "class",
                }, snippet(m)))
        # TX.PROXY.SELF_INVOCATION：同一个顶层类（包括内部类）里直接调用
        for t in tx_methods:
            for cc in [x for x in repo.classes() if x.top() is top]:
                for m in cc.methods:
                    if m is t:
                        continue
                    for n in m.invocations():
                        if text(n.child_by_field_name("name")) != t.name or len(args_of(n)) != t.params:
                            continue
                        obj = n.child_by_field_name("object")
                        if obj is None or text(obj) in ("this", f"{top.name}.this"):
                            out.append(cand(rid, "TX.PROXY.SELF_INVOCATION", m, n.start_point[0] + 1, {
                                "callee": f"{c.name}.{t.name}", "caller": f"{cc.name}.{m.name}",
                                "caller_transactional": m.is_transactional(),
                                "callee_visibility": sorted(t.modifiers & {"public", "private", "protected"}),
                            }, snippet(m) + "\n----- 被调用的事务方法 -----\n" + snippet(t, max_lines=15)))
        # TX.MISSING.MULTI_WRITE：扣库存 + 写订单，路径上没有事务
        for m in c.methods:
            if m.is_transactional() or m.body is None:
                continue
            body = text(m.body)
            deduct = re.search(r"stock\s*-\s*1|stock\s*=\s*stock|decreaseStock|deductStock", body)
            writes = _calls_named(m, WRITE_CALLS)
            if not (deduct and writes):
                continue
            callers = []
            for cc in [x for x in repo.classes() if x.top() is top]:
                for mm in cc.methods:
                    for n in mm.invocations():
                        if text(n.child_by_field_name("name")) == m.name and mm is not m:
                            callers.append((mm, text(n.child_by_field_name("object"))))
            via_proxy_tx = any(mm.is_transactional() for mm, obj in callers)
            if not via_proxy_tx:
                out.append(cand(rid, "TX.MISSING.MULTI_WRITE", m, m.line, {
                    "writes": sorted({text(n.child_by_field_name("name")) for n in writes}),
                    "callers": [f"{mm.cls.name}.{mm.name}(obj={obj or 'this'})" for mm, obj in callers][:5],
                }, snippet(m)))
    return out


# ---------------------------------------------------------------- IDEMP.ONE_PER_USER.CHECK_THEN_INSERT
UNIQUE_RE = re.compile(r"unique\s+(?:key|index)?[^;\n]*\(([^)]*)\)", re.I)


def unique_indexes(repo: Repo, table_hint="voucher_order"):
    found = []
    for rel, sql in repo.sql.items():
        for m in re.finditer(r"create\s+table[^`(]*`?(\w+)`?\s*\((.*?)\)\s*engine", sql, re.I | re.S):
            if table_hint in m.group(1).lower():
                for u in UNIQUE_RE.finditer(m.group(2)):
                    found.append((rel, m.group(1), u.group(1).replace("`", "").replace(" ", "")))
        for m in re.finditer(r"alter\s+table\s+`?(\w+)`?\s+add\s+(?:constraint\s+\w+\s+)?unique[^;]*\(([^)]*)\)", sql, re.I):
            if table_hint in m.group(1).lower():
                found.append((rel, m.group(1), m.group(2).replace("`", "").replace(" ", "")))
        for m in re.finditer(r"create\s+unique\s+index\s+\w+\s+on\s+`?(\w+)`?\s*\(([^)]*)\)", sql, re.I):
            if table_hint in m.group(1).lower():
                found.append((rel, m.group(1), m.group(2).replace("`", "").replace(" ", "")))
    return found


def check_one_per_user(repo: Repo, rid: str):
    out = []
    uniq = unique_indexes(repo)
    uniq_ok = any("user_id" in cols and "voucher_id" in cols for _, _, cols in uniq)
    lua_dedupe = any(re.search(r"sismember|sadd", s, re.I) for s in repo.lua.values())
    for m in repo.methods():
        if m.body is None:
            continue
        counts = [n for n in m.invocations() if text(n.child_by_field_name("name")) in ("count", "selectCount", "exists")]
        q = [n for n in counts if re.search(r"user_?id|getUserId", text(n), re.I) and re.search(r"voucher_?id|getVoucherId", text(n), re.I)]
        if not q:
            continue
        writes = [n for n in _calls_named(m, WRITE_CALLS) if n.start_byte > q[0].start_byte]
        if not writes:
            continue
        out.append(cand(rid, "IDEMP.ONE_PER_USER.CHECK_THEN_INSERT", m, q[0].start_point[0] + 1, {
            "unique_index_on_user_voucher": uniq_ok, "unique_indexes_seen": uniq[:3],
            "lock_in_method": _has_sync(m) or bool(_calls_named(m, LOCK_CALLS)),
            "method_transactional": m.is_transactional(),
            "lua_redis_dedupe_present": lua_dedupe, "lua_files_seen": len(repo.lua),
            "sql_files_seen": len(repo.sql),
        }, snippet(m)))
    return out


# ---------------------------------------------------------------- CONC.THREADLOCAL.NOT_REMOVED
def check_threadlocal(repo: Repo, rid: str):
    out = []
    holders = {}  # 类名 -> (setter 方法名集合, remover 方法名集合)
    for c in repo.classes():
        tl_fields = [f for f, (t, _) in c.fields.items() if re.match(r"(Inheritable|Transmittable)?ThreadLocal\b", t)]
        if not tl_fields:
            continue
        setters, removers = set(), set()
        for m in c.methods:
            for n in m.invocations():
                obj = text(n.child_by_field_name("object")).split(".")[-1]
                nm = text(n.child_by_field_name("name"))
                if obj in tl_fields and nm == "set":
                    setters.add(m.name)
                elif obj in tl_fields and nm == "remove":
                    removers.add(m.name)
        holders[c.name] = (setters, removers)
    if not holders:
        return out
    set_sites, remove_sites = [], []
    for m in repo.methods():
        for n in m.invocations():
            obj = text(n.child_by_field_name("object"))
            nm = text(n.child_by_field_name("name"))
            if obj in holders and m.cls.name != obj:
                if nm in holders[obj][0]:
                    set_sites.append((m, n, obj))
                elif nm in holders[obj][1]:
                    remove_sites.append((m, n, obj))
    for m, n, holder in set_sites:
        is_interceptor = "HandlerInterceptor" in m.cls.interfaces or "HandlerInterceptor" in m.cls.superclass
        if not is_interceptor and "Filter" not in m.cls.interfaces + m.cls.superclass:
            continue
        rs = [(rm.name, rm.cls.name) for rm, _, h in remove_sites if h == holder]
        in_after = [x for x in rs if x[0] in ("afterCompletion", "doFilter")]
        if in_after:
            continue
        out.append(cand(rid, "CONC.THREADLOCAL.NOT_REMOVED", m, n.start_point[0] + 1, {
            "holder": holder, "setter_call": text(n.child_by_field_name("name")),
            "holder_has_remove_method": bool(holders[holder][1]),
            "remove_call_sites": [f"{c}.{mn}" for mn, c in rs][:5],
        }, snippet(m)))
    return out


ALL_CHECKS = [check_stream_ack, check_tx, check_one_per_user, check_threadlocal]


def scan(repo_dir, repo_id):
    repo = Repo(repo_dir)
    out = []
    for chk in ALL_CHECKS:
        out += chk(repo, repo_id)
    return repo, out
