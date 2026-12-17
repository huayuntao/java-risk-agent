"""发布门禁的变异集部分：只用便宜配置重判 eval/mutation 的变异体候选，输出格式和 judged.jsonl 相同，供 release_gate.py --mut 使用。

用法：python eval/gate/run_mut.py <mutants.jsonl> <变异体仓库目录> <基线 judged.jsonl> <输出.jsonl> --cache <空缓存目录> [--limit N]
只判基线里有的条目（同一批键），保证两边可比。--limit 按变异算子均匀抽。
"""
import argparse
import collections
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve()
for d in ("agent", "scanner", "eval/mutation"):
    sys.path.insert(0, str(HERE.parents[2] / d))
from checks import scan  # noqa: E402
from judge import Chat  # noqa: E402
from run_judge import judge_one, key_of  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    for x in ("mutants", "repos", "base", "out"):
        ap.add_argument(x)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    base = [json.loads(l) for l in open(a.base, encoding="utf-8") if l.strip()]
    base = {r["key"]: r for r in base if r["config"] == "cheap"}
    op = {m["id"]: m.get("op") for m in map(json.loads, open(a.mutants, encoding="utf-8"))}
    jobs = []
    for mid in sorted({r["mutant"] for r in base.values() if r["version"] == "mutant"}):
        for c in scan(Path(a.repos) / mid, mid)[1]:
            if key_of(c) in base:
                jobs.append((op.get(mid), mid, c))
    missing = {k for k, r in base.items() if r["version"] == "mutant"} - {key_of(c) for *_, c in jobs}
    print(f"基线变异体候选 {sum(r['version'] == 'mutant' for r in base.values())} 条，能重新定位 {len(jobs)} 条，缺 {len(missing)} 条")
    if a.limit and a.limit < len(jobs):   # 各算子轮流取
        by = collections.defaultdict(list)
        for j in jobs:
            by[j[0]].append(j)
        picked = []
        while len(picked) < a.limit:
            for k in sorted(by, key=str):
                if by[k] and len(picked) < a.limit:
                    picked.append(by[k].pop(0))
        jobs = picked
    chat = Chat(a.cache, thinking=False)
    chat.pin_version()
    t0 = time.time()

    def one(j):
        _, mid, c = j
        return {"mutant": mid, "version": "mutant", "config": "cheap", **judge_one(c, Path(a.repos) / mid, chat)}

    with ThreadPoolExecutor(a.workers) as ex, open(a.out, "w", encoding="utf-8") as fo:
        for r in ex.map(one, jobs):
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    s = {"candidates": len(jobs), "fingerprints": chat.fingerprints, "wall_seconds": round(time.time() - t0, 1), **chat.usage}
    Path(a.out).with_suffix(".usage.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
    print(json.dumps(s))


if __name__ == "__main__":
    main()
