"""人工核对用：按变异体列出 PR 模式报出的发现（* = 细粒度匹配器命中），以及验证 Agent 的理由。
用法（项目根目录）：python -I eval/prmode/audit.py <results.jsonl> <mutants.jsonl> <cfg> <intro|fix> [算子前缀,...] [--rejected]
--rejected：同时列出被验证 Agent 否掉的发现和理由。"""
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in ("eval/freescan", "eval/mutation", "scanner", "agent"):
    sys.path.insert(0, str(ROOT / p))
from posthoc import describes  # noqa: E402

res, mpath, cfg, kind = sys.argv[1:5]
ops = sys.argv[5].split(",") if len(sys.argv) > 5 and not sys.argv[5].startswith("--") else None
rej = "--rejected" in sys.argv
muts = [json.loads(l) for l in open(mpath, encoding="utf-8")]
by = collections.defaultdict(list)
for r in map(json.loads, open(res, encoding="utf-8")):
    if r["cfg"] == cfg and r["kind"] == kind:
        by[r["mid"]].append(r)
for mu in muts:
    if ops and not any(mu["op"].startswith(o) for o in ops):
        continue
    paths = {t["path"] for t in mu["targets"]}
    print(f"== {mu['id']}")
    for r in by[mu["id"]]:
        for f in r["findings"]:
            if not f["reported"] and not (rej and f.get("verifier")):
                continue
            hit = "*" if f["reported"] and describes(f, mu["op"], paths) else " "
            tag = "" if f["reported"] else "  [否掉] " + str((f.get("verifier") or {}).get("reason", ""))[:90]
            print(f"  {hit} {r['method']}: [{f.get('category')}/{f.get('verdict')}] {(f.get('title') or '')[:80]}{tag}")
