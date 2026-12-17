"""检测 Agent（带只读工具的多步推理）+ 验证 Agent + 证据校验。

模型接口：OpenAI 兼容（默认 DeepSeek）。每一步请求按内容哈希缓存，重跑不重复花钱、结果可复现。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
from pathlib import Path

import openai
from openai import OpenAI

import prompts
from repo_tools import OUTSIDE, TOOL_SCHEMAS, call_tool, escape_tags, injection_flags


ROOT = Path(__file__).resolve().parents[1]


def load_env():
    """读 .env（已有的环境变量优先）：JOBPREP_ENV 指定的文件；没指定就找仓库根目录，再找上一级目录。"""
    given = os.environ.get("JOBPREP_ENV")
    for p in [Path(given)] if given else [ROOT / ".env", ROOT.parent / ".env"]:
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
            return


class LLMUnavailable(RuntimeError):
    """模型服务不可用：可重试的错误重试耗尽、不可重试的错误（如 4xx），或熔断打开。上层据此降级，而不是丢掉这条规则命中。"""


RETRIABLE = (openai.APITimeoutError, openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError)


class Breaker:
    """熔断：连续 threshold 个请求重试耗尽后打开 cooldown 秒，期间直接失败；之后放行请求作为探测，成功即关闭。"""

    def __init__(self, threshold=3, cooldown=60.0, now=time.monotonic):
        self.threshold, self.cooldown, self.now = threshold, cooldown, now
        self.fails, self.open_until = 0, 0.0
        self.lock = threading.Lock()

    def allow(self) -> bool:
        return self.now() >= self.open_until

    def ok(self):
        with self.lock:
            self.fails = 0

    def failed(self):
        with self.lock:
            self.fails += 1
            if self.fails >= self.threshold:
                self.open_until = self.now() + self.cooldown


def bad_output(out: dict) -> bool:
    """空白回复（思考模式下推理把 max_tokens 用完时会出现）或因长度被截断：不缓存，当场重试。"""
    return (not (out["content"] or "").strip() and not out["tool_calls"]) or out.get("finish_reason") == "length"


class Chat:
    # 超时按实测定（见 eval/faults/PROTOCOL.md）：不开思考单次最长 9.6 秒、开思考 40.2 秒，取约 3 倍
    TIMEOUT = {False: 30.0, True: 120.0}
    MIN_CALL = 5.0   # 剩余时间少于这个就不再发起请求

    def __init__(self, cache_dir, model=None, thinking=False, client=None, retries=2, timeout=None):
        load_env()
        self.thinking = thinking
        self.timeout = timeout or self.TIMEOUT[thinking]
        # SDK 不再自动重试：重试、退避、熔断都在 complete() 里做，行为可测
        self.client = client or OpenAI(api_key=os.environ.get("LLM_API_KEY") or os.environ["DEEPSEEK_API_KEY"],
                                       base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com"),
                                       timeout=self.timeout, max_retries=0)
        self.model = model or os.environ.get("LLM_MODEL", "deepseek-flash")
        self.retries = retries
        self.sleep = time.sleep
        self.now = time.monotonic
        self.deadline = None   # 整次运行的截止时间（self.now() 的读数）：剩余时间不够就不再发请求，单次超时也不超过剩余时间
        self.rng = random.Random(0)
        self.breaker = Breaker()
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        # 模型名（deepseek-flash）只是别名，供应商会在不改名字的情况下换掉背后的版本（见 eval/gate/PROTOCOL.md）。
        # 每次回复的 system_fingerprint 都记进缓存；设了 pinned 以后，指纹不同或没有指纹的缓存一律不用。
        self.pinned = None
        self.fingerprints = {}   # 本次运行用到的回复各来自哪个指纹（"unknown" = 旧缓存，没有记录）
        self.usage = {"calls": 0, "prompt": 0, "cache_hit": 0, "completion": 0, "reasoning": 0, "seconds": 0.0, "cached_steps": 0,
                      "retries": 0, "bad_outputs": 0, "unavailable": 0}

    def _backoff(self, attempt: int, err: Exception) -> float:
        ra = None
        if isinstance(err, openai.APIStatusError):
            try:
                ra = float(err.response.headers.get("retry-after"))
            except (TypeError, ValueError):
                ra = None
        if ra is not None:
            return min(ra, 30.0)
        return min(2.0 ** attempt, 8.0) * self.rng.uniform(0.5, 1.0)

    def pin_version(self) -> str:
        """用一次极小的请求取当前模型版本的指纹，之后只复用同一版本的缓存。"""
        r = self.client.chat.completions.create(model=self.model, messages=[{"role": "user", "content": "回复 ok"}], max_tokens=5,
                                                extra_body={"thinking": {"type": "disabled"}})
        self.pinned = getattr(r, "system_fingerprint", None)
        if not self.pinned:
            raise RuntimeError("API 没有返回 system_fingerprint，无法确认模型版本")
        return self.pinned

    def _seen(self, out: dict):
        fp = out.get("fingerprint") or "unknown"
        with self.lock:
            self.fingerprints[fp] = self.fingerprints.get(fp, 0) + 1

    def complete(self, messages, tools=None, max_tokens=1500, json_mode=False) -> dict:
        if self.thinking:  # max_tokens 包含推理 token，思考模式要额外留推理预算，否则最终答案会被截断成空
            max_tokens += 6000
        key = hashlib.sha256(json.dumps([self.model, self.thinking, messages, tools, max_tokens, json_mode],
                                        ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        # 固定版本时缓存按版本分文件：不覆盖旧版本的缓存，旧报告仍可复现
        f = self.cache / (f"{key}.{self.pinned[:12]}.json" if self.pinned else f"{key}.json")
        if f.exists():
            out = json.loads(f.read_text(encoding="utf-8"))
            same = self.pinned is None or out.get("fingerprint") == self.pinned
            if same and not bad_output(out):  # 别的模型版本的缓存、修复前缓存进来的坏回复都不复用
                self._account(out, fresh=False)
                self._seen(out)
                return out
        if not self.breaker.allow():
            self._bump("unavailable")
            raise LLMUnavailable("circuit open")
        if self._remaining() is not None and self._remaining() < self.MIN_CALL:
            self._bump("unavailable")
            raise LLMUnavailable("deadline exceeded")
        kw = {"extra_body": {"thinking": {"type": "enabled" if self.thinking else "disabled"}}}
        if not self.thinking:
            kw["temperature"] = 0
        if tools:
            kw["tools"] = tools
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        err, out = None, None
        for attempt in range(self.retries + 1):
            rem = self._remaining()
            if rem is not None:
                if rem < self.MIN_CALL:   # 预算用完：不算上游故障，不计入熔断
                    break
                kw["timeout"] = min(self.timeout, rem)
            if attempt:
                self._bump("retries")
            t0 = time.time()
            try:
                r = self.client.chat.completions.create(model=self.model, messages=messages, max_tokens=max_tokens, **kw)
            except RETRIABLE as e:
                err = e
                if attempt < self.retries:
                    rem = self._remaining()
                    self.sleep(self._backoff(attempt, e) if rem is None else max(0.0, min(self._backoff(attempt, e), rem)))
                continue
            except openai.APIError as e:  # 4xx 等不可重试的错误（参数、鉴权、上下文超长）
                self.breaker.failed()
                self._bump("unavailable")
                raise LLMUnavailable(f"{type(e).__name__}: {e}") from e
            self.breaker.ok()
            m = r.choices[0].message
            out = {"content": m.content or "", "reasoning_content": getattr(m, "reasoning_content", None), "tool_calls": [
                {"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments} for tc in (m.tool_calls or [])],
                   "usage": r.usage.model_dump(), "seconds": time.time() - t0,
                   "finish_reason": getattr(r.choices[0], "finish_reason", None),
                   "fingerprint": getattr(r, "system_fingerprint", None)}
            self._account(out, fresh=True)
            self._seen(out)
            if not bad_output(out):
                f.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
                return out
            self._bump("bad_outputs")
        if out is not None:  # 服务是通的，只是回复一直是坏的：不缓存，交给上层（解析失败 → 追问或降级）
            return out
        if err is None or (self._remaining() is not None and self._remaining() < self.MIN_CALL):
            self._bump("unavailable")
            raise LLMUnavailable("deadline exceeded") from err
        self.breaker.failed()
        self._bump("unavailable")
        raise LLMUnavailable(f"{type(err).__name__} after {self.retries + 1} attempts") from err

    def _remaining(self) -> float | None:
        return None if self.deadline is None else self.deadline - self.now()

    def _bump(self, k: str):
        with self.lock:
            self.usage[k] += 1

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
                path=cand["path"], line=cand["line"], cls=cand["class"], method=cand["method"], code=escape_tags(cand["code"]))}]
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
                rec = {"tool": tc["name"], "args": args, "result_chars": len(result)}
                if result.startswith(OUTSIDE):                   # 越界访问：沙箱已拦下，记审计
                    rec["blocked_outside"] = True
                fl = injection_flags(result)
                if fl:
                    rec["injection_flags"] = fl
                trace.append(rec)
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
                finding=json.dumps(slim, ensure_ascii=False, indent=1), code=escape_tags(cand["code"]))}]
    r = chat.complete(msgs, json_mode=not chat.thinking, max_tokens=400)
    out, secs = parse_json(r["content"]), r.get("seconds", 0.0)
    if out is None:  # 解析失败追问一次；仍失败由上层标成“未经验证 Agent 复核”，而不是当作不保留
        msgs += [{"role": "assistant", "content": r["content"] or " "},
                 {"role": "user", "content": "上面的输出不是合法 JSON。请只输出 JSON 对象，不要输出其他内容。"}]
        r2 = chat.complete(msgs, json_mode=not chat.thinking, max_tokens=400)
        out, secs = parse_json(r2["content"]), secs + r2.get("seconds", 0.0)
    return out, secs


VERDICTS = ("bug", "risk", "not_issue")


def judge_candidate(c: dict, root: Path, chat: Chat, max_tool_rounds: int = 3) -> dict:
    """一条候选走完整条流水线：检测 Agent → 证据校验 → 验证 Agent。返回带全部中间结果的记录。

    status 不是 ok 时（模型服务不可用、回复无法解析），这条规则命中不会被当成“没问题”丢掉：
    needs_review=True，报告里作为“未经 Agent 复核”的规则命中单独列出，之后可以用 run_judge.py --resume 只重放这些条目。"""
    s = time.time()
    key = f"{c['repo']}|{c['rule']}|{c['path']}|{c['line']}"
    base = {"key": key, "repo": c["repo"], "rule": c["rule"], "path": c["path"], "line": c["line"]}
    try:
        d = detect(c, root, chat, max_tool_rounds=max_tool_rounds)
    except LLMUnavailable as e:
        return {**base, "finding": {}, "evidence_valid": 0, "evidence_total": 0, "tool_trace": [], "rounds": 0,
                "verifier": None, "kept": False, "status": "llm_unavailable", "needs_review": True, "error": str(e)[:200],
                "seconds": 0.0, "wall_seconds": round(time.time() - s, 2)}
    f = d["finding"] or {}
    status = "ok" if f.get("verdict") in VERDICTS else "llm_bad_output"
    ev_ok = validate_evidence(f, root)
    v, v_s = None, 0.0
    if f.get("verdict") in ("bug", "risk") and ev_ok:
        try:
            v, v_s = verify(c, f, chat)
            status = status if v is not None else "verifier_bad_output"
        except LLMUnavailable:
            status = "verifier_unavailable"
    kept = bool(status == "ok" and f.get("verdict") in ("bug", "risk") and ev_ok and v and v.get("keep")
                and (v.get("fake") or 7) <= 3)
    # 提示词注入兜底：规则命中的上下文里有疑似写给 AI 的指令，而 Agent 最后没报 —— 不能让注释“说服”掉一条规则命中，转人工
    flags = sorted(set(injection_flags(c["code"])) | {x for t in d["trace"] for x in t.get("injection_flags", [])})
    suspect = bool(flags) and not kept
    return {**base, "finding": f, "evidence_valid": len(ev_ok),
            "evidence_total": len(f.get("evidence") or []), "tool_trace": d["trace"], "rounds": d["rounds"],
            "verifier": v, "kept": kept, "repaired": d.get("repaired", False), "status": status,
            "injection_flags": flags, "blocked_outside": sum(bool(t.get("blocked_outside")) for t in d["trace"]),
            "needs_review": status != "ok" or suspect,
            "seconds": round(d.get("api_seconds", 0.0) + v_s, 2), "wall_seconds": round(time.time() - s, 2)}
