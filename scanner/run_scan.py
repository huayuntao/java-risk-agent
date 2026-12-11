"""批量扫描：对清单里的每个仓库跑规则层，输出候选（JSONL）和汇总（Markdown）。

用法：python -I run_scan.py <manifest.tsv> <仓库目录> <候选输出.jsonl> <汇总输出.md>
"""
import collections
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from checks import scan  # noqa: E402


def main(manifest, repos_dir, out_jsonl, out_md):
    rows = [l.split("\t") for l in Path(manifest).read_text(encoding="utf-8").splitlines()[1:] if l.strip()]
    rows = [r for r in rows if len(r) >= 7 and r[6] == "ok"]
    by_rule = collections.Counter()
    repos_with = collections.defaultdict(set)
    stats = collections.Counter()
    t0 = time.time()
    with open(out_jsonl, "w", encoding="utf-8") as f:
        for proj, full, branch, size, local, sha, status in rows:
            d = Path(repos_dir) / local
            if not d.exists():
                continue
            repo, cands = scan(d, local)
            stats["repos"] += 1
            stats["java_files"] += len(repo.files)
            stats[f"repos_{proj}"] += 1
            for c in cands:
                c["project"], c["github"], c["sha"] = proj, full, sha
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
                by_rule[c["rule"]] += 1
                repos_with[c["rule"]].add(local)
    lines = ["# 规则层扫描汇总", "",
             f"- 仓库 {stats['repos']} 个（" + "，".join(f"{k[6:]} {v}" for k, v in stats.items() if k.startswith('repos_')) + f"），Java 文件 {stats['java_files']} 个，用时 {time.time() - t0:.1f}s",
             "", "| 规则 | 候选数 | 涉及仓库数 |", "|---|---|---|"]
    for rule, n in by_rule.most_common():
        lines.append(f"| {rule} | {n} | {len(repos_with[rule])} |")
    Path(out_md).write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:5])
