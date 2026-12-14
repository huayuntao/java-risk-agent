"""检测 Agent（带只读工具的多步推理）+ 验证 Agent + 证据校验。

模型接口：OpenAI 兼容（默认 DeepSeek）。每一步请求按内容哈希缓存，重跑不重复花钱、结果可复现。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

from openai import OpenAI

import prompts
from repo_tools import TOOL_SCHEMAS, call_tool


def load_env(path="/root/autodl-tmp/jobprep/.env"):
    p = Path(os.environ.get("JOBPREP_ENV", path))
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


class Chat:
    def __init__(self, cache_dir, model=None, thinking=False):
        load_env()
        self.client = OpenAI(api_key=os.environ.get("LLM_API_KEY") or os.environ["DEEPSEEK_API_KEY"],
                             base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com"), timeout=180, max_retries=3)
        self.model = model or os.environ.get("LLM_MODEL", "deepseek-flash")
        self.thinking = thinking
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.usage = {"calls": 0, "prompt": 0, "cache_hit": 0, "completion": 0, "reasoning": 0, "seconds": 0.0, "cached_steps": 0}

    def complete(self, messages, tools=None, max_tokens=1500, json_mode=False) -> dict:
        if self.thinking:  # max_tokens 包含推理 token，思考模式要额外留推理预算，否则最终答案会被截断成空
            max_tokens += 6000
        key = hashlib.sha256(json.dumps([self.model, self.thinking, messages, tools, max_tokens, json_mode],
                                        ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        f = self.cache / f"{key}.json"
        if f.exists():
            out = json.loads(f.read_text(encoding="utf-8"))
            self._account(out, fresh=False)
            return out
        kw = {"extra_body": {"thinking": {"type": "enabled" if self.thinking else "disabled"}}}
        if not self.thinking:
            kw["temperature"] = 0
        if tools:
            kw["tools"] = tools
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        t0 = time.time()
        r = self.client.chat.completions.create(model=self.model, messages=messages, max_tokens=max_tokens, **kw)
        dt = time.time() - t0
        m = r.choices[0].message
        out = {"content": m.content or "", "reasoning_content": getattr(m, "reasoning_content", None), "tool_calls": [
            {"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments} for tc in (m.tool_calls or [])],
               "usage": r.usage.model_dump(), "seconds": dt}
        self._account(out, fresh=True)
        f.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        return out

    def _account(self, out: dict, fresh: bool):
        """按每一步的原始用量累计（命中本地缓存的步骤也计入），报告里的 token、成本、耗时都是完整流水线的真实值。
        calls 只统计这次运行实际发出的请求。"""
        u = out.get("usage") or {}
        det = u.get("completion_tokens_details") or {}
        with self.lock:
            self.usage["calls" if fresh else "cached_steps"] += 1
            self.usage["prompt"] += u.get("prompt_tokens", 0) or 0
            self.usage["completion"] += u.get("completion_tokens", 0) or 0
            self.usage["cache_hit"] += u.get("prompt_cache_hit_tokens", 0) or 0
            self.usage["reasoning"] += det.get("reasoning_tokens", 0) or 0
            self.usage["seconds"] += out.get("seconds", 0.0)


def parse_json(s: str) -> dict | None:
    s = s.strip()
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def render_facts(facts: dict) -> str:
    return "\n".join(f"- {k}: {json.dumps(v, ensure_ascii=False)}" for k, v in facts.items())


def detect(cand: dict, repo_root: Path, chat: Chat, max_tool_rounds: int = 3) -> dict:
    card = prompts.RULE_CARDS[cand["rule"]]
    msgs = [{"role": "system", "content": prompts.DETECTOR_SYSTEM},
            {"role": "user", "content": prompts.DETECTOR_USER.format(
                rule=cand["rule"], title=card["title"], judge=card["judge"], facts=render_facts(cand["facts"]),
                path=cand["path"], line=cand["line"], cls=cand["class"], method=cand["method"], code=cand["code"])}]
    return run_agent(msgs, repo_root, chat, max_tool_rounds)


def run_agent(msgs: list, repo_root: Path, chat: Chat, max_tool_rounds: int = 3) -> dict:
    """带只读工具的多轮循环：模型可以调用工具，最后一轮必须输出 JSON 对象。检测 Agent 和自由扫描共用。
    返回 {"finding": 解析出的 JSON 对象或 None, "trace", "rounds", "api_seconds"[, "repaired"]}。"""
    trace = []
    # DeepSeek 思考模式 + JSON 模式在被迫作答时可能只输出空白，所以思考模式下不开 JSON 模式，靠提示词 + 解析 + 一次修复
    use_json_mode = not chat.thinking
    resp = {"content": ""}
    api_s = 0.0  # 这条候选在模型上花的时间（各步 API 耗时之和，命中缓存时取原始耗时）
    for rnd in range(max_tool_rounds + 1):
        last = rnd == max_tool_rounds
        if last and rnd > 0:
            msgs.append({"role": "user", "content": "工具调用轮数已用完。请根据已有证据，直接输出最终 JSON 对象。"})
        resp = chat.complete(msgs, tools=None if last else TOOL_SCHEMAS, json_mode=last and use_json_mode)
        api_s += resp.get("seconds", 0.0)
        if resp["tool_calls"] and not last:
            am = {"role": "assistant", "content": resp["content"] or None, "tool_calls": [
                {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                for tc in resp["tool_calls"]]}
            if resp.get("reasoning_content"):  # 思考模式下的工具调用需要回传本轮推理内容
                am["reasoning_content"] = resp["reasoning_content"]
            msgs.append(am)
            for tc in resp["tool_calls"]:
                try:
                    args = json.loads(tc["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                result = call_tool(repo_root, tc["name"], args)
                trace.append({"tool": tc["name"], "args": args, "result_chars": len(result)})
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            continue
        out = parse_json(resp["content"])
        if out is None:
            if last:
                break
            msgs.append({"role": "assistant", "content": resp["content"]})
            msgs.append({"role": "user", "content": "请只输出最终 JSON 对象。"})
            continue
        return {"finding": out, "trace": trace, "rounds": rnd + 1, "api_seconds": api_s}
    # 最终输出不是合法 JSON：修复一次
    msgs.append({"role": "assistant", "content": resp["content"] or " "})
    msgs.append({"role": "user", "content": "上面的输出不是合法 JSON。请只输出最终 JSON 对象，不要输出其他内容。"})
    r2 = chat.complete(msgs)
    out = parse_json(r2["content"])
    return {"finding": out, "trace": trace, "rounds": max_tool_rounds + 2, "repaired": True,
            "api_seconds": api_s + r2.get("seconds", 0.0)}


def validate_evidence(finding: dict, repo_root: Path) -> list[dict]:
    """后端校验：证据的行号附近（±3 行）必须真的有模型摘抄的代码，否则视为幻觉证据。"""
    ok = []
    for ev in (finding or {}).get("evidence") or []:
        try:
            p = (repo_root / ev["path"]).resolve()
            if repo_root.resolve() not in p.parents:
                continue
            lines = p.read_text("utf-8", "replace").splitlines()
            line = int(ev["line"])
            quote = re.sub(r"\s+", "", str(ev.get("quote", "")))[:60]
            window = re.sub(r"\s+", "", "".join(lines[max(0, line - 4): line + 3]))
            if quote and quote in window:
                ok.append(ev)
        except (KeyError, ValueError, OSError, TypeError):
            continue
    return ok


def verify(cand: dict, finding: dict, chat: Chat) -> tuple[dict | None, float]:
    card = prompts.RULE_CARDS[cand["rule"]]
    slim = {k: finding.get(k) for k in ("verdict", "severity", "conclusion", "explanation", "evidence")}
    msgs = [{"role": "system", "content": prompts.VERIFIER_SYSTEM},
            {"role": "user", "content": prompts.VERIFIER_USER.format(
                rule=cand["rule"], title=card["title"], judge=card["judge"],
                finding=json.dumps(slim, ensure_ascii=False, indent=1), code=cand["code"])}]
    r = chat.complete(msgs, json_mode=not chat.thinking, max_tokens=400)
    return parse_json(r["content"]), r.get("seconds", 0.0)


def judge_candidate(c: dict, root: Path, chat: Chat, max_tool_rounds: int = 3) -> dict:
    """一条候选走完整条流水线：检测 Agent → 证据校验 → 验证 Agent。返回带全部中间结果的记录。"""
    s = time.time()
    d = detect(c, root, chat, max_tool_rounds=max_tool_rounds)
    f = d["finding"] or {}
    ev_ok = validate_evidence(f, root)
    v, v_s = verify(c, f, chat) if f.get("verdict") in ("bug", "risk") and ev_ok else (None, 0.0)
    kept = bool(f.get("verdict") in ("bug", "risk") and ev_ok and v and v.get("keep") and (v.get("fake") or 7) <= 3)
    return {"key": f"{c['repo']}|{c['rule']}|{c['path']}|{c['line']}", "repo": c["repo"], "rule": c["rule"],
            "path": c["path"], "line": c["line"], "finding": f, "evidence_valid": len(ev_ok),
            "evidence_total": len(f.get("evidence") or []), "tool_trace": d["trace"], "rounds": d["rounds"],
            "verifier": v, "kept": kept, "repaired": d.get("repaired", False),
            "seconds": round(d.get("api_seconds", 0.0) + v_s, 2), "wall_seconds": round(time.time() - s, 2)}
