"""模型服务故障注入演练（上线演练 A3）：确定性仿真，不发任何真实请求。方案见 PROTOCOL.md。

做法：判定流水线照常运行（agent/judge.py），只把模型客户端换成 FaultClient：
  - 正常情况下按请求内容回放真实缓存（eval/llm_cache）里当时的回复，所以“无故障”场景必须和正式评测结果一模一样；
  - 按场景在这一层注入限流 429、5xx、超时、整段不可用、空白回复、非 JSON 回复、被截断的 JSON；
  - 时间是模拟时钟：正常回复按当时记录的耗时计，超时按客户端超时计，退避按实际退避计，不真的等。
Chat 用一个空的临时缓存目录，这样每个请求都会走到 FaultClient；也能看出坏回复有没有被写进缓存（缓存中毒）。

修复前的 Chat 用 OpenAI SDK 自带的重试（max_retries=3），这里按 SDK 默认策略模拟（退避 0.5·2^n 秒，最多 8 秒，遵守 retry-after）；
修复后的 Chat 自己做重试、熔断和降级，SDK 不再重试，FaultClient 只回答单次请求。

用法：python eval/faults/run_faults.py <candidates.jsonl> <labels.jsonl> <仓库目录> <输出.json> [--tag pre|post]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "agent"))
import judge  # noqa: E402
import run_judge  # noqa: E402

URL = "https://api.deepseek.com/chat/completions"
NET = ("429", "500", "timeout")
OUT = ("blank", "prose", "trunc")
OUTAGE_AT, OUTAGE_SECONDS = 20, 1800.0

# 场景（方案里冻结）。p：每个请求第一次尝试出这种故障的概率（同一请求再试一次就正常，即“可重试的偶发故障”）。
# 输出类故障只打在“最终回答”上（当时记录的回复不含工具调用），包括检测 Agent 的结论和验证 Agent 的复核。
SCENARIOS = {
    "S0": ("正常（回放真实缓存，校验仿真本身）", {}),
    "S1": ("限流 429，每个请求 20%", {"429": 0.2}),
    "S2": ("服务端 5xx，每个请求 10%", {"500": 0.1}),
    "S3": ("请求挂起直到超时，每个请求 10%", {"timeout": 0.1}),
    "S4": (f"上游整段不可用：第 {OUTAGE_AT + 1} 条候选开始，持续 {OUTAGE_SECONDS / 60:.0f} 分钟，期间请求挂起直到超时", {}),
    "S5": ("输出异常：最终回答空白 10%、非 JSON 文字 10%、JSON 被截断 5%", {"blank": 0.1, "prose": 0.1, "trunc": 0.05}),
}


def key_of(model, thinking, messages, tools, max_tokens, json_mode):
    return hashlib.sha256(json.dumps([model, thinking, messages, tools, max_tokens, json_mode],
                                     ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def u01(*parts) -> float:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:8], 16) / 2 ** 32


def response(content, rec, finish):
    msg = SimpleNamespace(content=content, reasoning_content=rec.get("reasoning_content"), tool_calls=[
        SimpleNamespace(id=t["id"], function=SimpleNamespace(name=t["name"], arguments=t["arguments"]))
        for t in rec.get("tool_calls") or []] or None)
    usage = rec.get("usage") or {}
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=finish)],
                           usage=SimpleNamespace(model_dump=lambda: usage))


class FaultClient:
    def __init__(self, rec_dir: Path, scenario: str, sdk_retries: int, timeout: float, seed: int = 20261217):
        self.rec_dir, self.p, self.sdk_retries, self.timeout, self.seed = rec_dir, SCENARIOS[scenario][1], sdk_retries, timeout, seed
        self.scenario = scenario
        self.clock = 0.0
        self.attempts: dict[str, int] = {}
        self.outage = None
        self.served_bad: dict[str, tuple] = {}  # 回了坏输出的请求 -> (当时的 messages, 录制的正常回复)
        self.stats = {"attempts": 0, "faults": 0, "unrecorded": 0}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    # 修复后的 Chat 用这两个钩子：退避等待和熔断计时都走模拟时钟
    def sleep(self, s: float):
        self.clock += s

    def now(self) -> float:
        return self.clock

    def _recorded(self, key, messages):
        """返回 (录制的回复, 是否追问)。"""
        f = self.rec_dir / f"{key}.json"
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8")), False
        # 没录过的请求只会出现在“坏回复之后的追问”里：模型被追问后给出它本来的回答（追问本身不再注入故障）
        for msgs, rec, _ in reversed(list(self.served_bad.values())):
            if messages[: len(msgs)] == msgs:
                return rec, True
        self.stats["unrecorded"] += 1
        raise RuntimeError("unrecorded request")

    def _fault(self, key, rec, followup):
        if self.outage and self.outage[0] <= self.clock < self.outage[1]:
            return "timeout"
        n = self.attempts.get(key, 0)
        self.attempts[key] = n + 1
        if n > 0 or followup:
            return None
        x = u01(self.seed, self.scenario, key)
        kinds = NET + (OUT if not rec.get("tool_calls") else ())
        acc = 0.0
        for k in kinds:
            acc += self.p.get(k, 0.0)
            if x < acc:
                return k
        return None

    def _once(self, key, messages, rec, followup):
        self.stats["attempts"] += 1
        fault = self._fault(key, rec, followup)
        req = httpx.Request("POST", URL)
        if fault:
            self.stats["faults"] += 1
        if fault == "timeout":
            self.clock += self.timeout
            raise openai.APITimeoutError(request=req)
        if fault == "429":
            self.clock += 0.2
            raise openai.RateLimitError("rate limited", response=httpx.Response(429, request=req, headers={"retry-after": "2"}), body=None)
        if fault == "500":
            self.clock += 1.0
            raise openai.InternalServerError("server error", response=httpx.Response(500, request=req), body=None)
        self.clock += rec.get("seconds", 1.0)
        if fault in OUT:
            self.served_bad[key] = (messages, rec, fault)
            c = rec.get("content") or ""
            return response({"blank": "", "prose": "我看了这段代码，整体来说需要结合业务场景判断，这里先给出初步看法。",
                             "trunc": c[: len(c) // 2]}[fault], {**rec, "tool_calls": None},
                            "length" if fault == "trunc" else "stop")
        return response(rec.get("content") or "", rec, "tool_calls" if rec.get("tool_calls") else "stop")

    def create(self, model, messages, max_tokens, **kw):
        thinking = kw.get("extra_body", {}).get("thinking", {}).get("type") == "enabled"
        key = key_of(model, thinking, messages, kw.get("tools"), max_tokens, "response_format" in kw)
        messages = json.loads(json.dumps(messages))  # 之后调用方会往列表里追加，留一份快照
        rec, followup = self._recorded(key, messages)
        for n in range(self.sdk_retries + 1):  # 修复前：模拟 SDK 自带重试；修复后 sdk_retries=0
            try:
                return self._once(key, messages, rec, followup)
            except (openai.APITimeoutError, openai.RateLimitError, openai.InternalServerError) as e:
                if n == self.sdk_retries:
                    raise
                ra = e.response.headers.get("retry-after") if isinstance(e, openai.APIStatusError) else None
                self.clock += float(ra) if ra else min(0.5 * 2 ** n, 8.0)


def run(cands, gold, repos, rec_dir, scenario):
    tmp = tempfile.mkdtemp(prefix="faults_")
    chat = judge.Chat(tmp, thinking=False)
    fixed = hasattr(chat, "breaker")  # 修复后的 Chat 才有熔断
    fc = FaultClient(rec_dir, scenario, sdk_retries=0 if fixed else 3, timeout=getattr(chat, "timeout", 180.0))
    chat.client = fc
    if fixed:
        chat.sleep, chat.breaker.now = fc.sleep, fc.now
    one = getattr(run_judge, "judge_one", None)  # 修复后：单条失败不影响整批
    res, aborted, per = {}, None, []
    for i, c in enumerate(cands):
        if scenario == "S4" and i == OUTAGE_AT:
            fc.outage = (fc.clock, fc.clock + OUTAGE_SECONDS)
        t0 = fc.clock
        try:
            r = one(c, Path(repos) / c["repo"], chat) if one else judge.judge_candidate(c, Path(repos) / c["repo"], chat)
        except Exception as e:  # noqa: BLE001  修复前 run_judge 用 ex.map，任何一条抛异常整批就中断
            aborted = {"at": i, "error": type(e).__name__}
            break
        per.append(fc.clock - t0)
        res[r["key"]] = r
    replay = None
    degraded_before = sum(r.get("status", "ok") != "ok" for r in res.values())
    if fixed and scenario == "S4":  # 修复后：故障过去以后只重放降级的条目
        fc.clock = max(fc.clock, fc.outage[1] if fc.outage else 0) + 1
        todo = [c for c in cands if res.get(f"{c['repo']}|{c['rule']}|{c['path']}|{c['line']}", {}).get("status", "ok") != "ok"]
        for c in todo:
            r = one(c, Path(repos) / c["repo"], chat)
            res[r["key"]] = r
        replay = len(todo)
    def is_bad(k, rec):  # 缓存里存的是坏回复（而不是之后重试拿到的正常回复），才算缓存中毒
        f = Path(tmp) / f"{k}.json"
        return f.exists() and json.loads(f.read_text(encoding="utf-8")).get("content") != (rec.get("content") or "")
    poisoned = {g: [0, 0] for g in ("blank_trunc", "prose")}
    for k, (_, rec, kind) in fc.served_bad.items():
        g = "prose" if kind == "prose" else "blank_trunc"
        poisoned[g][0] += is_bad(k, rec)
        poisoned[g][1] += 1
    return res, {"aborted": aborted, "sim_seconds": round(fc.clock, 1), "per_cand_max": round(max(per or [0]), 1),
                 "poisoned_cache": poisoned, "bad_outputs_served": len(fc.served_bad), "degraded_before_replay": degraded_before,
                 "replayed": replay, **fc.stats}


def summarize(res, gold, base):
    tp = [k for k, g in gold.items() if g in ("bug", "risk")]
    fp = [k for k, g in gold.items() if g == "not_issue"]
    st = lambda k: res[k].get("status", "ok") if k in res else "missing"
    return {"tp_kept": sum(k in res and res[k]["kept"] for k in tp),
            "tp_flagged": sum(k in res and not res[k]["kept"] and st(k) != "ok" for k in tp),
            "tp_lost_silently": sum(k in res and not res[k]["kept"] and st(k) == "ok" for k in tp),
            "tp_missing": sum(k not in res for k in tp),
            "fp_kept": sum(k in res and res[k]["kept"] for k in fp),
            "diff_vs_formal": sum(k in res and st(k) == "ok" and res[k]["kept"] != base[k] for k in gold),
            "degraded": sum(st(k) not in ("ok", "missing") for k in gold), "n": len(gold)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("candidates")
    ap.add_argument("labels")
    ap.add_argument("repos")
    ap.add_argument("out")
    ap.add_argument("--formal", default=str(ROOT / "eval" / "judge_tools.jsonl"), help="正式评测（便宜配置）的结果")
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    ap.add_argument("--tag", default="pre")
    a = ap.parse_args()
    allc = [json.loads(l) for l in open(a.candidates, encoding="utf-8") if l.strip()]
    labels = [json.loads(l) for l in open(a.labels, encoding="utf-8") if l.strip()]
    gold = {x["key"]: x["label"] for x in labels}
    cands = [allc[x["idx"]] for x in labels]
    base = {json.loads(l)["key"]: json.loads(l)["kept"] for l in open(a.formal, encoding="utf-8") if l.strip()}
    out = {}
    for s, (title, _) in SCENARIOS.items():
        res, info = run(cands, gold, a.repos, Path(a.cache), s)
        out[s] = {"title": title, **info, **summarize(res, gold, base),
                  "statuses": sorted({r.get("status", "ok") for r in res.values()})}
        print(s, json.dumps(out[s], ensure_ascii=False), flush=True)
    p = Path(a.out)
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    data[a.tag] = out
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
