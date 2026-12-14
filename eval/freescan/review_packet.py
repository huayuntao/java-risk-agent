"""把抽样单元上报出的发现整理成复核材料：每条发现附上证据行前后的代码（不公开，含学生代码）。

用法：python review_packet.py <results.jsonl> <原仓库目录> <cfg> [起始序号] [条数]
序号和 run_freescan.py 生成 sample_findings.md 时的抽样一致（便宜配置超过 40 条时按同一种子抽 40 条）。
"""
import json
import random
import sys
from pathlib import Path

SEED = 20261211


def rows_of(results, cfg):
    rng = random.Random(SEED)
    out = []
    for c in ("cheap", "full"):
        fs = [(r, i, f) for r in results if r["cfg"] == c and r["kind"] == "sample" for i, f in enumerate(r["findings"]) if f["reported"]]
        if c == "cheap" and len(fs) > 40:
            fs = rng.sample(fs, 40)
        if c == cfg:
            out = fs
    return out


def main(res_path, repos, cfg, start=0, n=10):
    results = [json.loads(l) for l in open(res_path, encoding="utf-8")]
    rows = rows_of(results, cfg)
    print(f"{cfg}: 共 {len(rows)} 条")
    for k, (r, i, f) in enumerate(rows[int(start):int(start) + int(n)], int(start)):
        print(f"\n### #{k} {r['repo']}|{r['path']}|{r['class']}.{r['method']}|{i}")
        print(f"[{f.get('category')}/{f.get('verdict')}] {f.get('title')}\n解释：{(f.get('explanation') or '')[:300]}")
        shown = set()
        for e in f["evidence_valid"][:2]:
            p = Path(repos) / r["repo"] / e["path"]
            if (e["path"], e["line"]) in shown or not p.exists():
                continue
            shown.add((e["path"], e["line"]))
            ls = p.read_text("utf-8", "replace").splitlines()
            ln = int(e["line"])
            print(f"--- {e['path']}:{ln}")
            for j in range(max(0, ln - 7), min(len(ls), ln + 6)):
                print(f"{j + 1:>5} {ls[j][:140]}")


if __name__ == "__main__":
    main(*sys.argv[1:])
