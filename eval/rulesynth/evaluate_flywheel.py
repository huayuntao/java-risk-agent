"""误报回流（方案附录，看过第一版结果后加的）：评测回流后的新规则。

- 留出召回和原方法误命中：与第一版同一批留出变异体；
- 真实仓库命中数：与第一版对比；
- 新抽 25 个命中（排除第一版已经复核过、并用作反例的方法），交给 judge_hits.py 复核，得到回流后的精确率。
用法：python -I evaluate_flywheel.py --op M5b_TX_DROP_MULTI_WRITE --tag _v2
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
from dsl import RepoFacts, run_rule, validate  # noqa: E402
from evaluate import wilson  # noqa: E402
from synth import evaluate as eval_pairs, load_examples  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--op", required=True)
    ap.add_argument("--tag", default="_v2")
    ap.add_argument("--orig-repos", default=str(ROOT / "data/repos"))
    ap.add_argument("--manifest", default=str(ROOT / "data/manifest.tsv"))
    ap.add_argument("--judged", default=str(HERE / "results/judged_hits.jsonl"))
    ap.add_argument("--per-rule", type=int, default=25)
    a = ap.parse_args()
    rule = json.loads((HERE / "rules" / f"{a.op}{a.tag}.json").read_text(encoding="utf-8"))["rule"]
    comp = validate(rule)
    out = {"op": a.op, "tag": a.tag, "rule": rule}
    exs = load_examples(HERE / "heldout/mutants.jsonl", HERE / "heldout/repos", Path(a.orig_repos), a.op)
    ev = eval_pairs(comp, exs)
    k, n = len(ev["pos_hit"]), len(exs)
    out["heldout"] = {"n": n, "recall": round(k / n, 3), "recall_ci": wilson(k, n),
                      "neg_rate": round(len(ev["neg_hit"]) / n, 3), "missed": [e["id"] for e in ev["pos_miss"]]}
    tr = eval_pairs(comp, load_examples(ROOT / "eval/mutation/mutants.jsonl", ROOT / "eval/mutation/repos",
                                        Path(a.orig_repos), a.op))
    out["train_recall"] = round(tr["recall"], 3)
    print(f"留出召回 {out['heldout']['recall']:.3f} {out['heldout']['recall_ci']}，原方法误命中 {out['heldout']['neg_rate']:.3f}；"
          f"训练正例召回 {out['train_recall']:.3f}")
    rows = [l.split("\t") for l in Path(a.manifest).read_text(encoding="utf-8").splitlines()[1:] if l.strip()]
    repos = [r[4] for r in rows if len(r) >= 7 and r[6] == "ok" and (Path(a.orig_repos) / r[4]).exists()]
    hits = []
    for rid in repos:
        for h in run_rule(comp, RepoFacts(Path(a.orig_repos) / rid)):
            h["repo"] = rid
            hits.append(h)
    judged = {(r["repo"], r["path"], r["class"], r["method"]) for r in map(json.loads, open(a.judged, encoding="utf-8"))
              if r["op"] == a.op}
    fresh = [h for h in hits if (h["repo"], h["path"], h["class"], h["method"]) not in judged]
    out["real_hits"] = len(hits)
    out["real_repos_with_hit"] = len({h["repo"] for h in hits})
    out["real_hits_not_judged_before"] = len(fresh)
    sample = random.Random(20261214).sample(fresh, min(a.per_rule, len(fresh)))
    with open(HERE / f"results/sample_hits{a.tag}.jsonl", "w", encoding="utf-8") as f:
        for h in sample:
            f.write(json.dumps({"op": a.op, "category": rule.get("category"), **h}, ensure_ascii=False) + "\n")
    print(f"真实仓库命中 {len(hits)} 个方法（{out['real_repos_with_hit']} 个仓库），其中第一版没复核过的 {len(fresh)} 个，抽 {len(sample)}")
    (HERE / f"results/flywheel{a.tag}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
