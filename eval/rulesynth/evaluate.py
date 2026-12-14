"""合成规则的评测：留出召回、写对的代码上的误命中、98 个真实仓库全量复扫（方案见 PROTOCOL.md）。

用法：python -I evaluate.py [--rules rules/] [--out results/]
输出：results/heldout.json、results/realscan.json、results/sample_hits.jsonl（每条规则至多 25 个命中，交给 judge_hits.py）
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
from dsl import RepoFacts, run_rule, validate  # noqa: E402
from synth import evaluate as eval_pairs, load_examples  # noqa: E402

OPS = ["M5b_TX_DROP_MULTI_WRITE", "O1_UNLOCK_NO_OWNER_CHECK", "O2_LOCK_NO_TTL", "O3_CACHE_DELETE_FIRST"]


def wilson(k, n, z=1.96):
    if n == 0:
        return [None, None]
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(c - h, 3), round(c + h, 3)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rules", default=str(HERE / "rules"))
    ap.add_argument("--heldout", default=str(HERE / "heldout"))
    ap.add_argument("--orig-repos", default=str(ROOT / "data/repos"))
    ap.add_argument("--manifest", default=str(ROOT / "data/manifest.tsv"))
    ap.add_argument("--out", default=str(HERE / "results"))
    ap.add_argument("--per-rule", type=int, default=25)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rules = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in Path(a.rules).glob("*.json")}

    # 1) 留出召回 + 原方法误命中
    held = {}
    for op in OPS:
        if op == "O1_UNLOCK_NO_OWNER_CHECK":
            exs = load_examples(ROOT / "eval/mutation/mutants.jsonl", ROOT / "eval/mutation/repos", Path(a.orig_repos), op)
            folds = {"A": exs[6:], "B": exs[:6]}          # A 折的规则在 B 折的样本上测，反之亦然
            k = n = negk = 0
            for f, test in folds.items():
                ev = eval_pairs(validate(rules[op + f]["rule"]), test)
                k += len(ev["pos_hit"]); negk += len(ev["neg_hit"]); n += len(test)
                held[op + f] = {"n": len(test), "recall": round(ev["recall"], 3), "neg_rate": round(ev["neg_rate"], 3),
                                "missed": [e["id"] for e in ev["pos_miss"]], "neg_hit": [e["id"] for e in ev["neg_hit"]]}
            held[op] = {"n": n, "recall": round(k / n, 3), "recall_ci": wilson(k, n), "neg_rate": round(negk / n, 3),
                        "neg_ci": wilson(negk, n), "note": "两折交叉"}
        else:
            exs = load_examples(Path(a.heldout) / "mutants.jsonl", Path(a.heldout) / "repos", Path(a.orig_repos), op)
            ev = eval_pairs(validate(rules[op]["rule"]), exs)
            k, negk, n = len(ev["pos_hit"]), len(ev["neg_hit"]), len(exs)
            held[op] = {"n": n, "recall": round(k / n, 3), "recall_ci": wilson(k, n), "neg_rate": round(negk / n, 3),
                        "neg_ci": wilson(negk, n), "missed": [e["id"] for e in ev["pos_miss"]],
                        "neg_hit": [e["id"] for e in ev["neg_hit"]]}
        print(f"留出 {op}: 召回 {held[op]['recall']:.3f} {held[op]['recall_ci']}，原方法误命中 {held[op]['neg_rate']:.3f}"
              f"（n={held[op]['n']}）", flush=True)
    (out / "heldout.json").write_text(json.dumps(held, ensure_ascii=False, indent=1), encoding="utf-8")

    # 2) 98 个真实仓库全量复扫（O1 用 A 折的规则）
    rows = [l.split("\t") for l in Path(a.manifest).read_text(encoding="utf-8").splitlines()[1:] if l.strip()]
    repos = [r[4] for r in rows if len(r) >= 7 and r[6] == "ok" and (Path(a.orig_repos) / r[4]).exists()]
    use = {op: rules[op + ("A" if op.startswith("O1") else "")]["rule"] for op in OPS}
    comp = {op: validate(r) for op, r in use.items()}
    hits = {op: [] for op in OPS}
    n_methods, t_parse, t_rules = 0, 0.0, 0.0
    for rid in repos:
        t = time.time()
        f = RepoFacts(Path(a.orig_repos) / rid)
        t_parse += time.time() - t
        n_methods += len(f.methods)
        t = time.time()
        for op in OPS:
            for h in run_rule(comp[op], f):
                h["repo"] = rid
                hits[op].append(h)
        t_rules += time.time() - t
    real = {"repos": len(repos), "methods": n_methods, "parse_seconds": round(t_parse, 1),
            "rule_seconds": round(t_rules, 2), "per_rule": {}}
    rng = random.Random(20261214)
    with open(out / "sample_hits.jsonl", "w", encoding="utf-8") as fo:
        for op in OPS:
            hs = hits[op]
            real["per_rule"][op] = {"hits": len(hs), "repos_with_hit": len({h["repo"] for h in hs}),
                                    "rule_id": use[op].get("id"), "category": use[op].get("category")}
            sample = rng.sample(hs, min(a.per_rule, len(hs)))
            for h in sample:
                fo.write(json.dumps({"op": op, "category": use[op].get("category"), **h}, ensure_ascii=False) + "\n")
            print(f"复扫 {op}: 命中 {len(hs)} 个方法（{real['per_rule'][op]['repos_with_hit']} 个仓库），抽 {len(sample)}",
                  flush=True)
    (out / "realscan.json").write_text(json.dumps(real, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "all_hits.json").write_text(json.dumps(hits, ensure_ascii=False), encoding="utf-8")
    print(f"共 {len(repos)} 个仓库、{n_methods:,} 个方法；解析 {t_parse:.0f}s，执行规则 {t_rules:.1f}s")


if __name__ == "__main__":
    main()
