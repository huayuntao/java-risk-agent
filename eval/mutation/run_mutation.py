"""注入 bug 实验：对每个变异体跑规则层，找出目标位置上的候选，再用两种配置判定，输出逐条结果和报告。

用法：python run_mutation.py <mutants.jsonl> <变异体目录> <原仓库目录> <输出目录> [--workers 8]

方案（指标、归因规则）见 PROTOCOL.md。判定流水线与正式评测完全相同（agent/judge.py 的 judge_candidate），
模型结果按内容缓存，重跑不重复计费。
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scanner"))
sys.path.insert(0, str(ROOT / "agent"))
from checks import scan  # noqa: E402
from judge import Chat, judge_candidate  # noqa: E402

PRICE = {"hit": 0.02, "miss": 1.0, "out": 4.0}  # DeepSeek 闲时价，元 / 百万 token
TITLES = {
    "M1_TL_DROP_REMOVE": "删掉 ThreadLocal 清理",
    "M2_TX_PROXY_BYPASS": "代理调用改成 this 调用",
    "M3_TX_ON_LOCK_HOLDER": "持锁方法加 @Transactional（锁先于提交释放）",
    "M4_ACK_WRONG_KEY": "XACK 用错 stream key",
    "M5a_TX_DROP_STOCK": "扣库存 + 写订单去掉事务",
    "M5b_TX_DROP_MULTI_WRITE": "其他多次写库去掉事务",
    "O1_UNLOCK_NO_OWNER_CHECK": "释放锁不校验持有者",
    "O2_LOCK_NO_TTL": "SETNX 锁不设过期时间",
    "O3_CACHE_DELETE_FIRST": "先删缓存再更新数据库",
}


def at_target(c, targets):
    return any(c["path"] == t["path"] and c["class"] == t["class"] and c["method"] == t["method"] for t in targets)


def detected(r):
    return (r["finding"] or {}).get("verdict") in ("bug", "risk") and r["evidence_valid"] > 0


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def fmt(k, n):
    if n == 0:
        return "—"
    lo, hi = wilson(k, n)
    return f"{k}/{n}（{k / n:.0%}，[{lo:.2f}, {hi:.2f}]）"


def cost(u):
    miss = u["prompt"] - u["cache_hit"]
    return (u["cache_hit"] * PRICE["hit"] + miss * PRICE["miss"] + u["completion"] * PRICE["out"]) / 1e6


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mutants")
    ap.add_argument("mutant_repos")
    ap.add_argument("orig_repos")
    ap.add_argument("out")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--rule-only", action="store_true", help="只跑规则层，看有多少条候选要判定，不调用模型")
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    a = ap.parse_args()
    out = Path(a.out)
    muts = [json.loads(l) for l in open(a.mutants, encoding="utf-8") if l.strip()]

    # 1. 规则层：变异体和原仓库都扫一遍，取目标位置上的候选
    t0 = time.time()
    orig_cache = {}
    tasks = []  # (变异体 id, 版本 mutant/original, 候选, 仓库根目录)
    for m in muts:
        _, cm = scan(Path(a.mutant_repos) / m["id"], m["id"])
        if m["repo"] not in orig_cache:
            orig_cache[m["repo"]] = scan(Path(a.orig_repos) / m["repo"], m["repo"])[1]
        co = orig_cache[m["repo"]]
        hit = [c for c in cm if at_target(c, m["targets"]) and (m["expect_rule"] is None or c["rule"] == m["expect_rule"])]
        m["rule_hits"] = [{"rule": c["rule"], "class": c["class"], "method": c["method"], "line": c["line"]} for c in hit]
        twins = [c for c in co if at_target(c, m["targets"]) and c["rule"] in {h["rule"] for h in hit}]
        m["pre_existing"] = [{"rule": c["rule"], "method": c["method"], "line": c["line"]} for c in twins]
        tasks += [(m["id"], "mutant", c, Path(a.mutant_repos) / m["id"]) for c in hit]
        tasks += [(m["id"], "original", c, Path(a.orig_repos) / m["repo"]) for c in twins]
    print(f"规则层：{len(muts)} 个变异体，{sum(bool(m['rule_hits']) for m in muts)} 个在目标位置有候选；"
          f"待判定 {len(tasks)} 条，用时 {time.time() - t0:.1f}s", flush=True)
    if a.rule_only:
        for m in muts:
            print(m["id"], "规则命中" if m["rule_hits"] else "规则未命中", m["rule_hits"][:2], "原仓库已有" if m["pre_existing"] else "")
        return

    # 2. 两种配置判定
    chats = {"cheap": Chat(a.cache, thinking=False), "full": Chat(a.cache, thinking=True)}
    jobs = [(cfg, t) for cfg in chats for t in tasks]

    def one(job):
        cfg, (mid, ver, c, root) = job
        r = judge_candidate(c, root, chats[cfg])
        return {"mutant": mid, "version": ver, "config": cfg, **r}

    judged = []
    with ThreadPoolExecutor(a.workers) as ex, open(out / "judged.jsonl", "w", encoding="utf-8") as fo:
        for r in ex.map(one, jobs):
            judged.append(r)
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")

    # 3. 归因：变异体里报出、原仓库同一条规则同一位置没报出，才算找回
    by = collections.defaultdict(list)
    for r in judged:
        by[(r["mutant"], r["config"], r["version"])].append(r)
    for m in muts:
        for cfg, pos in (("cheap", detected), ("full", lambda r: r["kept"])):
            mut_pos = {r["rule"] for r in by[(m["id"], cfg, "mutant")] if pos(r)}
            orig_pos = {r["rule"] for r in by[(m["id"], cfg, "original")] if pos(r)}
            m[f"found_{cfg}"] = bool(mut_pos - orig_pos)
            m[f"verdicts_{cfg}"] = [{"rule": r["rule"], "verdict": (r["finding"] or {}).get("verdict"),
                                     "kept": r["kept"], "conclusion": (r["finding"] or {}).get("conclusion", "")[:200]}
                                    for r in by[(m["id"], cfg, "mutant")]]
    with open(out / "results.jsonl", "w", encoding="utf-8") as fo:
        for m in muts:
            fo.write(json.dumps({k: v for k, v in m.items() if k != "diff"}, ensure_ascii=False) + "\n")

    # 4. 报告
    usage = {cfg: ch.usage for cfg, ch in chats.items()}
    write_report(muts, usage, out / "report.md")


def write_report(muts, usage, path):
    ops = collections.OrderedDict()
    for m in muts:
        ops.setdefault(m["op"], []).append(m)
    L = ["# 注入 bug 实验结果", "",
         "方案见 [PROTOCOL.md](PROTOCOL.md)。每格是“找回数/变异体数（比例，Wilson 95% 区间）”。",
         "规则层召回 = 目标位置上出现了对应规则的候选；便宜配置 = 带工具、不开思考，检测结论为 bug/risk 且证据校验通过；"
         "最好配置 = 带工具 + 思考 + 验证 Agent 最终保留。", "",
         "| 算子 | 注入的 bug | 对应规则 | 变异体 | 规则层召回 | 端到端召回（便宜配置） | 端到端召回（最好配置） |",
         "|---|---|---|---|---|---|---|"]
    groups = {"规则内（M1–M5a，规则声称覆盖的写法）": [], "M5b（规则只写了扣库存场景）": [], "规则外（O1–O3）": []}
    for op, ms in ops.items():
        n = len(ms)
        rh = sum(bool(m["rule_hits"]) for m in ms)
        fc = sum(m["found_cheap"] for m in ms)
        ff = sum(m["found_full"] for m in ms)
        L.append(f"| {op} | {TITLES.get(op, '')} | {ms[0]['expect_rule'] or '无'} | {n} | {fmt(rh, n)} | {fmt(fc, n)} | {fmt(ff, n)} |")
        g = "M5b（规则只写了扣库存场景）" if op.startswith("M5b") else ("规则外（O1–O3）" if op.startswith("O") else "规则内（M1–M5a，规则声称覆盖的写法）")
        groups[g] += ms
    L.append("|  |  |  |  |  |  |  |")
    for g, ms in groups.items():
        n = len(ms)
        L.append(f"| **{g}** |  |  | {n} | {fmt(sum(bool(m['rule_hits']) for m in ms), n)} | "
                 f"{fmt(sum(m['found_cheap'] for m in ms), n)} | {fmt(sum(m['found_full'] for m in ms), n)} |")
    pre = [m for m in muts if m["pre_existing"]]
    L += ["", f"归因检查：{len(pre)} 个变异体在原仓库的同一位置已经有同一条规则的候选，已经对原仓库也做了判定，"
          "只有“变异体报出、原仓库没报出”才算找回。"]
    L += ["", "## 漏报明细", "", "### 规则层没有产生候选（规则内算子）", ""]
    for m in muts:
        if m["family"] == "in_rule" and not m["rule_hits"]:
            L.append(f"- `{m['id']}`：{m['note']}")
    L += ["", "### 规则层有候选，但判定流水线没有保留（最好配置）", ""]
    for m in muts:
        if m["rule_hits"] and not m["found_full"]:
            vs = "；".join(f"{v['rule']} → {v['verdict']}（keep={v['kept']}）：{v['conclusion'][:120]}" for v in m["verdicts_full"])
            L.append(f"- `{m['id']}`：{vs}")
    tot = {k: sum(u[k] for u in usage.values()) for k in ("prompt", "cache_hit", "completion")}
    L += ["", "## 成本", "",
          f"- 便宜配置 ¥{cost(usage['cheap']):.2f}，最好配置 ¥{cost(usage['full']):.2f}（闲时价，按每一步的原始用量累计，包括原仓库对照）。",
          f"- 输入 token {tot['prompt']:,}（缓存命中 {tot['cache_hit']:,}），输出 token {tot['completion']:,}。"]
    Path(path).write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
