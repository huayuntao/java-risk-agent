"""分级路由（cascade）离线模拟：先跑便宜配置（带工具、不开思考），只把“不确定”的候选升级到思考模式。

用法：python cascade_sim.py <labels.jsonl> <便宜配置结果.jsonl> <思考配置结果.jsonl> <输出.md> [唱反调复核结果.jsonl]

两种配置在标注集上都已跑过并缓存，这里只是重放：升级的候选用思考配置的结论，其余用便宜配置的结论。
为了不对着 63 条标注调参，路由信号只用运行时拿得到的通用不确定性信号，不按规则类型路由；
4 种策略在看结果前定好，全部报告。
费用按各配置在标注集上的平均每条费用估算（结果文件里没有逐条 token），耗时用逐条实测值。
"""
import json
import sys
from pathlib import Path

PRICE = {"hit": 0.02, "miss": 1.0, "out": 4.0}  # DeepSeek 闲时价，元 / 百万 token


def load_jsonl(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]


def load(path):
    return {r["key"]: r for r in (json.loads(l) for l in open(path, encoding="utf-8") if l.strip())}


def avg_cost(path, n):
    u = json.loads(Path(path).with_suffix(".usage.json").read_text(encoding="utf-8"))
    miss = u["prompt"] - u["cache_hit"]
    return (u["cache_hit"] * PRICE["hit"] + miss * PRICE["miss"] + u["completion"] * PRICE["out"]) / 1e6 / n


def positive(r):
    return (r.get("finding") or {}).get("verdict") in ("bug", "risk")


def doubt(r):   # 验证 Agent 有疑虑
    v = r.get("verifier") or {}
    return positive(r) and (v.get("fake", 0) >= 2 or v.get("nitpick", 0) >= 3)


def forced(r):  # 工具轮数用完才被迫作答，或者最终输出需要修复
    return r.get("rounds", 0) >= 3 or bool(r.get("repaired"))


def weak_evidence(r):  # 有证据没通过行号校验
    return positive(r) and r.get("evidence_valid", 0) < r.get("evidence_total", 0)


POLICIES = {
    "A 便宜配置判为问题的全部升级": lambda r: positive(r),
    "B 验证有疑虑或被迫作答": lambda r: doubt(r) or forced(r),
    "C B + 证据校验不全": lambda r: doubt(r) or forced(r) or weak_evidence(r),
    "D 只升级判为 risk 的": lambda r: (r.get("finding") or {}).get("verdict") == "risk",
}


def main(labels_path, cheap_path, think_path, out, adv_path=None):
    labels = {x["key"]: x for x in (json.loads(l) for l in open(labels_path, encoding="utf-8") if l.strip())}
    gold = {k: v["label"] in ("bug", "risk") for k, v in labels.items()}
    cheap, think = load(cheap_path), load(think_path)
    keys = list(gold)
    n = len(keys)
    c_cheap, c_think = avg_cost(cheap_path, n), avg_cost(think_path, n)

    def score(final, cost, secs, esc):
        tp = sum(1 for k in keys if final[k] and gold[k])
        fp = sum(1 for k in keys if final[k] and not gold[k])
        fn = sum(1 for k in keys if not final[k] and gold[k])
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        return f"| {{name}} | {esc} | {p:.3f} | {r:.3f} | {fp} | {fn} | {cost * n:.2f} 元 | {secs / n:.1f} s |"

    rows = []
    rows.append(score({k: cheap[k]["kept"] for k in keys}, c_cheap, sum(cheap[k]["seconds"] for k in keys), "0/63").format(name="全部用便宜配置"))
    rows.append(score({k: think[k]["kept"] for k in keys}, c_think, sum(think[k]["seconds"] for k in keys), f"{n}/{n}（直接跑思考）").format(name="全部用思考配置"))
    detail = []
    policies = {name: (rule, 0.0) for name, rule in POLICIES.items()}
    if adv_path:  # 事后补充的信号：同模型“唱反调”复核给出的误报概率，费用按实测计入
        adv = {r["key"]: (r["result"] or {}).get("p_false_positive", 1.0) for r in load_jsonl(adv_path)}
        c_adv = avg_cost(adv_path, n)
        for t in (0.3, 0.5):
            policies[f"E（事后补充）唱反调复核误报概率 ≥ {t}"] = ((lambda r, t=t: positive(r) and adv.get(r["key"], 0) >= t), c_adv)
    for name, (rule, extra) in policies.items():
        esc = {k for k in keys if rule(cheap[k])}
        final = {k: (think[k]["kept"] if k in esc else cheap[k]["kept"]) for k in keys}
        cost = c_cheap + extra + c_think * len(esc) / n
        secs = sum(cheap[k]["seconds"] + (think[k]["seconds"] if k in esc else 0) for k in keys)
        rows.append(score(final, cost, secs, f"{len(esc)}/{n}").format(name=name))
        wrong_cheap = [labels[k]["idx"] for k in keys if cheap[k]["kept"] != gold[k]]
        caught = [i for i in wrong_cheap if any(labels[k]["idx"] == i and k in esc for k in keys)]
        detail.append(f"- {name}：便宜配置判错的 {wrong_cheap} 中，被升级的是 {caught}")
    lines = ["# 分级路由离线模拟（项目②标注集 63 条）", "",
             "- 便宜配置：带工具、不开思考（检测 + 证据校验 + 验证）；思考配置：带工具 + 思考模式（检测 + 证据校验 + 验证）",
             "- 升级的候选采用思考配置的结论；费用 = 全部候选跑便宜配置 + 升级部分跑思考配置。费用按两种配置的平均每条费用估算（闲时价），耗时为逐条实测之和的平均",
             "- 路由信号只用运行时可得的通用信号，不按规则类型路由，避免对着标注集调参；4 种策略事先定好，全部列出", "",
             "| 策略 | 升级条数 | 精确率 | 召回率 | FP | FN | 63 条总费用 | 平均耗时/条 |", "|---|---|---|---|---|---|---|---|"]
    lines += rows + ["", "便宜配置判错的条目是否被路由到了思考模式：", ""] + detail
    Path(out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main(*sys.argv[1:6])
