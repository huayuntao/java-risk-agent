"""注入 bug（变异测试）：在原本写对的代码上注入已知 bug，估计“规则层 + Agent”的真实召回。

用法：python -I build_mutants.py <manifest.tsv> <仓库目录> <输出目录> [--per-op 12] [--seed 20261210] [--survey]

变异算子、选点条件和抽样方式见 PROTOCOL.md（在跑任何判定之前定稿）。
选点条件故意比规则宽：规则只认特定写法，选点按“语义上是这类 bug”来找，规则没覆盖到的写法会如实算作漏报。
每个变异体是原仓库文本文件的一份拷贝，只注入一处语义错误；不编译、不运行。
输出：<输出目录>/repos/<变异体 id>/、<输出目录>/mutants.jsonl（目标位置、期望规则、unified diff）。
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import random
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "scanner"))
from checks import unique_indexes  # noqa: E402
from javaindex import Repo, args_of, text, walk  # noqa: E402

COPY_EXT = {".java", ".xml", ".yml", ".yaml", ".properties", ".sql", ".lua"}
COPY_SKIP = {"target", "build", ".git", "node_modules", ".idea"}
WRITE_RE = re.compile(r"^(save|saveBatch|insert\w*|update\w*|remove\w*|delete\w*)$")
NOT_DB_RE = re.compile(r"redis|Redis|cache|Cache|opsFor|[tT]emplate|[lL]ock|Holder|Context|[mM]ap\b|[lL]ist\b|[sS]et\b")
LOCK_CALLS = {"lock", "tryLock", "setIfAbsent", "acquire"}


# ---------------------------------------------------------------- 通用工具
def name_of(n):
    return text(n.child_by_field_name("name"))


def obj_of(n):
    return text(n.child_by_field_name("object"))


def stmt_of(n):
    p = n
    while p is not None and not (p.type.endswith("_statement") or p.type == "local_variable_declaration"):
        p = p.parent
    return p


def norm(s: str) -> str:
    s = re.sub(r"//[^\n]*|/\*.*?\*/", "", s, flags=re.S)
    return re.sub(r"\s+", "", s)


def delete_span(src: bytes, start: int, end: int) -> tuple[int, int]:
    """删除一条语句：如果它独占一行（允许行尾注释），连同整行和紧挨在上面的纯注释行一起删，避免留下“注释说要清理、代码却没有”的痕迹。"""
    ls = src.rfind(b"\n", 0, start) + 1
    le = src.find(b"\n", end)
    le = len(src) if le == -1 else le + 1
    rest = src[end:le].strip()
    if src[ls:start].strip() != b"" or (rest and not rest.startswith(b"//")):
        return start, end
    while ls > 0:
        pls = src.rfind(b"\n", 0, ls - 1) + 1
        if src[pls:ls].strip().startswith(b"//"):
            ls = pls
        else:
            break
    return ls, le


def indent_at(src: bytes, pos: int) -> bytes:
    ls = src.rfind(b"\n", 0, pos) + 1
    return src[ls:pos] if src[ls:pos].strip() == b"" else b""


def ensure_import(src: bytes, fqcn: str) -> list:
    simple = fqcn.rsplit(".", 1)
    if re.search(rb"import\s+" + re.escape(fqcn.encode()) + rb"\s*;", src) or \
            re.search(rb"import\s+" + re.escape(simple[0].encode()) + rb"\.\*\s*;", src):
        return []
    last = None
    for m in re.finditer(rb"^import\s[^;]+;[^\n]*\n", src, re.M):
        last = m
    pos = last.end() if last else (re.search(rb"^package\s[^;]+;[^\n]*\n", src, re.M) or re.match(b"", src)).end()
    return [(pos, pos, f"import {fqcn};\n".encode())]


def externally_called(repo: Repo, m) -> bool:
    """有别的顶层类（例如 Controller）通过对象调用它：这样它上面的 @Transactional 才经过代理、才会生效。"""
    top = m.cls.top()
    for mm in repo.methods():
        if mm.cls.top() is top:
            continue
        for n in mm.invocations():
            if name_of(n) == m.name and len(args_of(n)) == m.params and n.child_by_field_name("object") is not None:
                return True
    return False


def site(op, family, expect, jf, edits, targets, note):
    return {"op": op, "family": family, "expect_rule": expect, "edits": {jf.rel: edits}, "targets": targets, "note": note}


def tgt(m):
    return {"path": m.cls.file.rel, "class": m.cls.name, "method": m.name}


# ---------------------------------------------------------------- 规则内：M1 删掉 ThreadLocal 清理
CLEAN_METHODS = {"afterCompletion", "doFilter", "doFilterInternal", "postHandle"}
ENTRY_METHODS = {"preHandle", "doFilter", "doFilterInternal"}


def op_tl_drop_remove(repo: Repo):
    if not any(re.match(r"(Inheritable|Transmittable)?ThreadLocal\b", t) for c in repo.classes() for t, _ in c.fields.values()):
        return []
    removes, sets = {}, {}
    for m in repo.methods():
        if m.body is None:
            continue
        for n in m.invocations():
            o, nm = obj_of(n), name_of(n)
            if not o:
                continue
            if m.name in CLEAN_METHODS and re.match(r"(remove|clear)", nm, re.I):
                st = n.parent
                if st is not None and st.type == "expression_statement":
                    removes.setdefault(o, []).append((m, st))
            if m.name in ENTRY_METHODS and re.match(r"(set|save|put)", nm, re.I):
                sets.setdefault(o, []).append(m)
    # 持有者 = 项目里声明了 ThreadLocal 字段的类，或者 ThreadLocal 字段本身（排除 MDC 这类日志上下文）
    tl_owners = set()
    for c in repo.classes():
        tl = [f for f, (t, _) in c.fields.items() if re.match(r"(Inheritable|Transmittable)?ThreadLocal\b", t)]
        if tl:
            tl_owners.add(c.name)
            tl_owners.update(tl)
    out = []
    for holder, rs in removes.items():
        if holder not in sets or holder.split(".")[-1] not in tl_owners:
            continue
        by_file = {}
        for m, st in rs:
            by_file.setdefault(m.cls.file.rel, (m.cls.file, []))[1].append(st)
        edits = {rel: [delete_span(jf.src, st.start_byte, st.end_byte) + (b"",) for st in sts] for rel, (jf, sts) in by_file.items()}
        out.append({"op": "M1_TL_DROP_REMOVE", "family": "in_rule", "expect_rule": "CONC.THREADLOCAL.NOT_REMOVED",
                    "edits": edits, "targets": [tgt(m) for m in sets[holder]],
                    "note": f"删掉 {holder} 在 afterCompletion/doFilter 里的全部清理调用（{len(rs)} 处）"})
    return out


# ---------------------------------------------------------------- 规则内：M2 绕过代理调用事务方法
def op_tx_proxy_bypass(repo: Repo):
    out = []
    for jf in repo.files:
        tops = [c for c in jf.classes if c.outer is None and "Transactional" not in c.annotations]
        for top in tops:
            fam = [c for c in jf.classes if c.top() is top]
            tx = {m.name: m for c in fam for m in c.methods if "Transactional" in m.annotations and "private" not in m.modifiers}
            if not tx:
                continue
            proxy_vars, assigns = set(), []
            for n in walk(top.node):
                if n.type in ("variable_declarator", "assignment_expression"):
                    val = n.child_by_field_name("value") if n.type == "variable_declarator" else n.child_by_field_name("right")
                    if val is not None and "AopContext.currentProxy()" in text(val):
                        lhs = n.child_by_field_name("name") if n.type == "variable_declarator" else n.child_by_field_name("left")
                        v = text(lhs).split(".")[-1]
                        proxy_vars.add(v)
                        assigns.append((v, stmt_of(n) if n.type == "assignment_expression" else n.parent))
            if not proxy_vars:
                continue
            edits, targets, uses_left = [], [], {v: 0 for v in proxy_vars}
            for c in fam:
                for m in c.methods:
                    for n in m.invocations():
                        o = obj_of(n).split(".")[-1]
                        if o not in proxy_vars:
                            continue
                        callee = tx.get(name_of(n))
                        if callee is None or len(args_of(n)) != callee.params or m.is_transactional():
                            uses_left[o] += 1
                            continue
                        rep = b"this." if c is top else b""
                        edits.append((n.child_by_field_name("object").start_byte, n.child_by_field_name("name").start_byte, rep))
                        targets.append(tgt(m))
            if not edits:
                continue
            for v, st in assigns:  # 代理变量不再被使用时，把获取代理那一行也删掉，和“从没写过代理”的真实错误一致
                if uses_left[v] == 0 and st is not None and st.type in ("expression_statement", "local_variable_declaration"):
                    edits.append(delete_span(jf.src, st.start_byte, st.end_byte) + (b"",))
            out.append(site("M2_TX_PROXY_BYPASS", "in_rule", "TX.PROXY.SELF_INVOCATION", jf, edits, targets,
                            f"把 {len(targets)} 处通过 AopContext 代理调用事务方法改成直接调用"))
    return out


# ---------------------------------------------------------------- 规则内：M3 给持锁方法加上 @Transactional（锁先于提交释放）
def _holds_lock(m):
    if any(n.type == "synchronized_statement" for n in walk(m.body)):
        return True
    return any(name_of(n) in LOCK_CALLS for n in m.invocations())


def _writes_db(m, tx_names):
    for n in m.invocations():
        nm, o = name_of(n), obj_of(n)
        if nm in tx_names:
            return True
        if WRITE_RE.match(nm) and not NOT_DB_RE.search(o or ""):
            return True
    return False


def op_tx_on_lock_holder(repo: Repo):
    out = []
    for m in repo.methods():
        c = m.cls
        if m.body is None or m.is_transactional() or {"private", "static"} & m.modifiers or c.node.type != "class_declaration":
            continue
        if not _holds_lock(m):
            continue
        tx_names = {x.name for cc in repo.classes() if cc.top() is c.top() for x in cc.methods if x.is_transactional()}
        if not _writes_db(m, tx_names) or not externally_called(repo, m):
            continue
        src = m.cls.file.src
        ind = indent_at(src, m.node.start_byte)
        edits = [(m.node.start_byte, m.node.start_byte, b"@Transactional\n" + ind)]
        edits += ensure_import(src, "org.springframework.transaction.annotation.Transactional")
        out.append(site("M3_TX_ON_LOCK_HOLDER", "in_rule", "TX.LOCK.RELEASE_BEFORE_COMMIT", m.cls.file, edits, [tgt(m)],
                        f"给持锁并写库的 {c.name}.{m.name} 加 @Transactional：锁在 finally 里释放时外层事务还没提交"))
    return out


# ---------------------------------------------------------------- 规则内：M4 XACK 用错 stream key
def op_ack_wrong_key(repo: Repo):
    out = []
    for jf in repo.files:
        reads, acks = [], []
        for n in walk(jf.tree.root_node):
            if n.type != "method_invocation":
                continue
            nm = name_of(n)
            if nm in ("create", "fromStart", "latest") and obj_of(n) == "StreamOffset" and args_of(n):
                reads.append(n)
            elif nm == "acknowledge" and len(args_of(n)) >= 3:
                acks.append(n)
        if not reads or not acks:
            continue
        read_txt = {text(args_of(r)[0]) for r in reads}
        read_val = {repo.resolve_str(args_of(r)[0], repo.method_of(r)) for r in reads} - {None}
        edits, targets = [], []
        for a in acks:
            k = args_of(a)[0]
            kv = repo.resolve_str(k, repo.method_of(a))
            if text(k) not in read_txt and (kv is None or kv not in read_val):
                continue  # 原来就不一致（已经是 bug）或者判断不了，跳过
            wrong = '"stream.order"' if "s1" in read_val else '"s1"'
            edits.append((k.start_byte, k.end_byte, wrong.encode()))
            m = repo.method_of(a)
            if m is not None:
                targets.append(tgt(m))
        if edits:
            out.append(site("M4_ACK_WRONG_KEY", "in_rule", "MQ.STREAM.ACK_KEY_MISMATCH", jf, edits, targets,
                            f"把 {len(edits)} 处 acknowledge 的 stream key 改成另一个 key（复制示例代码时常见的错误）"))
    return out


# ---------------------------------------------------------------- 规则内：M5 去掉多次写库方法上的 @Transactional
def op_tx_drop(repo: Repo):
    out = []
    callers_tx = {}
    bare_callers = {}
    for mm in repo.methods():
        for n in mm.invocations():
            nm = name_of(n)
            callers_tx.setdefault(nm, []).append(mm.is_transactional())
            o = n.child_by_field_name("object")
            if o is None or text(o) == "this":
                bare_callers.setdefault((mm.cls.top().name, nm), []).append(mm)
    for m in repo.methods():
        c = m.cls
        if m.body is None or "Transactional" not in m.annotations or "Transactional" in c.annotations or "private" in m.modifiers:
            continue
        stmts = {stmt_of(n).start_byte for n in m.invocations()
                 if WRITE_RE.match(name_of(n)) and not NOT_DB_RE.search(obj_of(n) or "") and stmt_of(n) is not None}
        if len(stmts) < 2:
            continue
        calls = callers_tx.get(m.name, [])
        if not calls or any(calls) or (c.top().name, m.name) in bare_callers:
            continue  # 没人调用 / 调用方本身有事务（去掉也不是 bug）/ 原来就被 this 调用（原代码已经是 bug）
        ann = next(a for x in m.node.children if x.type == "modifiers" for a in x.children
                   if a.type in ("marker_annotation", "annotation") and text(a.child_by_field_name("name")).split(".")[-1] == "Transactional")
        body = text(m.body)
        deduct = re.search(r"stock\s*-\s*\d|stock\s*=\s*stock|getStock\(\)\s*-|(decrease|deduct|reduce|minus|decr)\w*stock|stock\w*(decrease|deduct|reduce|minus|decr)",
                           body, re.I)
        inserts = any(re.match(r"save|insert", name_of(n)) for n in m.invocations())
        op = "M5a_TX_DROP_STOCK" if deduct and inserts else "M5b_TX_DROP_MULTI_WRITE"  # a：扣库存 + 写订单（规则声称覆盖的场景）
        out.append(site(op, "in_rule", "TX.MISSING.MULTI_WRITE", c.file,
                        [delete_span(c.file.src, ann.start_byte, ann.end_byte) + (b"",)], [tgt(m)],
                        f"去掉 {c.name}.{m.name} 上的 @Transactional（方法里有 {len(stmts)} 条写库语句）"))
    return out


# ---------------------------------------------------------------- 规则外：O1 分布式锁释放时不校验持有者
def op_unlock_no_owner(repo: Repo):
    out = []
    for c in repo.classes():
        meths = {m.name: m for m in c.methods}
        tl, ul = meths.get("tryLock"), meths.get("unlock")
        if tl is None or ul is None or tl.body is None or ul.body is None:
            continue
        sa = [n for n in tl.invocations() if name_of(n) == "setIfAbsent"]
        if not sa:
            continue
        ub = text(ul.body)
        if not re.search(r"equals|execute", ub):
            continue
        key = text(args_of(sa[0])[0])
        locals_tl = set(tl.locals())
        if any(tok in locals_tl for tok in re.findall(r"[A-Za-z_]\w*", key)):
            continue  # key 用到了 tryLock 的局部变量，在 unlock 里写不出同样的表达式
        tmpl = obj_of(sa[0]).split(".")[0]
        ind = indent_at(c.file.src, ul.node.start_byte)
        body = b"{\n" + ind + b"    " + f"{tmpl}.delete({key});".encode() + b"\n" + ind + b"}"
        out.append(site("O1_UNLOCK_NO_OWNER_CHECK", "out_of_rule", None, c.file,
                        [(ul.body.start_byte, ul.body.end_byte, body)], [tgt(ul), tgt(tl)],
                        f"{c.name}.unlock 改成直接删 key，不再校验锁是不是自己的"))
    return out


# ---------------------------------------------------------------- 规则外：O2 SETNX 加锁不设过期时间
def op_lock_no_ttl(repo: Repo):
    out = []
    for m in repo.methods():
        if m.body is None:
            continue
        for n in m.invocations():
            if name_of(n) != "setIfAbsent" or len(args_of(n)) < 3:
                continue
            a = args_of(n)
            if not (re.search(r"lock", m.name, re.I) or re.search(r"lock", text(a[0]), re.I)):
                continue
            al = n.child_by_field_name("arguments")
            out.append(site("O2_LOCK_NO_TTL", "out_of_rule", None, m.cls.file,
                            [(al.start_byte, al.end_byte, f"({text(a[0])}, {text(a[1])})".encode())], [tgt(m)],
                            f"{m.cls.name}.{m.name} 的 setIfAbsent 去掉过期时间"))
    return out


# ---------------------------------------------------------------- 规则外：O3 先删缓存再更新数据库
def top_call(st):
    if st.type != "expression_statement" or not st.named_children or st.named_children[0].type != "method_invocation":
        return None
    return st.named_children[0]


def op_cache_delete_first(repo: Repo):
    out = []
    for m in repo.methods():
        if m.body is None:
            continue
        for blk in (n for n in walk(m.body) if n.type == "block"):
            kids = [k for k in blk.named_children if k.type not in ("line_comment", "block_comment")]
            for s1, s2 in zip(kids, kids[1:]):
                i1, i2 = top_call(s1), top_call(s2)  # 只看语句本身那次调用，不看回调 / 匿名类里面的调用
                if i1 is None or i2 is None:
                    continue
                db_upd = re.match(r"update", name_of(i1)) and not NOT_DB_RE.search(obj_of(i1) or "")
                cache_del = name_of(i2) == "delete" and re.search(r"redis|Redis|[tT]emplate|cache|Cache", obj_of(i2) or "")
                if not (db_upd and cache_del):
                    continue
                src = m.cls.file.src
                a, b = delete_span(src, s1.start_byte, s1.end_byte), delete_span(src, s2.start_byte, s2.end_byte)
                t1, t2 = src[s1.start_byte:s1.end_byte], src[s2.start_byte:s2.end_byte]
                if a == (s1.start_byte, s1.end_byte) or b == (s2.start_byte, s2.end_byte):
                    continue  # 不是独占一行的语句，交换后格式会乱，跳过
                # 连同上面的注释一起换走（注释不跟着走会出现“注释写更新、代码在删缓存”的痕迹），注释直接去掉
                edits = [(a[0], a[1], indent_at(src, s1.start_byte) + t2 + b"\n"),
                         (b[0], b[1], indent_at(src, s2.start_byte) + t1 + b"\n")]
                out.append(site("O3_CACHE_DELETE_FIRST", "out_of_rule", None, m.cls.file, edits, [tgt(m)],
                                f"{m.cls.name}.{m.name} 改成先删缓存、再更新数据库"))
    return out


# ---------------------------------------------------------------- 规则外：O4 synchronized 锁的字符串没有 intern
def op_sync_not_interned(repo: Repo):
    out = []
    uniq_ok = any("user_id" in cols and "voucher_id" in cols for _, _, cols in unique_indexes(repo))
    if uniq_ok:
        return out  # 有唯一索引兜底，锁失效也不会重复下单
    for m in repo.methods():
        if m.body is None:
            continue
        for s in (n for n in walk(m.body) if n.type == "synchronized_statement"):
            lock = next((k for k in s.named_children if k.type == "parenthesized_expression"), None)
            if lock is None or not text(lock).replace(" ", "").endswith(".intern())"):
                continue
            if not externally_called(repo, m):
                continue
            t = text(lock)
            i = t.rfind(".intern()")
            new = (t[:i] + t[i + len(".intern()"):]).encode()
            inner = [tgt(m)]
            blk = s.child_by_field_name("body") or s.named_children[-1]
            callee = {name_of(n) for n in walk(blk) if n.type == "method_invocation"}
            inner += [tgt(x) for x in m.cls.methods if x.name in callee and x is not m]
            out.append(site("O4_SYNC_NOT_INTERNED", "out_of_rule", None, m.cls.file,
                            [(lock.start_byte, lock.end_byte, new)], inner,
                            f"{m.cls.name}.{m.name} 的 synchronized 去掉 intern()：每次 toString() 都是新对象，锁不住"))
    return out


OPS = [op_tl_drop_remove, op_tx_proxy_bypass, op_tx_on_lock_holder, op_ack_wrong_key, op_tx_drop,
       op_unlock_no_owner, op_lock_no_ttl, op_cache_delete_first]  # O4 只在 1 个仓库里有活代码，调查后去掉


# ---------------------------------------------------------------- 应用变异
def apply(src: bytes, edits) -> bytes:
    for s, e, new in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
        src = src[:s] + new + src[e:]
    return src


def edited_methods_text(repo: Repo, st) -> str:
    """去重键：被改动的方法（原文，去掉注释和空白）。不同学生照抄的同一份教程代码只保留一个。"""
    parts = []
    for rel, edits in st["edits"].items():
        jf = next(f for f in repo.files if f.rel == rel)
        for m in (x for c in jf.classes for x in c.methods):
            if any(m.node.start_byte <= s <= m.node.end_byte for s, _, _ in edits):
                parts.append(norm(text(m.node)))
    return st["op"] + "|" + "|".join(sorted(set(parts)))


def copy_repo(src_dir: Path, dst: Path):
    for p in src_dir.rglob("*"):
        if p.is_file() and p.suffix.lower() in COPY_EXT and not (COPY_SKIP & set(p.relative_to(src_dir).parts)):
            q = dst / p.relative_to(src_dir)
            q.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, q)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("repos")
    ap.add_argument("out")
    ap.add_argument("--per-op", type=int, default=12)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--survey", action="store_true", help="只统计每个算子能找到多少个点，不生成变异体")
    a = ap.parse_args()
    rows = [l.split("\t") for l in Path(a.manifest).read_text(encoding="utf-8").splitlines()[1:] if l.strip()]
    rows = [r for r in rows if len(r) >= 7 and r[6] == "ok"]
    sites = []
    repos = {}
    for r in rows:
        d = Path(a.repos) / r[4]
        if not d.exists():
            continue
        repo = Repo(d)
        repos[r[4]] = repo
        for op in OPS:
            for st in op(repo):
                st["repo"] = r[4]
                st["dedupe"] = edited_methods_text(repo, st)
                sites.append(st)
    by_op = {}
    for st in sites:
        by_op.setdefault(st["op"], []).append(st)
    rng = random.Random(a.seed)
    chosen = []
    summary = []
    for op in sorted(by_op):
        lst = by_op[op][:]
        rng.shuffle(lst)
        seen, uniq = set(), []
        for st in lst:
            if st["dedupe"] not in seen:
                seen.add(st["dedupe"])
                uniq.append(st)
        summary.append(f"{op}: 可注入点 {len(lst)}（{len({s['repo'] for s in lst})} 个仓库），去重后 {len(uniq)}，抽取 {min(len(uniq), a.per_op)}")
        chosen += uniq[: a.per_op]
    print("\n".join(summary))
    if a.survey:
        return
    out = Path(a.out)
    if (out / "repos").exists():
        shutil.rmtree(out / "repos")
    with open(out / "mutants.jsonl", "w", encoding="utf-8") as f:
        for i, st in enumerate(chosen):
            mid = f"{st['op']}__{st['repo']}__{i:03d}"
            dst = out / "repos" / mid
            copy_repo(Path(a.repos) / st["repo"], dst)
            diffs = []
            for rel, edits in st["edits"].items():
                old = (Path(a.repos) / st["repo"] / rel).read_bytes()
                new = apply(old, edits)
                (dst / rel).write_bytes(new)
                diffs += difflib.unified_diff(old.decode("utf-8", "replace").splitlines(), new.decode("utf-8", "replace").splitlines(),
                                              f"a/{rel}", f"b/{rel}", n=2, lineterm="")
            rec = {"id": mid, "op": st["op"], "family": st["family"], "expect_rule": st["expect_rule"], "repo": st["repo"],
                   "targets": st["targets"], "note": st["note"], "diff": "\n".join(diffs),
                   "dedupe_hash": hashlib.sha1(st["dedupe"].encode()).hexdigest()[:12]}
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    (out / "build_summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
    print(f"生成变异体 {len(chosen)} 个 → {out}")


if __name__ == "__main__":
    main()
