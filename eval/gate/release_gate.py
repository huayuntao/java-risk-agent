"""发布前回归门禁（上线演练 A5，方案见 PROTOCOL.md）：换模型、换提示词、换配置之前，候选版本必须在标注集和变异集上不比基线差。

用法：python release_gate.py <labels.jsonl> <基线结果.jsonl> <候选结果.jsonl> [--mut 基线变异结果.jsonl 候选变异结果.jsonl] [--out 报告.md]
结果文件是 agent/run_judge.py 的输出（变异集是 eval/mutation/judged.jsonl 的格式，可用 --mut-config 选配置）。
退出码：0 = PASS 或 WARN（可以发布，WARN 要看翻转清单），1 = FAIL（不发布）。

门槛（2026-12-17 写定；改门槛本身要单独评审，不能为了让某个候选通过而改）：
  G1 标注集上漏掉的真问题（FN）≤ 基线 + 1；
  G2 标注集上保留下来的规则误报（FP）≤ 基线 + 2；
  G3 变异集上检出的变异体 ≥ 基线 − 2（变异体都是真 bug）；
  G4 没有 status 不是 ok 的条目（模型不可用或输出坏掉的结果不能拿来放行）；
  G5 候选结果必须全部来自同一个已知的模型指纹（12:36 加：缓存键只有模型别名时，老缓存会让门禁假通过）；
  W1 标注集上结论（是否报出）翻转超过 10%：即使 G1～G5 都过，也要人工看翻转清单再发布；
  W2 平均每条候选的输入 token 变化超过 20%：结论没变，但成本和耗时变了，要重新算预算和限额（看完 1017 → 1214 的真实升级后才加的）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load(path, key="key", where=None):
    out = {}
    for l in open(path, encoding="utf-8"):
        if l.strip():
            r = json.loads(l)
            if where is None or all(r.get(k) == v for k, v in where.items()):
                out[r[key]] = r
    return out


def gate(labels, base, cand, mut_base=None, mut_cand=None, fingerprints=None, usage=None):
    gold = {k: v["label"] in ("bug", "risk") for k, v in labels.items()}
    res = {"checks": [], "flips": []}

    def stat(rs):
        fn = sum(1 for k, g in gold.items() if g and not (rs.get(k) or {}).get("kept"))
        fp = sum(1 for k, g in gold.items() if not g and (rs.get(k) or {}).get("kept"))
        missing = sum(1 for k in gold if k not in rs)
        bad = sum(1 for k in gold if k in rs and rs[k].get("status", "ok") != "ok")
        return fn, fp, missing, bad
    bfn, bfp, _, _ = stat(base)
    cfn, cfp, cmiss, cbad = stat(cand)
    res["checks"].append(("G1", "标注集漏掉的真问题", f"基线 {bfn} → 候选 {cfn}", cfn <= bfn + 1))
    res["checks"].append(("G2", "标注集保留的规则误报", f"基线 {bfp} → 候选 {cfp}", cfp <= bfp + 2))
    if mut_base is not None:
        bm, cm = sum(bool(r.get("kept")) for r in mut_base.values()), sum(bool(mut_cand.get(k, {}).get("kept")) for k in mut_base)
        res["checks"].append(("G3", "变异集检出", f"基线 {bm}/{len(mut_base)} → 候选 {cm}/{len(mut_base)}", cm >= bm - 2))
        cbad += sum(1 for r in mut_cand.values() if r.get("status", "ok") != "ok")
    res["checks"].append(("G4", "结果不完整或降级的条目", f"缺 {cmiss} 条，状态不是 ok 的 {cbad} 条", cmiss == 0 and cbad == 0))
    fps = fingerprints or {}
    ok5 = len(fps) == 1 and "unknown" not in fps
    res["checks"].append(("G5", "候选结果的模型版本", "、".join(f"{k[:8]} {v} 步" for k, v in sorted(fps.items())) or "没有版本记录", ok5))
    for k in gold:
        b, c = bool((base.get(k) or {}).get("kept")), bool((cand.get(k) or {}).get("kept"))
        if b != c:
            res["flips"].append({"key": k, "label": labels[k]["label"], "base": b, "cand": c,
                                 "cand_verdict": ((cand.get(k) or {}).get("finding") or {}).get("verdict")})
    rate = len(res["flips"]) / len(gold)
    res["flip_rate"] = rate
    res["cost"] = None
    if usage and all(u and u.get("candidates") and u.get("prompt") for u in usage):
        b, c = (u["prompt"] / u["candidates"] for u in usage)
        res["cost"] = {"base": b, "cand": c, "change": c / b - 1}
    warn = rate > 0.10 or (res["cost"] is not None and abs(res["cost"]["change"]) > 0.20)
    res["verdict"] = "FAIL" if not all(ok for *_, ok in res["checks"]) else ("WARN" if warn else "PASS")
    return res


def render(res, base_name, cand_name):
    L = [f"### 门禁：{cand_name} 对比 {base_name} → **{res['verdict']}**", "", "| 门槛 | 内容 | 数值 | 结果 |", "|---|---|---|---|"]
    L += [f"| {g} | {d} | {v} | {'过' if ok else '**不过**'} |" for g, d, v, ok in res["checks"]]
    L.append(f"| W1 | 标注集结论翻转 | {len(res['flips'])} 条（{res['flip_rate']:.0%}） | {'要人工看' if res['flip_rate'] > 0.10 else '过'} |")
    c = res.get("cost")
    L.append("| W2 | 平均每条候选的输入 token | " + (f"基线 {c['base']:,.0f} → 候选 {c['cand']:,.0f}（{c['change']:+.0%}） | {'要重新算预算' if abs(c['change']) > 0.20 else '过'} |"
                                             if c else "没有用量记录 | 没检查 |"))
    if res["flips"]:
        L += ["", "翻转清单（规则：标注 / 基线是否报出 → 候选是否报出；只写规则名，不写仓库和路径）："]
        L += [f"- {f['key'].split('|')[1]}：标注 {f['label']}，{'报' if f['base'] else '不报'} → {'报' if f['cand'] else '不报'}"
              f"（候选结论 {f['cand_verdict']}）{'，变好' if f['cand'] == (f['label'] != 'not_issue') else '，变差'}" for f in res["flips"]]
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("labels")
    ap.add_argument("base")
    ap.add_argument("cand")
    ap.add_argument("--mut", nargs=2, metavar=("BASE", "CAND"))
    ap.add_argument("--mut-config", nargs=2, default=["cheap", "cheap"], metavar=("BASE_CFG", "CAND_CFG"))
    ap.add_argument("--out")
    a = ap.parse_args()
    labels = load(a.labels)
    mb = mc = None
    if a.mut:
        mb = load(a.mut[0], where={"config": a.mut_config[0]})
        mc = load(a.mut[1], where={"config": a.mut_config[1]})
    fps = {}
    for p in [a.cand] + ([a.mut[1]] if a.mut else []):   # 版本记录在结果旁边的 .usage.json 里
        u = Path(p).with_suffix(".usage.json")
        for k, v in (json.loads(u.read_text(encoding="utf-8")).get("fingerprints") or {"unknown": 0} if u.exists() else {"unknown": 0}).items():
            fps[k] = fps.get(k, 0) + v
    usage = [json.loads(u.read_text(encoding="utf-8")) if u.exists() else None for u in (Path(p).with_suffix(".usage.json") for p in (a.base, a.cand))]
    res = gate(labels, load(a.base), load(a.cand), mb, mc, fps, usage)
    text = render(res, Path(a.base).stem, Path(a.cand).stem)
    if a.out:
        with open(a.out, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    sys.exit(1 if res["verdict"] == "FAIL" else 0)


if __name__ == "__main__":
    main()
