"""对规则层候选逐条运行：检测 Agent → 证据校验 → 验证 Agent，输出带全部中间结果的 JSONL。

用法：python run_judge.py <candidates.jsonl> <仓库目录> <输出.jsonl> [--thinking] [--limit N] [--workers 8] [--resume 上次结果.jsonl]

单条失败不影响整批：异常记成 status=error，和模型服务不可用一样标成“未经 Agent 复核”。
--resume：上次结果里 status 为 ok 的条目直接复用，其余（降级、出错、没跑到的）重跑。模型服务恢复后用它重放。
"""
import argparse
import collections
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from judge import Chat, judge_candidate  # noqa: E402


def key_of(c: dict) -> str:
    return f"{c['repo']}|{c['rule']}|{c['path']}|{c['line']}"


def judge_one(c: dict, root: Path, chat, max_tool_rounds: int = 3) -> dict:
    """单条隔离：任何意外异常都只影响这一条。"""
    try:
        return judge_candidate(c, root, chat, max_tool_rounds=max_tool_rounds)
    except Exception as e:  # noqa: BLE001
        return {"key": key_of(c), "repo": c["repo"], "rule": c["rule"], "path": c["path"], "line": c["line"],
                "finding": {}, "evidence_valid": 0, "evidence_total": 0, "tool_trace": [], "rounds": 0, "verifier": None,
                "kept": False, "status": "error", "needs_review": True, "error": f"{type(e).__name__}: {e}"[:200]}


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
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[1] / "eval" / "llm_cache"))
    ap.add_argument("--resume", help="上次的结果文件：status 为 ok 的条目复用，其余重跑")
    ap.add_argument("--pin-version", action="store_true", help="发布门禁用：先取当前模型指纹，其他版本的缓存一律不用")
    a = ap.parse_args()

    cands = [json.loads(l) for l in open(a.candidates, encoding="utf-8") if l.strip()]
    if a.only:
        keys = {json.loads(l)["key"] for l in open(a.only, encoding="utf-8") if l.strip()}
        cands = [c for c in cands if f"{c['repo']}|{c['rule']}|{c['path']}|{c['line']}" in keys]
    if a.limit:
        cands = cands[: a.limit]
    prev = {}
    if a.resume:
        prev = {r["key"]: r for r in map(json.loads, open(a.resume, encoding="utf-8"))
                if r.get("status", "ok") == "ok"}
    chat = Chat(a.cache, thinking=a.thinking)
    if a.pin_version:
        chat.pin_version()
    t0 = time.time()

    def one(c):
        if key_of(c) in prev:
            return prev[key_of(c)]
        return judge_one(c, Path(a.repos) / c["repo"], chat, max_tool_rounds=0 if a.no_tools else 3)

    status = collections.Counter()
    with ThreadPoolExecutor(a.workers) as ex, open(a.out, "w", encoding="utf-8") as fo:
        for r in ex.map(one, cands):
            status[r.get("status", "ok")] += 1
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    u = chat.usage
    summary = {"candidates": len(cands), "thinking": a.thinking, "tools": not a.no_tools, "reused": len(prev),
               "status": dict(status), "fingerprints": chat.fingerprints, "wall_seconds": round(time.time() - t0, 1), **u}
    Path(a.out).with_suffix(".usage.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
