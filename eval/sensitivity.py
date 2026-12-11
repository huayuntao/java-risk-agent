"""标注集的敏感性分析：样本小、有重复、有歧义时，结论还站得住吗？

用法：python sensitivity.py <labels.jsonl> <candidates.jsonl> <输出.md> <结果.jsonl>=名称 [...]

三种口径：
  全部       63 条原样计算
  去掉歧义   去掉 labels.jsonl 里 ambiguous=true 的条目
  去重       同一仓库、同一规则、同一文件的多条候选只算一条（取行号最小的），
             并且代码片段完全相同的候选（不同仓库复制的同一份代码）也只算一条
每个口径给出精确率、召回率及 Wilson 95% 置信区间。只读结果文件，不调用模型。
"""
import hashlib
import json
import math
import sys
from pathlib import Path


def wilson(k, n, z=1.96):
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def main(labels_path, cands_path, out, *runs):
    labels = [json.loads(l) for l in open(labels_path, encoding="utf-8") if l.strip()]
    cands = [json.loads(l) for l in open(cands_path, encoding="utf-8") if l.strip()]
    gold = {x["key"]: x["label"] in ("bug", "risk") for x in labels}
    ambiguous = {x["key"] for x in labels if x.get("ambiguous")}

    # 去重：先按 (仓库, 规则, 文件) 取行号最小的一条，再按 (规则, 代码片段哈希) 去掉跨仓库的复制代码
    by_file = {}
    for x in sorted(labels, key=lambda x: (x["key"].rsplit("|", 1)[0], int(x["key"].rsplit("|", 1)[1]))):
        by_file.setdefault(x["key"].rsplit("|", 1)[0], x["key"])
    seen_code, dedup = set(), []
    for key in by_file.values():
        c = cands[next(x["idx"] for x in labels if x["key"] == key)]
        h = (c["rule"], hashlib.sha1("".join(c["code"].split()).encode()).hexdigest())
        if h in seen_code:
            continue
        seen_code.add(h)
        dedup.append(key)

    views = {"全部": list(gold), "去掉歧义": [k for k in gold if k not in ambiguous], "去重": dedup}
    lines = ["# 标注集敏感性分析", "",
             f"- 歧义条目 {len(ambiguous)} 条（见 eval/LABEL_REVIEW.md）；去重后剩 {len(dedup)} 条",
             "- 区间为 Wilson 95% 置信区间；“保留”指走完检测、证据校验和验证后仍保留的结论", "",
             "| 配置 | 口径 | 条数（真问题/误报） | 精确率 [95% 区间] | 召回率 [95% 区间] | FP | FN |",
             "|---|---|---|---|---|---|---|"]
    for spec in runs:
        path, _, name = spec.partition("=")
        res = {r["key"]: r for r in (json.loads(l) for l in open(path, encoding="utf-8") if l.strip())}
        for view, keys in views.items():
            pos = sum(gold[k] for k in keys)
            tp = sum(1 for k in keys if res[k]["kept"] and gold[k])
            fp = sum(1 for k in keys if res[k]["kept"] and not gold[k])
            fn = pos - tp
            pl, ph = wilson(tp, tp + fp)
            rl, rh = wilson(tp, pos)
            lines.append(f"| {name} | {view} | {len(keys)}（{pos}/{len(keys) - pos}） | {tp / max(tp + fp, 1):.3f} [{pl:.2f}, {ph:.2f}] | "
                         f"{tp / max(pos, 1):.3f} [{rl:.2f}, {rh:.2f}] | {fp} | {fn} |")
    for view, keys in views.items():
        pos = sum(gold[k] for k in keys)
        pl, ph = wilson(pos, len(keys))
        lines.append(f"| 只用规则 | {view} | {len(keys)}（{pos}/{len(keys) - pos}） | {pos / len(keys):.3f} [{pl:.2f}, {ph:.2f}] | 1.000 | {len(keys) - pos} | 0 |")
    Path(out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main(*sys.argv[1:])
