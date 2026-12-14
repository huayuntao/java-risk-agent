"""无规则自由扫描：不用规则产生候选，让检测 Agent 直接审查一个方法，输出发现列表。

与规则流水线共用工具循环（judge.run_agent）、证据校验（judge.validate_evidence）和验证 Agent 的系统提示词。
方案和指标见 eval/freescan/PROTOCOL.md。
"""
from __future__ import annotations

import json
from pathlib import Path

import prompts
from judge import Chat, parse_json, run_agent, validate_evidence

MAX_METHOD_LINES = 150
MAX_FINDINGS = 10


def unit_of(m) -> dict:
    """把 javaindex.Method 变成一个审查单元（带行号的方法原文）。"""
    end = min(m.end_line, m.line + MAX_METHOD_LINES)
    return {"path": m.cls.file.rel, "class": m.cls.name, "method": m.name, "start": m.line, "end": end,
            "code": m.cls.file.lines(m.line, end)}


def verify_free(unit: dict, f: dict, chat: Chat) -> tuple[dict | None, float]:
    slim = {k: f.get(k) for k in ("category", "verdict", "severity", "title", "explanation", "evidence")}
    msgs = [{"role": "system", "content": prompts.VERIFIER_SYSTEM},
            {"role": "user", "content": prompts.FREE_VERIFIER_USER.format(
                category=prompts.CATEGORIES.get(f.get("category"), "其他"),
                finding=json.dumps(slim, ensure_ascii=False, indent=1), code=unit["code"])}]
    r = chat.complete(msgs, json_mode=not chat.thinking, max_tokens=400)
    return parse_json(r["content"]), r.get("seconds", 0.0)


def raw_count(out) -> int:
    raw = out.get("findings") if isinstance(out, dict) else None
    return sum(isinstance(f, dict) for f in raw) if isinstance(raw, list) else 0


def collect(out, unit: dict, root: Path, chat: Chat, verify: bool, verifier) -> tuple[list[dict], float]:
    """把检测 Agent 的输出整理成发现列表：每条做证据校验；verify=True 时再交给 verifier 复核。
    reported = 这条发现最终算报出（便宜配置：证据通过；最好配置：证据通过且验证 Agent 保留）。"""
    raw = out.get("findings") if isinstance(out, dict) else None
    raw = [f for f in raw if isinstance(f, dict)] if isinstance(raw, list) else []
    secs, findings = 0.0, []
    for f in raw[:MAX_FINDINGS]:
        ev = validate_evidence(f, root)
        rec = {k: f.get(k) for k in ("category", "verdict", "severity", "title", "explanation", "fix")}
        rec["evidence"] = f.get("evidence") or []
        rec["evidence_valid"] = ev
        reported = f.get("verdict") in ("bug", "risk") and bool(ev)
        if verify and reported:
            v, vs = verifier(unit, f, chat)
            secs += vs
            rec["verifier"] = v
            reported = bool(v and v.get("keep") and (v.get("fake") or 7) <= 3)
        rec["reported"] = reported
        findings.append(rec)
    return findings, secs


def scan_unit(unit: dict, root: Path, chat: Chat, max_tool_rounds: int = 3, verify: bool = False) -> dict:
    """审查一个方法（整个方法都看，不区分新旧代码）。"""
    msgs = [{"role": "system", "content": prompts.FREE_SYSTEM},
            {"role": "user", "content": prompts.FREE_USER.format(
                path=unit["path"], cls=unit["class"], method=unit["method"], start=unit["start"], end=unit["end"],
                code=unit["code"])}]
    d = run_agent(msgs, root, chat, max_tool_rounds)
    out = d["finding"]
    findings, vsecs = collect(out, unit, root, chat, verify, verify_free)
    return {"path": unit["path"], "class": unit["class"], "method": unit["method"], "findings": findings,
            "raw_count": raw_count(out),
            "parse_failed": out is None, "rounds": d["rounds"], "tool_trace": d["trace"],
            "seconds": round(d.get("api_seconds", 0.0) + vsecs, 2)}
