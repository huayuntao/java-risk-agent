"""把 results.json（修复前 pre / 修复后 post）整理成 report.md。用法：python eval/faults/make_report.py <results.json>"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def cell(x):
    tp = f"{x['tp_kept']}/41"
    extra = []
    if x["tp_flagged"]:
        extra.append(f"标出未复核 {x['tp_flagged']}")
    if x["tp_lost_silently"]:
        extra.append(f"**静默漏报 {x['tp_lost_silently']}**")
    if x["tp_missing"]:
        extra.append(f"**没有产出 {x['tp_missing']}**")
    return tp + (f"（{'，'.join(extra)}）" if extra else "")


def pois(x):
    p = x["poisoned_cache"]
    if not x["bad_outputs_served"]:
        return "—"
    return f"空白/截断 {p['blank_trunc'][0]}/{p['blank_trunc'][1]}，非 JSON 文字 {p['prose'][0]}/{p['prose'][1]}"


def main(p):
    d = json.loads(Path(p).read_text(encoding="utf-8"))
    L = ["# 模型服务故障注入演练：结果", "",
         "方案见 [PROTOCOL.md](PROTOCOL.md)。确定性仿真：正常回复按请求内容回放真实缓存，故障在客户端这一层注入，时间是模拟时钟；"
         "不发真实请求。63 条标注候选（41 条真问题、22 条规则误报），便宜配置。", "",
         "| 场景 | 版本 | 整批中断 | 真问题报出 | 误报保留 | 与正式评测不同 | 降级为“未经复核” | 坏回复进缓存 | 模拟总耗时 | 单条最长 |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for s in d["pre"]:
        for tag, name in (("pre", "修复前"), ("post", "修复后")):
            x = d[tag][s]
            ab = f"第 {x['aborted']['at'] + 1} 条（{x['aborted']['error']}）" if x["aborted"] else "否"
            deg = x.get("degraded_before_replay", 0)
            deg_s = f"{deg}（故障后重放 {x['replayed']} 条，全部恢复）" if x.get("replayed") else str(deg)
            L.append(f"| {s} {x['title'] if tag == 'pre' else ''} | {name} | {ab} | {cell(x)} | {x['fp_kept']} | "
                     f"{x['diff_vs_formal']} | {deg_s} | {pois(x)} | "
                     f"{x['sim_seconds'] / 60:.1f} 分钟 | {x['per_cand_max']:.0f} 秒 |")
    L += ["", "- “与正式评测不同”只比较状态为 ok 的条目；正式评测（S0 无故障）是真问题 41/41、误报保留 2 条。",
          "- “坏回复进缓存”= 缓存里存下的是注入的坏回复本身（分母是注入数）。修复前这些会被之后的重跑原样复现。"
          "修复后空白和截断的回复不再进缓存；非 JSON 文字仍然缓存，这是有意保留的，见 PROTOCOL.md 事后补充。",
          "- S4 修复后的总耗时包含 30 分钟故障窗口本身：熔断打开后不再逐条等超时，故障期间的条目先标为“未经 Agent 复核”，故障结束后用 `--resume` 重放。"]
    text = "\n".join(L) + "\n"
    (HERE / "report.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main(sys.argv[1])
