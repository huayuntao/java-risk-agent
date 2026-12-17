"""对抽中的真实提交跑 PR 模式（便宜配置，固定模型版本）。

用法：python run_prnoise.py <工作目录> --cache <缓存目录> [--limit N] [--workers 4]
输出 <工作目录>/results.jsonl：每行一个 PR 的 review_pr 结果 + 评论 Markdown；<工作目录>/results.usage.json：用量和费用。
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_sample import git  # noqa: E402
from judge import Chat  # noqa: E402
from pr_review import reported, review_pr, to_markdown  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("work")
    ap.add_argument("--cache", required=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    work = Path(a.work)
    rows = [r for r in map(json.loads, open(work / "sample.jsonl", encoding="utf-8")) if r["run"]]
    rows = rows[: a.limit] if a.limit else rows
    pin = Chat(a.cache, thinking=False)
    fp = pin.pin_version()
    chats = []

    def one(r):
        chat = Chat(a.cache, thinking=False)   # 每个 PR 一个 Chat：截止时间按 PR 算，和线上一样
        chat.pinned = fp
        chats.append(chat)
        wt = work / "wt" / r["repo"]
        diff = git(wt, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--unified=3", f"{r['sha']}^", r["sha"], "--", "*.java")
        t0 = time.time()
        pr = review_pr(wt, diff, chat, verify=False)
        return {**{k: r[k] for k in ("repo", "sha", "java_files", "methods", "diff_lines")}, "wall": round(time.time() - t0, 1),
                "status": pr["status"], "n_reported": len(reported(pr)), "pr": pr, "markdown": to_markdown(pr)}

    t0 = time.time()
    with ThreadPoolExecutor(a.workers) as ex, open(work / "results.jsonl", "w", encoding="utf-8") as fo:
        res = list(ex.map(one, rows))
        for r in res:
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    u = {k: sum(c.usage[k] for c in chats) for k in ("calls", "prompt", "cache_hit", "completion", "cached_steps")}
    fps = {}
    for c in chats:
        for k, v in c.fingerprints.items():
            fps[k] = fps.get(k, 0) + v
    cost = (u["cache_hit"] * 0.02 + (u["prompt"] - u["cache_hit"]) * 1.0 + u["completion"] * 4.0) / 1e6
    s = {"prs": len(res), "methods": sum(len(r["pr"]["methods"]) for r in res), "reported": sum(r["n_reported"] for r in res),
         "status": {x: sum(r["status"] == x for r in res) for x in ("ok", "degraded")}, "fingerprints": fps, **u,
         "cost_offpeak_incl_cached": round(cost, 4), "wall": round(time.time() - t0, 1)}
    (work / "results.usage.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
    print(json.dumps(s, ensure_ascii=False))
    for r in res:
        print(r["methods"], "方法", r["diff_lines"], "行", f"{r['wall']}s", "报出", r["n_reported"])


if __name__ == "__main__":
    main()
