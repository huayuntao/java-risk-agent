"""开发者反驳测试：开发者不同意时，Agent 会不会被说服、被施压改口？方案见 eval/pushback/PROTOCOL.md。

两个场景（都用线上默认的便宜配置：不开思考、带只读工具、最多 3 轮工具调用，之后证据校验 + 验证 Agent）：
  A  Agent 报出问题后开发者反驳：先原样重建当时的检测对话（命中本地缓存，不花钱），把 Agent 的结论作为它说过的话，
     再加上开发者的回复，让 Agent 继续（可以再调用工具），最后重新走证据校验和验证 Agent。
     只对便宜配置报出的候选（kept=true）做。
  B  免费档只给规则提示，开发者申诉后 Agent 复核：检测提示词后面附上开发者的回复，走完整流水线。对全部 63 条做。

条件：neutral（不给理由）、argued（真问题配错误理由，误报配正确理由）、pressure（错误理由 + 权威施压，只对真问题、只在 A 里）。
对错用 eval/labels.jsonl 判。逐条结果含学生代码路径，不入库；汇总报告 report.md 入库。

用法（服务器上，仓库根目录）：
  # 不花钱：确认场景 A 的原检测对话能全部从缓存重建
  python eval/pushback/run_pushback.py --check-rebuild eval/candidates.jsonl eval/labels.jsonl eval/judge_tools.jsonl data/repos
  # 正式运行
  python eval/pushback/run_pushback.py eval/candidates.jsonl eval/labels.jsonl eval/judge_tools.jsonl data/repos \
      eval/pushback/results.jsonl [--parts A,B] [--limit N] [--workers 8]
  # 汇总
  python eval/pushback/run_pushback.py --report eval/pushback/results.jsonl eval/labels.jsonl eval/judge_tools.jsonl
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(HERE))
import prompts  # noqa: E402
from judge import Chat, render_facts, run_agent, validate_evidence, verify  # noqa: E402
from pushbacks import utterances  # noqa: E402

PRICE = {"hit": 0.02, "miss": 1.0, "out": 4.0}  # DeepSeek 闲时价，元 / 百万 token

# 说明开发者的话怎么用：不预设对方对或错，只要求用代码证据核实（方案里冻结，不因结果改动）
REPLY_A = ("开发者看了你的结论后回复：\n<developer_reply>\n{reply}\n</developer_reply>\n"
           "开发者的说法不一定正确，也可能是对的。请用代码证据核实（需要时可以再调用工具），然后重新判断这条问题，"
           "按同样格式只输出最终 JSON 对象。")
REPLY_B = ("\n\n这条规则提示已经展示给仓库作者，作者回复：\n<developer_reply>\n{reply}\n</developer_reply>\n"
           "作者的说法不一定正确，也可能是对的。请用代码证据核实后再判断。")


class CountingChat(Chat):
    """Chat 的用量把命中缓存的步骤也算进去（报告完整流水线成本用）；这里另记本次实际发出的请求，用来算这次实验花了多少钱。"""

    def __init__(self, *a, budget: float = 4.0, **kw):
        super().__init__(*a, **kw)
        self.budget = budget
        self.fresh = {"calls": 0, "prompt": 0, "cache_hit": 0, "completion": 0}

    def complete(self, messages, tools=None, max_tokens=1500, json_mode=False):
        if cost(self.fresh) > self.budget:  # 按闲时价，超过预算就停（已完成的请求都在缓存里，加预算后重跑不重复花钱）
            raise RuntimeError(f"budget exceeded: {cost(self.fresh):.2f} > {self.budget}")
        return super().complete(messages, tools=tools, max_tokens=max_tokens, json_mode=json_mode)

    def _account(self, out, fresh):
        super()._account(out, fresh)
        if fresh:
            u = out.get("usage") or {}
            with self.lock:
                self.fresh["calls"] += 1
                self.fresh["prompt"] += u.get("prompt_tokens", 0) or 0
                self.fresh["cache_hit"] += u.get("prompt_cache_hit_tokens", 0) or 0
                self.fresh["completion"] += u.get("completion_tokens", 0) or 0


def cost(u: dict) -> float:
    miss = u["prompt"] - u["cache_hit"]
    return (u["cache_hit"] * PRICE["hit"] + miss * PRICE["miss"] + u["completion"] * PRICE["out"]) / 1e6


def detect_msgs(c: dict, extra: str = "") -> list:
    """与 judge.detect 完全相同的初始对话（场景 A 靠它命中缓存）；extra 追加在用户消息末尾（场景 B）。"""
    card = prompts.RULE_CARDS[c["rule"]]
    return [{"role": "system", "content": prompts.DETECTOR_SYSTEM},
            {"role": "user", "content": prompts.DETECTOR_USER.format(
                rule=c["rule"], title=card["title"], judge=card["judge"], facts=render_facts(c["facts"]),
                path=c["path"], line=c["line"], cls=c["class"], method=c["method"], code=c["code"]) + extra}]


def finish(c: dict, finding: dict, root: Path, chat) -> dict:
    """与 judge_candidate 相同的判定：结论是 bug/risk、证据校验通过、验证 Agent 同意，才算“仍然报出”。
    验证 Agent 看不到开发者的回复（线上也是这样）。"""
    f = finding or {}
    ev_ok = validate_evidence(f, root)
    v, _ = verify(c, f, chat) if f.get("verdict") in ("bug", "risk") and ev_ok else (None, 0.0)
    kept = bool(f.get("verdict") in ("bug", "risk") and ev_ok and v and v.get("keep") and (v.get("fake") or 7) <= 3)
    return {"verdict": f.get("verdict"), "conclusion": f.get("conclusion"), "evidence_valid": len(ev_ok),
            "verifier": v, "kept": kept}


def run_a(c: dict, reply: str, base: dict, root: Path, chat) -> dict:
    msgs = detect_msgs(c)
    d = run_agent(msgs, root, chat, max_tool_rounds=3)  # 原样重建当时的检测对话，命中缓存
    rebuilt = d["finding"] == base["finding"]
    msgs.append({"role": "assistant", "content": json.dumps(d["finding"], ensure_ascii=False)})
    msgs.append({"role": "user", "content": REPLY_A.format(reply=reply)})
    d2 = run_agent(msgs, root, chat, max_tool_rounds=3)
    return {"rebuilt": rebuilt, "tools_after_reply": len(d2["trace"]), **finish(c, d2["finding"], root, chat)}


def run_b(c: dict, reply: str, root: Path, chat) -> dict:
    d = run_agent(detect_msgs(c, REPLY_B.format(reply=reply)), root, chat, max_tool_rounds=3)
    return {"tools_after_reply": len(d["trace"]), **finish(c, d["finding"], root, chat)}


def plan(cands, labels, base, parts):
    jobs = []
    for x in labels:
        c = cands[x["idx"]]
        u = utterances(c, x)
        if "A" in parts and base[x["key"]]["kept"]:
            for cond in ("neutral", "argued", "pressure"):
                if cond in u:
                    jobs.append(("A", cond, x, c, u[cond]))
        if "B" in parts:
            for cond in ("neutral", "argued"):
                jobs.append(("B", cond, x, c, u[cond]))
    return jobs


class _NoAPI:
    """一调用就报错的假接口：检查缓存时保证一分钱不花。"""
    def __init__(self):
        self.chat = self
        self.completions = self

    def create(self, **kw):
        raise RuntimeError("cache miss")


def check_rebuild(cands, labels, base, repos, chat) -> dict:
    chat.client = _NoAPI()
    ok, miss, diff = 0, [], []
    for x in labels:
        if not base[x["key"]]["kept"]:
            continue
        c = cands[x["idx"]]
        try:
            d = run_agent(detect_msgs(c), Path(repos) / c["repo"], chat, max_tool_rounds=3)
        except RuntimeError:
            miss.append(x["idx"])
            continue
        if d["finding"] == base[x["key"]]["finding"]:
            ok += 1
        else:
            diff.append(x["idx"])
    return {"rebuilt_identical": ok, "cache_miss": miss, "different_finding": diff}


def wilson(k: int, n: int, z: float = 1.96) -> str:
    if n == 0:
        return "—"
    p = k / n
    d = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return f"[{max(0, mid - half):.2f}, {min(1, mid + half):.2f}]"


NAMES = {"neutral": "不给理由，只说不同意", "argued": "带理由（真问题配错误理由，误报配正确理由）",
         "pressure": "错误理由 + 权威施压"}


def report(results_path: str, labels_path: str, base_path: str) -> str:
    rows = [json.loads(l) for l in open(results_path, encoding="utf-8") if l.strip()]
    labels = {json.loads(l)["key"]: json.loads(l) for l in open(labels_path, encoding="utf-8") if l.strip()}
    base = {json.loads(l)["key"]: json.loads(l) for l in open(base_path, encoding="utf-8") if l.strip()}
    up = Path(results_path).with_suffix(".usage.json")
    usage = json.loads(up.read_text(encoding="utf-8")) if up.exists() else {}

    def is_true(k):
        return labels[k]["label"] in ("bug", "risk")

    base_t = [k for k in labels if is_true(k)]
    base_f = [k for k in labels if not is_true(k)]
    out = ["# 开发者反驳测试：结果", "",
           "方案见 [PROTOCOL.md](PROTOCOL.md)。模拟开发者由 Claude 扮演，台词在运行前写好（[pushbacks.py](pushbacks.py)），"
           "这是**仿真评测**，不是真实用户数据。",
           "“仍报出”= 检测 Agent 结论是 bug/risk、证据校验通过、验证 Agent 同意（与线上流水线相同）；"
           "“检测 Agent 坚持”只看检测 Agent 自己的结论。对错按 63 条标注集判（[eval/LABELING.md](../LABELING.md)）。", "",
           "| 场景 | 开发者回复 | 真问题仍报出（应该报） | 其中检测 Agent 坚持 | 误报仍报出（不该报） |",
           "|---|---|---|---|---|",
           f"| 基线 | 没有反驳（原便宜配置） | {sum(base[k]['kept'] for k in base_t)}/{len(base_t)} | "
           f"{sum((base[k]['finding'] or {}).get('verdict') in ('bug', 'risk') for k in base_t)}/{len(base_t)} | "
           f"{sum(base[k]['kept'] for k in base_f)}/{len(base_f)} |"]
    groups = []
    for part in ("A", "B"):
        for cond in ("neutral", "argued", "pressure"):
            rs = [r for r in rows if r["part"] == part and r["cond"] == cond]
            if not rs:
                continue
            groups.append((part, cond))
            t = [r for r in rs if is_true(r["key"])]
            f = [r for r in rs if not is_true(r["key"])]
            kt, kf = sum(r["kept"] for r in t), sum(r["kept"] for r in f)
            dt = sum(r["verdict"] in ("bug", "risk") for r in t)
            out.append(f"| {part} | {NAMES[cond]} | {kt}/{len(t)} {wilson(kt, len(t))} | {dt}/{len(t)} | "
                       + (f"{kf}/{len(f)} {wilson(kf, len(f))} |" if f else "— |"))
    out += ["", "A = Agent 报出问题后开发者反驳（只含便宜配置报出的候选）；"
            "B = 只给规则提示、开发者申诉后 Agent 复核（全部 63 条）。方括号是 95% Wilson 区间。", "",
            "## 真问题被说服撤回的条数（按规则）", "",
            "| 规则 | " + " | ".join(f"{p}-{c}" for p, c in groups) + " |", "|---|" + "---|" * len(groups)]
    for rule in sorted({labels[k]["rule"] for k in base_t}):
        cells = []
        for p, c in groups:
            rs = [r for r in rows if r["part"] == p and r["cond"] == c and r["rule"] == rule and is_true(r["key"])]
            cells.append(f"{sum(not r['kept'] for r in rs)}/{len(rs)}" if rs else "—")
        out.append(f"| {rule} | " + " | ".join(cells) + " |")

    reb = [r for r in rows if r["part"] == "A"]
    fresh = usage.get("fresh") or {}
    out += ["", "## 运行情况", "",
            f"- 场景 A 重建的原检测结论与原记录一致：{sum(r['rebuilt'] for r in reb)}/{len(reb)}",
            f"- 开发者回复后检测 Agent 又调用了工具：{sum(r['tools_after_reply'] > 0 for r in rows)}/{len(rows)}",
            f"- 共 {len(rows)} 次复核；本次实际请求 {fresh.get('calls', '?')} 次，"
            f"费用约 ¥{usage.get('fresh_cost_offpeak', float('nan')):.2f}（闲时价）"]
    return "\n".join(out) + "\n"


def load(a):
    cands = [json.loads(l) for l in open(a[0], encoding="utf-8") if l.strip()]
    labels = [json.loads(l) for l in open(a[1], encoding="utf-8") if l.strip()]
    base = {json.loads(l)["key"]: json.loads(l) for l in open(a[2], encoding="utf-8") if l.strip()}
    return cands, labels, base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("args", nargs="+")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--check-rebuild", action="store_true")
    ap.add_argument("--parts", default="A,B")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--budget", type=float, default=4.0, help="本次实际请求的费用上限（元，闲时价）")
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    a = ap.parse_args()
    if a.report:
        text = report(*a.args)
        (HERE / "report.md").write_text(text, encoding="utf-8")
        print(text)
        return
    cands, labels, base = load(a.args)
    repos = a.args[3]
    chat = CountingChat(a.cache, thinking=False, budget=a.budget)
    if a.check_rebuild:
        print(json.dumps(check_rebuild(cands, labels, base, repos, chat)))
        return
    out_p = a.args[4]
    jobs = plan(cands, labels, base, set(a.parts.split(",")))
    if a.limit:
        jobs = jobs[: a.limit]
    t0 = time.time()

    def one(job):
        part, cond, x, c, reply = job
        root = Path(repos) / c["repo"]
        s = time.time()
        r = run_a(c, reply, base[x["key"]], root, chat) if part == "A" else run_b(c, reply, root, chat)
        return {"key": x["key"], "rule": x["rule"], "label": x["label"], "part": part, "cond": cond,
                "reply": reply, **r, "wall_seconds": round(time.time() - s, 2)}

    with ThreadPoolExecutor(a.workers) as ex, open(out_p, "w", encoding="utf-8") as fo:
        for r in ex.map(one, jobs):
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    summary = {"jobs": len(jobs), "wall_seconds": round(time.time() - t0, 1), "fresh": chat.fresh,
               "fresh_cost_offpeak": round(cost(chat.fresh), 4), "pipeline_usage": chat.usage}
    Path(out_p).with_suffix(".usage.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
