"""无规则自由扫描实验：在注入 bug 实验的 101 个变异体（和原仓库对照）以及 40 个抽样热点方法上跑自由扫描，输出逐条结果和报告。

用法：
  python run_freescan.py <mutants.jsonl> <变异体目录> <原仓库目录> <输出目录> [--workers 8]
  加 --dry：只做热点选择和抽样，打印数量，不调用模型
  加 --smoke：只扫 2 个冒烟单元（不在抽样集和变异体里），检查流程和 JSON 解析
  加 --review <复核.jsonl>：只根据已有结果和复核标签重新生成报告

方案（匹配规则、归因、抽样）见 PROTOCOL.md，运行前定稿。模型结果按内容缓存，重跑不重复计费。
"""
from __future__ import annotations

import argparse
import collections
import json
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scanner"))
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "eval" / "mutation"))
from free_scan import scan_unit, unit_of  # noqa: E402
from hotspots import hotspots, reasons  # noqa: E402
from javaindex import Repo  # noqa: E402
from judge import Chat  # noqa: E402
from run_mutation import TITLES, cost, fmt  # noqa: E402

SEED = 20261211
N_SAMPLE = 40
ACCEPT = {  # 算子 → 算检出的发现类别（PROTOCOL.md）
    "M1_TL_DROP_REMOVE": {"threadlocal"}, "M2_TX_PROXY_BYPASS": {"transaction"},
    "M3_TX_ON_LOCK_HOLDER": {"transaction", "lock"}, "M4_ACK_WRONG_KEY": {"mq"},
    "M5a_TX_DROP_STOCK": {"transaction"}, "M5b_TX_DROP_MULTI_WRITE": {"transaction"},
    "O1_UNLOCK_NO_OWNER_CHECK": {"lock"}, "O2_LOCK_NO_TTL": {"lock"}, "O3_CACHE_DELETE_FIRST": {"cache"},
}
OUT_OF_RULE = {"M5b_TX_DROP_MULTI_WRITE", "O1_UNLOCK_NO_OWNER_CHECK", "O2_LOCK_NO_TTL", "O3_CACHE_DELETE_FIRST"}


def norm_path(p) -> str:
    return str(p or "").replace("\\", "/").lstrip("./")


def method_text(m) -> str:
    s = m.cls.file.src[m.node.start_byte:m.node.end_byte].decode("utf-8", "replace")
    return re.sub(r"\s+", "", re.sub(r"//[^\n]*|/\*.*?\*/", "", s, flags=re.S))


def find_method(repo: Repo, t: dict):
    for m in repo.methods():
        if m.cls.file.rel == t["path"] and m.cls.name == t["class"] and m.name == t["method"]:
            return m
    return None


def matches(scan: dict | None, op: str, paths: set[str]) -> list[dict]:
    if not scan:
        return []
    return [f for f in scan["findings"] if f["reported"] and f.get("category") in ACCEPT[op]
            and any(norm_path(e.get("path")) in paths for e in f["evidence_valid"])]


def build_units(a, muts):
    """变异体单元、原仓库对照单元、抽样单元、冒烟单元，以及热点统计。"""
    repos = {}

    def repo(root: Path) -> Repo:
        if root not in repos:
            repos[root] = Repo(root)
        return repos[root]

    units = []  # (kind, mid, repo_id, root, unit)
    target_keys, target_texts = set(), set()
    for mu in muts:
        mu["covered"], mu["units"] = False, []
        for t in mu["targets"]:
            for kind, root, rid in (("mutant", Path(a.mutant_repos) / mu["id"], mu["id"]),
                                    ("original", Path(a.orig_repos) / mu["repo"], mu["repo"])):
                m = find_method(repo(root), t)
                if m is None:
                    continue
                if kind == "mutant" and reasons(m):
                    mu["covered"] = True
                if kind == "original":
                    target_keys.add((mu["repo"], t["path"], t["class"], t["method"]))
                    target_texts.add(method_text(m))
                units.append((kind, mu["id"], rid, root, unit_of(m)))
    # 原仓库的全部热点：抽样用，也用来估算整库扫描的成本
    per_repo, pool, seen = {}, [], set()
    for d in sorted(p for p in Path(a.orig_repos).iterdir() if p.is_dir()):
        hs = hotspots(repo(d))
        per_repo[d.name] = len(hs)
        for m, _ in hs:
            k = (d.name, m.cls.file.rel, m.cls.name, m.name)
            tx = method_text(m)
            if k in target_keys or tx in target_texts or tx in seen:
                continue
            seen.add(tx)
            pool.append((d.name, d, m))
    random.Random(SEED).shuffle(pool)
    sample = [("sample", None, rid, root, unit_of(m)) for rid, root, m in pool[:N_SAMPLE]]
    smoke = [("smoke", None, rid, root, unit_of(m)) for rid, root, m in pool[N_SAMPLE:N_SAMPLE + 2]]
    return units, sample, smoke, per_repo, len(pool)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mutants")
    ap.add_argument("mutant_repos")
    ap.add_argument("orig_repos")
    ap.add_argument("out")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--review", default="")
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    muts = [json.loads(l) for l in open(a.mutants, encoding="utf-8") if l.strip()]
    t0 = time.time()
    units, sample, smoke, per_repo, pool_n = build_units(a, muts)
    hs = sorted(per_repo.values())
    print(f"变异体单元 {sum(u[0] == 'mutant' for u in units)}，原仓库对照单元 {sum(u[0] == 'original' for u in units)}，"
          f"抽样 {len(sample)}；热点覆盖 {sum(m['covered'] for m in muts)}/{len(muts)}；"
          f"98 个仓库热点方法 共 {sum(hs)}、每库中位数 {hs[len(hs) // 2]}，去重后 {pool_n}；用时 {time.time() - t0:.0f}s", flush=True)
    if a.dry:
        for m in muts:
            if not m["covered"]:
                print("未覆盖：", m["id"], m["targets"])
        return

    chats = {"cheap": Chat(a.cache, thinking=False), "full": Chat(a.cache, thinking=True)}

    def one(job):
        cfg, (kind, mid, rid, root, unit) = job
        try:
            r = scan_unit(unit, root, chats[cfg], verify=(cfg == "full"))
        except Exception as e:  # noqa: BLE001  单个单元失败不影响整体，报告里单列
            r = {"path": unit["path"], "class": unit["class"], "method": unit["method"], "findings": [],
                 "error": f"{type(e).__name__}: {str(e)[:200]}"}
        r.update({"cfg": cfg, "kind": kind, "mid": mid, "repo": rid})
        return r

    if a.smoke:
        for cfg in chats:
            for u in smoke:
                r = one((cfg, u))
                print(cfg, r["repo"], r["class"], r["method"], "parse_failed", r.get("parse_failed"), "rounds", r.get("rounds"),
                      [(f["category"], f["verdict"], f["reported"], f["title"]) for f in r["findings"]], r.get("error", ""))
        return

    res_path = out / "results.jsonl"
    if not a.review:
        jobs = [(cfg, u) for cfg in chats for u in units + sample]
        with ThreadPoolExecutor(a.workers) as ex:
            results = list(ex.map(one, jobs))
        with open(res_path, "w", encoding="utf-8") as f:
            for r in results:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        usage = {cfg: chats[cfg].usage for cfg in chats}
        (out / "usage.json").write_text(json.dumps(usage, ensure_ascii=False), encoding="utf-8")
    results = [json.loads(l) for l in open(res_path, encoding="utf-8")]
    usage = json.loads((out / "usage.json").read_text(encoding="utf-8"))
    review = {}
    if a.review:
        for l in open(a.review, encoding="utf-8"):
            if l.strip():
                x = json.loads(l)
                review[(x["cfg"], x["key"])] = x
    write_report(out, muts, results, usage, per_repo, review)


def finding_key(r, i):
    return f"{r['repo']}|{r['path']}|{r['class']}.{r['method']}|{i}"


def write_report(out, muts, results, usage, per_repo, review):
    by = collections.defaultdict(list)
    for r in results:
        if r["kind"] in ("mutant", "original"):
            by[(r["cfg"], r["kind"], r["mid"])].append(r)
    rule = {}
    rp = HERE.parent / "mutation" / "results.jsonl"
    if rp.exists():
        rule = {x["id"]: x.get("found_full", False) for x in map(json.loads, open(rp, encoding="utf-8"))}

    stat = collections.defaultdict(lambda: collections.defaultdict(int))
    detail = []
    for m in muts:
        paths = {norm_path(t["path"]) for t in m["targets"]}
        row = stat[m["op"]]
        row["n"] += 1
        row["covered"] += m["covered"]
        row["rule"] += bool(rule.get(m["id"]))
        for cfg in ("cheap", "full"):
            mh = [f for r in by[(cfg, "mutant", m["id"])] for f in matches(r, m["op"], paths)]
            oh = [f for r in by[(cfg, "original", m["id"])] for f in matches(r, m["op"], paths)]
            det = bool(mh) and not oh
            row[f"{cfg}_det"] += det
            row[f"{cfg}_e2e"] += det and m["covered"]
            row[f"{cfg}_amb"] += bool(mh) and bool(oh)
            row[f"{cfg}_ctrl"] += bool(oh)
            if cfg == "full":
                row["union"] += det or bool(rule.get(m["id"]))
                detail.append((m, det, bool(oh), mh[0]["title"] if mh else ""))

    def agg(ops):
        s = collections.defaultdict(int)
        for op in ops:
            for k, v in stat[op].items():
                s[k] += v
        return s

    cols = ["算子", "注入的 bug", "变异体", "热点覆盖", "自由扫描（便宜配置）", "自由扫描（最好配置）",
            "无法归因（便宜 / 最好）", "规则流水线（最好配置）", "规则 ∪ 自由扫描（最好配置）"]
    L = ["# 无规则自由扫描：结果", "",
         "方案见 [PROTOCOL.md](PROTOCOL.md)。每格是“检出数/变异体数（比例，Wilson 95% 区间）”。",
         "检出 = 变异体上有类别对得上、证据通过校验且落在目标文件的发现，并且原仓库同一方法上没有这样的发现；原仓库也有时记为无法归因，不算检出。",
         "规则流水线一列取自注入 bug 实验（eval/mutation/report.md）的最好配置。", "",
         "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]

    errs = {cfg: sum(1 for r in results if r["cfg"] == cfg and "error" in r) for cfg in ("cheap", "full")}
    bad = {cfg: f"未完成（{n} 个单元出错）" for cfg, n in errs.items() if n}

    def line(name, title, s):
        return (f"| {name} | {title} | {s['n']} | {s['covered']}/{s['n']} | {bad.get('cheap') or fmt(s['cheap_det'], s['n'])} | "
                f"{bad.get('full') or fmt(s['full_det'], s['n'])} | {s['cheap_amb']} / {s['full_amb']} | {fmt(s['rule'], s['n'])} | "
                f"{'—' if 'full' in bad else fmt(s['union'], s['n'])} |")

    ops = [op for op in ACCEPT if stat[op]["n"]]
    for op in ops:
        L.append(line(op, TITLES[op], stat[op]))
    L.append("|" + "  |" * len(cols))
    L.append(line("**规则外（M5b、O1–O3）**", "", agg([o for o in ops if o in OUT_OF_RULE])))
    L.append(line("**规则内（M1–M5a）**", "", agg([o for o in ops if o not in OUT_OF_RULE])))
    L.append(line("**全部**", "", agg(ops)))

    if bad:
        L += ["", "**有单元出错的配置不计结果**：" + "；".join(f"{c} {v}" for c, v in bad.items()) + "。出错的单元没有写进缓存，补跑时会重试。"]
    # 误报和数量
    L += ["", "## 误报和数量", ""]
    for cfg in ("cheap", "full"):
        if cfg in bad:
            continue
        s = agg(ops)
        L.append(f"- {'便宜' if cfg == 'cheap' else '最好'}配置的对照组报警：原仓库同一方法上出现同类发现的变异体 {fmt(s[f'{cfg}_ctrl'], s['n'])}。"
                 "这些位置在构造变异体时确认过是对的，所以这是该类 bug 的误报率（只覆盖这一类）。")
    L += ["", "| 配置 | 单元类型 | 单元数 | 平均报出发现/单元 | 至少报出一条的单元 | JSON 解析失败 | 出错 |", "|---|---|---|---|---|---|---|"]
    for cfg in ("cheap", "full"):
        for kind in ("mutant", "original", "sample"):
            rs = [r for r in results if r["cfg"] == cfg and r["kind"] == kind]
            if not rs:
                continue
            nrep = [sum(f["reported"] for f in r["findings"]) for r in rs]
            L.append(f"| {cfg} | {kind} | {len(rs)} | {sum(nrep) / len(rs):.2f} | {sum(x > 0 for x in nrep)} | "
                     f"{sum(bool(r.get('parse_failed')) for r in rs)} | {sum('error' in r for r in rs)} |")
    for cfg in ("cheap", "full"):
        cats = collections.Counter(f.get("category") for r in results if r["cfg"] == cfg and r["kind"] == "sample"
                                   for f in r["findings"] if f["reported"])
        L.append(f"\n抽样单元上报出的发现按类别（{cfg}）：{dict(cats.most_common())}")

    # 抽样复核
    rows = []
    rng = random.Random(SEED)
    for cfg in ("cheap", "full"):
        fs = [(r, i, f) for r in results if r["cfg"] == cfg and r["kind"] == "sample" for i, f in enumerate(r["findings"]) if f["reported"]]
        if cfg == "cheap" and len(fs) > 40:
            fs = rng.sample(fs, 40)
        rows += [(cfg, r, i, f) for r, i, f in fs]
    with open(out / "sample_findings.md", "w", encoding="utf-8") as f:
        f.write("# 抽样单元上报出的发现（待复核；含学生代码，不公开）\n\n")
        for cfg, r, i, x in rows:
            f.write(f"## [{cfg}] {finding_key(r, i)}\n\n- 类别：{x.get('category')}，{x.get('verdict')}，{x.get('severity')}\n"
                    f"- 结论：{x.get('title')}\n- 解释：{x.get('explanation')}\n- 证据：{json.dumps(x['evidence_valid'], ensure_ascii=False)}\n\n")
    if review:
        L += ["", "## 抽样精确率（Claude 复核，用户独立复核前不当作人工标注）", "",
              "| 配置 | 复核条数 | 真问题 | 有争议 | 误报 | 精确率（真问题 / 全部） |", "|---|---|---|---|---|---|"]
        for cfg in ("cheap", "full"):
            labs = [review[(cfg, finding_key(r, i))]["label"] for c, r, i, _ in rows if c == cfg and (cfg, finding_key(r, i)) in review]
            c = collections.Counter(labs)
            n = len(labs)
            if n:
                L.append(f"| {cfg} | {n} | {c['true']} | {c['disputed']} | {c['false']} | {fmt(c['true'], n)} |")

    # 成本
    hs = sorted(per_repo.values())
    L += ["", "## 成本", ""]
    for cfg in ("cheap", "full"):
        n = sum(1 for r in results if r["cfg"] == cfg)
        c = cost(usage[cfg])
        secs = [r.get("seconds", 0) for r in results if r["cfg"] == cfg]
        L.append(f"- {'便宜' if cfg == 'cheap' else '最好'}配置：{n} 个单元共 ¥{c:.2f}（闲时价），每单元 ¥{c / n:.4f}、模型耗时平均 {sum(secs) / n:.1f} s；"
                 f"按每库热点方法中位数 {hs[len(hs) // 2]} 个估算，整库扫一遍约 ¥{c / n * hs[len(hs) // 2]:.2f}。")
    L.append(f"- 98 个仓库的热点方法共 {sum(hs)} 个（每库最少 {hs[0]}、最多 {hs[-1]}）。")

    # 规则外明细
    L += ["", "## 规则外变异体明细（最好配置）", ""]
    for m, det, ctrl, title in detail:
        if m["op"] in OUT_OF_RULE:
            st = "检出" if det else ("无法归因" if ctrl and title else "漏报")
            L.append(f"- `{m['id']}`：{st}{('：' + title) if title else ''}")
    (out / "report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L[:30]))


if __name__ == "__main__":
    main()
