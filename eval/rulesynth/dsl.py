"""可审查的规则：JSON 描述 + 在 javaindex 语法事实上执行的解释器。不执行模型生成的代码。

规格见 SPEC（合成时原样放进提示词）。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "scanner"))
from javaindex import Repo, args_of, text, walk_no_nested_class  # noqa: E402

SPEC = r"""
规则是一个 JSON 对象，在每个 Java 方法上判断“命中 / 不命中”。所有正则都是 Python re 语法，用 re.search 匹配。

{
  "id": "大写点分的规则名，如 LOCK.NO_TTL",
  "title": "一句话说明问题",
  "category": "transaction | lock | cache | mq | idempotency | threadlocal | other",
  "method": {                          // 方法本身的条件，全部可选
    "name_regex": "...",               // 方法名
    "name_not_regex": "...",
    "class_name_regex": "...",
    "annotations_any": ["Transactional"],   // 方法上至少有一个这些注解（只写注解名，不带 @）
    "annotations_none": ["..."],
    "transactional": true | false,     // 方法或所在类上有没有 @Transactional
    "modifiers_none": ["private", "static"]
  },
  "calls": [                           // 每一项都必须满足；as 是这一类调用的名字，给 order / anchor 引用
    {"as": "w", "name_regex": "^(save|insert\\w*|update\\w*)$",
     "object_regex": "...",            // 接收者文本（点号前面整段，如 stringRedisTemplate.opsForValue()），没有接收者时是空串
     "object_not_regex": "...",
     "argc": [最少, 最多],             // 参数个数，闭区间，可选
     "arg_regex": {"0": "lock"},       // 第 i 个参数的文本
     "min": 1, "max": null}            // 这类调用在方法体里出现的次数范围，默认至少 1 次
  ],
  "absent_calls": [ {"name_regex": "...", "object_regex": "..."} ],   // 方法体里不能出现这些调用
  "text_regex": ["..."],               // 方法体文本（去掉注释）必须匹配
  "text_not_regex": ["..."],           // 方法体文本不能匹配
  "order": [["a", "b"]],               // 存在一次 a 调用出现在某次 b 调用之前（按源码位置）
  "callers": {"exists": true, "none_transactional": true},   // 按方法名找调用方：至少有一个调用方 / 调用方都没有事务
  "anchor": "w"                        // 报告的行号取这类调用第一次出现的位置；省略时取方法声明行
}

说明：
- 只看方法体内部的调用（不进入内部类）。方法调用包括链式调用里的每一环，例如
  stringRedisTemplate.opsForValue().setIfAbsent(k, v, 10, TimeUnit.SECONDS) 里有两次调用：
  opsForValue（接收者 stringRedisTemplate，0 个参数）和 setIfAbsent（接收者 stringRedisTemplate.opsForValue()，4 个参数）。
- 没有写的条件就不检查。规则越具体越好：只描述这个问题本身，不要为了命中而放宽到“所有写库方法”。
"""

ALLOWED_TOP = {"id", "title", "category", "method", "calls", "absent_calls", "text_regex", "text_not_regex", "order",
               "callers", "anchor"}
ALLOWED_METHOD = {"name_regex", "name_not_regex", "class_name_regex", "annotations_any", "annotations_none",
                  "transactional", "modifiers_none"}
ALLOWED_CALL = {"as", "name_regex", "object_regex", "object_not_regex", "argc", "arg_regex", "min", "max"}
COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


class RuleError(ValueError):
    pass


def _rx(s, where):
    try:
        return re.compile(s)
    except re.error as e:
        raise RuleError(f"{where} 的正则写错了：{s!r}（{e}）")


def validate(rule: dict) -> dict:
    """检查字段和正则，返回编译好的规则；有问题抛 RuleError（文字会反馈给合成器）。"""
    if not isinstance(rule, dict):
        raise RuleError("规则必须是 JSON 对象")
    bad = set(rule) - ALLOWED_TOP
    if bad:
        raise RuleError(f"不认识的字段：{sorted(bad)}")
    meth = rule.get("method") or {}
    if set(meth) - ALLOWED_METHOD:
        raise RuleError(f"method 里不认识的字段：{sorted(set(meth) - ALLOWED_METHOD)}")
    calls = rule.get("calls") or []
    names = set()
    for i, c in enumerate(calls):
        if set(c) - ALLOWED_CALL:
            raise RuleError(f"calls[{i}] 里不认识的字段：{sorted(set(c) - ALLOWED_CALL)}")
        if "as" in c:
            names.add(c["as"])
    for a, b in rule.get("order") or []:
        if a not in names or b not in names:
            raise RuleError(f"order 引用了不存在的调用名：{a!r} / {b!r}（calls 里的 as 有 {sorted(names)}）")
    if rule.get("anchor") and rule["anchor"] not in names:
        raise RuleError(f"anchor 引用了不存在的调用名：{rule['anchor']!r}")
    comp = {"method": {k: (_rx(v, f"method.{k}") if k.endswith("regex") else v) for k, v in meth.items()},
            "calls": [], "absent": [], "text": [_rx(x, "text_regex") for x in rule.get("text_regex") or []],
            "text_not": [_rx(x, "text_not_regex") for x in rule.get("text_not_regex") or []],
            "order": rule.get("order") or [], "callers": rule.get("callers") or {}, "anchor": rule.get("anchor")}
    for key, src in (("calls", calls), ("absent", rule.get("absent_calls") or [])):
        for i, c in enumerate(src):
            cc = {k: (_rx(v, f"{key}[{i}].{k}") if k.endswith("regex") and isinstance(v, str) else v) for k, v in c.items()}
            if "arg_regex" in c:
                cc["arg_regex"] = {int(k): _rx(v, f"{key}[{i}].arg_regex") for k, v in c["arg_regex"].items()}
            comp[key].append(cc)
    return comp


def _call_ok(n, c) -> bool:
    name = text(n.child_by_field_name("name"))
    obj = text(n.child_by_field_name("object"))
    if "name_regex" in c and not c["name_regex"].search(name):
        return False
    if "object_regex" in c and not c["object_regex"].search(obj):
        return False
    if "object_not_regex" in c and c["object_not_regex"].search(obj):
        return False
    args = args_of(n)
    if "argc" in c:
        lo, hi = (c["argc"] + [None, None])[:2] if isinstance(c["argc"], list) else (c["argc"], c["argc"])
        if lo is not None and len(args) < lo or hi is not None and len(args) > hi:
            return False
    for i, rx in (c.get("arg_regex") or {}).items():
        if i >= len(args) or not rx.search(text(args[i])):
            return False
    return True


class RepoFacts:
    """一个仓库的方法列表 + 按方法名索引的调用方（只算一次）。"""

    def __init__(self, root: Path):
        self.repo = Repo(root)
        self.methods = [m for m in self.repo.methods() if m.body is not None]
        self.callers: dict[str, list[bool]] = {}
        self.invs = {}
        for m in self.methods:
            invs = [n for n in walk_no_nested_class(m.body) if n.type == "method_invocation"]
            self.invs[id(m)] = invs
            tx = m.is_transactional()
            for n in invs:
                self.callers.setdefault(text(n.child_by_field_name("name")), []).append(tx)


def match_method(r: dict, m, facts: RepoFacts) -> int | None:
    """命中返回报告行号，否则 None。"""
    mc = r["method"]
    if "name_regex" in mc and not mc["name_regex"].search(m.name):
        return None
    if "name_not_regex" in mc and mc["name_not_regex"].search(m.name):
        return None
    if "class_name_regex" in mc and not mc["class_name_regex"].search(m.cls.name):
        return None
    if mc.get("annotations_any") and not (set(mc["annotations_any"]) & m.annotations):
        return None
    if set(mc.get("annotations_none") or []) & m.annotations:
        return None
    if "transactional" in mc and bool(mc["transactional"]) != m.is_transactional():
        return None
    if set(mc.get("modifiers_none") or []) & m.modifiers:
        return None
    invs = facts.invs[id(m)]
    pos = {}
    for c in r["calls"]:
        hits = [n for n in invs if _call_ok(n, c)]
        lo = c.get("min", 1) if c.get("min") is not None else 1
        hi = c.get("max")
        if len(hits) < lo or (hi is not None and len(hits) > hi):
            return None
        if "as" in c:
            pos.setdefault(c["as"], []).extend(hits)
    for c in r["absent"]:
        if any(_call_ok(n, c) for n in invs):
            return None
    if r["text"] or r["text_not"]:
        body = COMMENT_RE.sub("", text(m.body))
        if any(not rx.search(body) for rx in r["text"]) or any(rx.search(body) for rx in r["text_not"]):
            return None
    for a, b in r["order"]:
        pa, pb = [n.start_byte for n in pos.get(a, [])], [n.start_byte for n in pos.get(b, [])]
        if not pa or not pb or min(pa) >= max(pb):
            return None
    cl = r["callers"]
    if cl:
        callers = facts.callers.get(m.name, [])
        if cl.get("exists") and not callers:
            return None
        if cl.get("none_transactional") and any(callers):
            return None
    if r["anchor"] and pos.get(r["anchor"]):
        return min(pos[r["anchor"]], key=lambda n: n.start_byte).start_point[0] + 1
    return m.line


def run_rule(r: dict, facts: RepoFacts) -> list[dict]:
    out = []
    for m in facts.methods:
        line = match_method(r, m, facts)
        if line is not None:
            out.append({"path": m.cls.file.rel, "class": m.cls.name, "method": m.name, "line": line})
    return out


def load_rule(s: str) -> dict:
    """从模型输出里取出 JSON 规则（允许包在 ```json 代码块里）。"""
    mt = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S)
    raw = mt.group(1) if mt else s[s.find("{"): s.rfind("}") + 1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise RuleError(f"不是合法的 JSON：{e}")
