"""对规则层候选逐条运行：检测 Agent → 证据校验 → 验证 Agent，输出带全部中间结果的 JSONL。

用法：python run_judge.py <candidates.jsonl> <仓库目录> <输出.jsonl> [--thinking] [--limit N] [--workers 8]
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from judge import Chat, judge_candidate  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("candidates")
    ap.add_argument("repos")
    ap.add_argument("out")
    ap.add_argument("--thinking", action="store_true")
    ap.add_argument("--no-tools", action="store_true", help="消融：检测 Agent 不能调用工具，只看规则给的代码片段")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", help="只跑这个 labels.jsonl 里出现的候选")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--cache", default="/root/autodl-tmp/jobprep/java-risk-agent/eval/llm_cache")
    a = ap.parse_args()

    cands = [json.loads(l) for l in open(a.candidates, encoding="utf-8") if l.strip()]
    if a.only:
        keys = {json.loads(l)["key"] for l in open(a.only, encoding="utf-8") if l.strip()}
        cands = [c for c in cands if f"{c['repo']}|{c['rule']}|{c['path']}|{c['line']}" in keys]
    if a.limit:
        cands = cands[: a.limit]
    chat = Chat(a.cache, thinking=a.thinking)
    t0 = time.time()

    def one(c):
        return judge_candidate(c, Path(a.repos) / c["repo"], chat, max_tool_rounds=0 if a.no_tools else 3)

    with ThreadPoolExecutor(a.workers) as ex, open(a.out, "w", encoding="utf-8") as fo:
        for r in ex.map(one, cands):
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    u = chat.usage
    summary = {"candidates": len(cands), "thinking": a.thinking, "tools": not a.no_tools,
               "wall_seconds": round(time.time() - t0, 1), **u}
    Path(a.out).with_suffix(".usage.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
