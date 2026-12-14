"""留出集：用和 build_mutants.py 完全相同的选点、去重和种子，取每类抽样之后剩下的点（合成器看不到）。

用法：python -I build_heldout.py <manifest.tsv> <仓库目录> <输出目录> [--ops M5b_TX_DROP_MULTI_WRITE,O2_LOCK_NO_TTL,O3_CACHE_DELETE_FIRST]
输出：<输出目录>/repos/<变异体 id>/、<输出目录>/mutants.jsonl（格式与 eval/mutation/mutants.jsonl 相同）。
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import random
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "mutation"))
import build_mutants as B  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("repos")
    ap.add_argument("out")
    ap.add_argument("--ops", default="M5b_TX_DROP_MULTI_WRITE,O2_LOCK_NO_TTL,O3_CACHE_DELETE_FIRST")
    ap.add_argument("--per-op", type=int, default=12)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--used", default=str(HERE.parent / "mutation" / "mutants.jsonl"))
    a = ap.parse_args()
    want = set(a.ops.split(","))
    used = {json.loads(l)["dedupe_hash"] for l in open(a.used, encoding="utf-8")}
    rows = [l.split("\t") for l in Path(a.manifest).read_text(encoding="utf-8").splitlines()[1:] if l.strip()]
    rows = [r for r in rows if len(r) >= 7 and r[6] == "ok"]
    sites = []
    for r in rows:                      # 与 build_mutants.main 相同的遍历顺序（全部算子都跑，保证列表顺序一致）
        d = Path(a.repos) / r[4]
        if not d.exists():
            continue
        repo = B.Repo(d)
        for op in B.OPS:
            for st in op(repo):
                st["repo"] = r[4]
                st["dedupe"] = B.edited_methods_text(repo, st)
                sites.append(st)
    by_op = {}
    for st in sites:
        by_op.setdefault(st["op"], []).append(st)
    rng = random.Random(a.seed)
    held, summary = [], []
    for op in sorted(by_op):            # 同样的顺序消耗随机数，保证抽样结果与原实验一致
        lst = by_op[op][:]
        rng.shuffle(lst)
        seen, uniq = set(), []
        for st in lst:
            if st["dedupe"] not in seen:
                seen.add(st["dedupe"])
                uniq.append(st)
        if op not in want:
            continue
        first = uniq[: a.per_op]
        rest = uniq[a.per_op:]
        hashes = {hashlib.sha1(s["dedupe"].encode()).hexdigest()[:12] for s in first}
        assert hashes <= used, f"{op}: 重算的抽样与原实验不一致"
        assert not ({hashlib.sha1(s["dedupe"].encode()).hexdigest()[:12] for s in rest} & used)
        summary.append(f"{op}: 去重后 {len(uniq)}，原实验用了 {len(first)}，留出 {len(rest)}")
        held += rest
    print("\n".join(summary))
    out = Path(a.out)
    if (out / "repos").exists():
        shutil.rmtree(out / "repos")
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "mutants.jsonl", "w", encoding="utf-8") as f:
        for i, st in enumerate(held):
            mid = f"{st['op']}__{st['repo']}__H{i:03d}"
            dst = out / "repos" / mid
            B.copy_repo(Path(a.repos) / st["repo"], dst)
            diffs = []
            for rel, edits in st["edits"].items():
                old = (Path(a.repos) / st["repo"] / rel).read_bytes()
                new = B.apply(old, edits)
                (dst / rel).write_bytes(new)
                diffs += difflib.unified_diff(old.decode("utf-8", "replace").splitlines(),
                                              new.decode("utf-8", "replace").splitlines(),
                                              f"a/{rel}", f"b/{rel}", n=2, lineterm="")
            rec = {"id": mid, "op": st["op"], "family": st["family"], "expect_rule": st["expect_rule"],
                   "repo": st["repo"], "targets": st["targets"], "note": st["note"], "diff": "\n".join(diffs),
                   "dedupe_hash": hashlib.sha1(st["dedupe"].encode()).hexdigest()[:12]}
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    (out / "summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
    print(f"留出变异体 {len(held)} 个 → {out}")


if __name__ == "__main__":
    main()
