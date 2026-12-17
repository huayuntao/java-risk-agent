"""对照标注集（按规范逐条看代码标注），评估三层流水线：只用规则 / 规则 + 检测 Agent（含证据校验）/ 再加验证 Agent。

用法：python eval_judge.py <labels.jsonl> <输出报告.md> <结果1.jsonl>[=名称] [<结果2.jsonl>[=名称] ...]
labels.jsonl 每行：{"key": "repo|rule|path|line", "label": "bug" | "risk" | "not_issue", "note": "..."}
“真问题”= bug 或 risk。成本按 DeepSeek 官方价（deepseek-flash，元/百万 token）估算。
"""
import collections
import json
import sys
from pathlib import Path

PRICE = {"空闲": {"hit": 0.02, "miss": 1.0, "out": 4.0}, "高峰": {"hit": 0.04, "miss": 2.0, "out": 8.0}}


def prf(pred, gold, keys):
    tp = sum(1 for k in keys if pred.get(k) and gold[k])
    fp = sum(1 for k in keys if pred.get(k) and not gold[k])
    fn = sum(1 for k in keys if not pred.get(k) and gold[k])
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return p, r, tp, fp, fn


def main(labels_path, out, *runs):
    labels = {}
    for l in open(labels_path, encoding="utf-8"):
        if l.strip():
            x = json.loads(l)
            labels[x["key"]] = x
    gold = {k: v["label"] in ("bug", "risk") for k, v in labels.items()}
    keys = list(gold)
    n_pos = sum(gold.values())
    n_neg = len(gold) - n_pos
    cnt = collections.Counter(v["label"] for v in labels.values())
    lines = ["# 项目② 判定流水线评测", "",
             f"- 标注候选（按规范逐条看代码标注） {len(gold)} 条：真问题 {n_pos} 条（bug {cnt['bug']}，risk {cnt['risk']}），规则误报 {n_neg} 条。标注规范见 eval/LABELING.md",
             "- 精确率/召回率以“是否真问题”计；三分类准确率要求 bug/risk/not_issue 完全一致；误报过滤率 = 被正确排除的规则误报 / 规则误报总数",
             "", "| 配置 | 精确率 | 召回率 | 误报过滤率 | 三分类准确率 | FP | FN | 平均耗时/条 | 输入 token（缓存命中） | 输出 token（其中推理） | 成本（空闲/高峰） |",
             "|---|---|---|---|---|---|---|---|---|---|---|",
             f"| 只用规则 | {n_pos / len(gold):.3f} | 1.000 | 0% | — | {n_neg} | 0 | — | — | — | — |"]
    per_rule, errors, notes = [], [], []
    for spec in runs:
        path, _, name = spec.partition("=")
        name = name or Path(path).stem
        res = {r["key"]: r for r in (json.loads(l) for l in open(path, encoding="utf-8") if l.strip()) if r["key"] in gold}
        missing = [k for k in keys if k not in res]
        if missing:
            print(f"警告：{name} 缺少 {len(missing)} 条结果", file=sys.stderr)
        det = {k: (r["finding"] or {}).get("verdict") in ("bug", "risk") and r["evidence_valid"] > 0 for k, r in res.items()}
        kept = {k: r["kept"] for k, r in res.items()}
        exact = sum(1 for k, r in res.items() if (r["finding"] or {}).get("verdict") == labels[k]["label"])
        usage = json.loads(Path(path).with_suffix(".usage.json").read_text(encoding="utf-8"))
        miss = usage["prompt"] - usage["cache_hit"]
        cost = {k: (usage["cache_hit"] * v["hit"] + miss * v["miss"] + usage["completion"] * v["out"]) / 1e6 for k, v in PRICE.items()}
        avg_s = sum(r["seconds"] for r in res.values()) / max(len(res), 1)
        fails = sum(1 for r in res.values() if not r["finding"])
        rep = sum(1 for r in res.values() if r.get("repaired"))
        notes.append(f"- {name}：最终输出需要修复 {rep} 条，修复后仍无法解析 {fails} 条（按“不是问题”计）；"
                     f"平均每条调用工具 {sum(len(r['tool_trace']) for r in res.values()) / len(res):.1f} 次")
        for label, pred, last in ((f"{name}：规则 + 检测", det, False), (f"{name}：规则 + 检测 + 验证", kept, True)):
            p, r, tp, fp, fn = prf(pred, gold, keys)
            tok = (f"{usage['prompt']:,}（{usage['cache_hit']:,}）", f"{usage['completion']:,}（{usage['reasoning']:,}）",
                   f"¥{cost['空闲']:.2f} / ¥{cost['高峰']:.2f}") if last else ("", "", "")
            acc = f"{exact / len(res):.3f}" if not last else ""
            lines.append(f"| {label} | {p:.3f} | {r:.3f} | {(n_neg - fp) / n_neg:.0%} | {acc} | {fp} | {fn} | "
                         f"{avg_s:.1f}s | {tok[0]} | {tok[1]} | {tok[2]} |")
        by_rule = collections.defaultdict(list)
        for k in keys:
            by_rule[labels[k]["rule"]].append(k)
        for rule, ks in sorted(by_rule.items()):
            _, _, tp, fp, fn = prf(kept, gold, ks)
            neg = sum(1 for k in ks if not gold[k])
            per_rule.append(f"| {name} | {rule} | {len(ks)} | {len(ks) - neg} | {neg} | {fp} | {fn} |")
        for k in keys:
            if k in res and kept[k] != gold[k]:
                f = res[k]["finding"] or {}
                errors.append(f"- {name} · [{labels[k]['idx']}] `{k}`：标注 {labels[k]['label']}，模型 {f.get('verdict')}"
                              f"（验证 Agent keep={(res[k]['verifier'] or {}).get('keep')}）。模型结论：{f.get('conclusion', '')[:160]}")
    lines += [""] + notes + ["", "注：耗时为每条候选各步 API 耗时之和（检测各轮 + 验证）；token 和成本按每一步的实际用量累计，"
              "乘以 DeepSeek 官方单价。API 结果按内容缓存，重复运行不再计费，但报告里的用量和耗时取首次调用的原始值。",
              "", "## 按规则拆分（规则 + 检测 + 验证）", "",
              "| 配置 | 规则 | 候选 | 真问题 | 规则误报 | 保留下来的误报 | 漏掉的真问题 |", "|---|---|---|---|---|---|---|"]
    lines += per_rule
    lines += ["", "## 判错的条目", ""] + (errors or ["无"])
    Path(out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main(*sys.argv[1:])
