"""把合成规则在真实仓库上的抽样命中交给自由扫描的最好配置（思考 + 验证 Agent）审查（方案见 PROTOCOL.md）。

“Agent 确认” = 这个方法上报出了同类别的发现（证据校验通过、验证 Agent 保留）。
用法：python -I judge_hits.py [--workers 8]
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(HERE))
from dsl import RepoFacts  # noqa: E402
from free_scan import scan_unit, unit_of  # noqa: E402
from judge import Chat  # noqa: E402
from synth import cost  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hits", default=str(HERE / "results/sample_hits.jsonl"))
    ap.add_argument("--orig-repos", default=str(ROOT / "data/repos"))
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    ap.add_argument("--out", default=str(HERE / "results/judged_hits.jsonl"))
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    hits = [json.loads(l) for l in open(a.hits, encoding="utf-8")]
    chat = Chat(a.cache, thinking=True)
    facts = {}

    def one(h):
        root = Path(a.orig_repos) / h["repo"]
        if h["repo"] not in facts:
            facts[h["repo"]] = RepoFacts(root)
        m = next(x for x in facts[h["repo"]].methods
                 if x.cls.file.rel == h["path"] and x.cls.name == h["class"] and x.name == h["method"])
        r = scan_unit(unit_of(m), root, chat, verify=True)
        rep = [f for f in r["findings"] if f.get("reported")]
        same = [f for f in rep if f.get("category") == h["category"]]
        return {**h, "confirmed": bool(same), "reported": len(rep),
                "same_category": [{k: f.get(k) for k in ("category", "severity", "title", "explanation")} for f in same],
                "other": [{k: f.get(k) for k in ("category", "title")} for f in rep if f not in same],
                "seconds": r["seconds"]}

    # 先串行解析各仓库（RepoFacts 不是线程安全的），再并发调模型
    for h in hits:
        if h["repo"] not in facts:
            facts[h["repo"]] = RepoFacts(Path(a.orig_repos) / h["repo"])
    with ThreadPoolExecutor(a.workers) as ex:
        res = list(ex.map(one, hits))
    with open(a.out, "w", encoding="utf-8") as f:
        for r in res:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    by = {}
    for r in res:
        b = by.setdefault(r["op"], [0, 0])
        b[0] += r["confirmed"]; b[1] += 1
    for op, (k, n) in by.items():
        print(f"{op}: Agent 确认 {k}/{n}")
    u = chat.usage
    summary = {"by_op": by, "usage": u, "cost_yuan": round(cost(u), 3), "units": len(res),
               "cost_per_unit": round(cost(u) / max(len(res), 1), 4)}
    (Path(a.out).with_suffix(".summary.json")).write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"费用 ¥{summary['cost_yuan']}（每个方法 ¥{summary['cost_per_unit']}）")


if __name__ == "__main__":
    main()
