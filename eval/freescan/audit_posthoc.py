"""事后归因的人工核对材料：按变异体列出变异体和原仓库在目标文件上报出的全部发现标题（* 表示 posthoc.py 的关键词匹配命中）。

用于核对关键词匹配和人工判断是否一致。输出含学生仓库名和发现标题，只在本地看，不公开。
用法（在项目根目录）：python eval/freescan/audit_posthoc.py <cheap|full> <算子前缀,逗号分隔>
"""
import json, sys
sys.path.insert(0, "eval/freescan"); sys.path.insert(0, "eval/mutation")
import posthoc
cfg, ops = sys.argv[1], sys.argv[2].split(",")
muts = [json.loads(l) for l in open("eval/mutation/mutants.jsonl") if l.strip()]
by = {}
for l in open("eval/freescan/results.jsonl"):
    r = json.loads(l)
    if r["cfg"] == cfg and r["kind"] in ("mutant", "original"):
        by.setdefault((r["kind"], r["mid"]), []).append(r)
for m in muts:
    if not any(m["op"].startswith(o) for o in ops):
        continue
    paths = {posthoc.norm_path(t["path"]) for t in m["targets"]}
    minus = [l[1:].strip()[:70] for l in m["diff"].splitlines() if l.startswith("-") and not l.startswith("---")][:2]
    plus = [l[1:].strip()[:70] for l in m["diff"].splitlines() if l.startswith("+") and not l.startswith("+++")][:2]
    print(f"\n## {m['id'][len(m['op'])+2:]} {m['note'][:40]} | -{minus} +{plus}")
    for kind in ("mutant", "original"):
        fs = [f for r in by.get((kind, m["id"]), []) for f in r["findings"] if f.get("reported")
              and any(posthoc.norm_path(e.get("path")) in paths for e in f.get("evidence_valid") or [])]
        print(f"  {kind[:3]}: " + " || ".join(("*" if posthoc.describes(f, m["op"], paths) else "") + (f.get("title") or "")[:48] for f in fs))
