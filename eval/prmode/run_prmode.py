"""PR 模式评测：用 101 个变异体构造 202 个 PR（引入 bug / 修复 bug），方案见 PROTOCOL.md。

用法：
  python run_prmode.py <mutants.jsonl> <变异体目录> <原仓库目录> <输出目录> [--workers 4] [--cfg cheap,full]
  加 --smoke N：只跑前 N 个变异体（引入 + 修复两个 PR），打印结果和单价
  加 --report-only：只根据已有结果重新生成报告
模型结果按内容缓存，重跑不重复计费。
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in ("scanner", "agent", "eval/mutation", "eval/freescan"):
    sys.path.insert(0, str(ROOT / p))
from javaindex import Repo  # noqa: E402
from judge import Chat  # noqa: E402
from posthoc import describes  # noqa: E402
from pr_review import changed_methods, parse_diff, reverse_diff, review_method  # noqa: E402
from run_freescan import ACCEPT, OUT_OF_RULE, norm_path  # noqa: E402
from run_mutation import TITLES, cost, fmt  # noqa: E402

KINDS = {"intro": "引入 bug 的 PR", "fix": "修复 bug 的 PR"}


def build_jobs(muts, mutant_repos, orig_repos):
    repos, jobs, empty = {}, [], []
    for mu in muts:
        for kind, root, diff in (("intro", Path(mutant_repos) / mu["id"], mu["diff"]),
                                 ("fix", Path(orig_repos) / mu["repo"], reverse_diff(mu["diff"]))):
            if root not in repos:
                repos[root] = Repo(root)
            ms = changed_methods(repos[root], parse_diff(diff))
            if not ms:
                empty.append((mu["id"], kind))
            jobs += [(mu["id"], kind, root, m, hs) for m, hs in ms]
    return jobs, empty


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mutants")
    ap.add_argument("mutant_repos")
    ap.add_argument("orig_repos")
    ap.add_argument("out")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--cfg", default="cheap,full")
    ap.add_argument("--smoke", type=int, default=0)
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    muts = [json.loads(l) for l in open(a.mutants, encoding="utf-8") if l.strip()]
    if a.smoke:
        muts = muts[:a.smoke]
    cfgs = a.cfg.split(",")
    res_path = out / ("smoke.jsonl" if a.smoke else "results.jsonl")
    if not a.report_only:
        t0 = time.time()
        jobs, empty = build_jobs(muts, a.mutant_repos, a.orig_repos)
        print(f"PR {2 * len(muts)} 个，审查单元 {len(jobs)} 个，没有改动方法的 PR {len(empty)} 个；用时 {time.time() - t0:.0f}s", flush=True)
        chats = {c: Chat(a.cache, thinking=(c == "full")) for c in cfgs}

        def one(job):
            cfg, (mid, kind, root, m, hs) = job
            try:
                r = review_method(m, hs, root, chats[cfg], verify=(cfg == "full"))
            except Exception as e:  # noqa: BLE001  单个单元失败不影响整体，报告里单列
                r = {"path": m.cls.file.rel, "class": m.cls.name, "method": m.name, "findings": [],
                     "error": f"{type(e).__name__}: {str(e)[:200]}"}
            r.update({"cfg": cfg, "mid": mid, "kind": kind})
            return r

        with ThreadPoolExecutor(a.workers) as ex:
            results = list(ex.map(one, [(c, j) for c in cfgs for j in jobs]))
        with open(res_path, "w", encoding="utf-8") as f:
            for r in results:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        usage = {c: chats[c].usage for c in cfgs}
        (out / ("smoke_usage.json" if a.smoke else "usage.json")).write_text(json.dumps(usage), encoding="utf-8")
        if a.smoke:
            for r in results:
                print(r["cfg"], r["kind"], r["mid"][-20:], r["method"], r.get("error", ""),
                      [(f["category"], f["verdict"], f["reported"], (f.get("title") or "")[:40]) for f in r["findings"]])
            for c in cfgs:
                n = sum(1 for r in results if r["cfg"] == c)
                print(f"{c}: {n} 个单元 ¥{cost(usage[c]):.3f}，每单元 ¥{cost(usage[c]) / max(n, 1):.4f}")
            return
    write_report(out, muts, cfgs)


def write_report(out: Path, muts, cfgs):
    results = [json.loads(l) for l in open(out / "results.jsonl", encoding="utf-8")]
    usage = json.loads((out / "usage.json").read_text(encoding="utf-8"))
    by = collections.defaultdict(list)
    for r in results:
        by[(r["cfg"], r["kind"], r["mid"])].append(r)
    rule = {}
    rp = ROOT / "eval" / "mutation" / "results.jsonl"
    if rp.exists():
        rule = {x["id"]: x.get("found_full", False) for x in map(json.loads, open(rp, encoding="utf-8"))}

    def shown(cfg, kind, mid):
        return [f for r in by[(cfg, kind, mid)] for f in r["findings"] if f["reported"]]

    L = ["# PR 模式评测：结果", "", "方案见 [PROTOCOL.md](PROTOCOL.md)。每格是“数量/总数（比例，Wilson 95% 区间）”。", ""]
    errs = {c: sum(1 for r in results if r["cfg"] == c and "error" in r) for c in cfgs}
    if any(errs.values()):
        L += [f"**有单元出错**：{errs}。出错的单元没有写进缓存，重跑会重试。", ""]

    # 1. 检出
    L += ["## 引入 bug 的 PR：检出", "",
          "| 算子 | 注入的 bug | PR | " + " | ".join(f"{c} 检出（细粒度）| {c} 检出（类别）" for c in cfgs) + " | 规则流水线 | 规则 ∪ PR 模式（最好配置） |",
          "|---|---|---|" + "---|---|" * len(cfgs) + "---|---|"]
    stat = collections.defaultdict(lambda: collections.defaultdict(int))
    for mu in muts:
        paths = {norm_path(t["path"]) for t in mu["targets"]}
        s = stat[mu["op"]]
        s["n"] += 1
        s["rule"] += bool(rule.get(mu["id"]))
        for c in cfgs:
            fs = shown(c, "intro", mu["id"])
            fine = any(describes(f, mu["op"], paths) for f in fs)
            s[f"{c}_fine"] += fine
            s[f"{c}_cat"] += any(f.get("category") in ACCEPT[mu["op"]] and any(norm_path(e.get("path")) in paths
                                 for e in f["evidence_valid"]) for f in fs)
            if c == cfgs[-1]:
                s["union"] += fine or bool(rule.get(mu["id"]))

    def agg(ops):
        t = collections.defaultdict(int)
        for op in ops:
            for k, v in stat[op].items():
                t[k] += v
        return t

    def row(name, title, s):
        return (f"| {name} | {title} | {s['n']} | " + " | ".join(f"{fmt(s[f'{c}_fine'], s['n'])} | {fmt(s[f'{c}_cat'], s['n'])}" for c in cfgs)
                + f" | {fmt(s['rule'], s['n'])} | {fmt(s['union'], s['n'])} |")

    ops = [op for op in ACCEPT if stat[op]["n"]]
    L += [row(op, TITLES[op], stat[op]) for op in ops]
    L.append(row("**规则外（M5b、O1–O3）**", "", agg([o for o in ops if o in OUT_OF_RULE])))
    L.append(row("**规则内（M1–M5a）**", "", agg([o for o in ops if o not in OUT_OF_RULE])))
    L.append(row("**全部**", "", agg(ops)))

    # 2. 噪声和误报
    n = len(muts)
    L += ["", "## 噪声和误报", "",
          "| 配置 | PR 类型 | PR 数 | 审查的方法 | 平均报出条数/PR | 至少报出一条的 PR | 说“修复引入了注入缺陷”的 PR |",
          "|---|---|---|---|---|---|---|"]
    for c in cfgs:
        for kind in KINDS:
            per = [shown(c, kind, mu["id"]) for mu in muts]
            units = sum(len(by[(c, kind, mu["id"])]) for mu in muts)
            wrong = sum(any(describes(f, mu["op"], {norm_path(t["path"]) for t in mu["targets"]}) for f in fs)
                        for mu, fs in zip(muts, per)) if kind == "fix" else None
            L.append(f"| {c} | {KINDS[kind]} | {n} | {units} | {sum(map(len, per)) / n:.2f} | {fmt(sum(bool(x) for x in per), n)} | "
                     f"{'—' if wrong is None else fmt(wrong, n)} |")

    # 3. 对照：整方法扫描 + 基线去重（离线重放自由扫描结果）
    fp = ROOT / "eval" / "freescan" / "results.jsonl"
    if fp.exists():
        fr = collections.defaultdict(list)
        for x in map(json.loads, open(fp, encoding="utf-8")):
            if x["kind"] in ("mutant", "original"):
                fr[(x["cfg"], x["kind"], x["mid"])].append(x)
        L += ["", "## 对照：整方法扫描 + 基线去重（离线重放自由扫描结果，只作参考）", "",
              "PR 上只显示改动后版本有、改动前版本同一方法上没有的类别。", "",
              "| 配置 | 引入 bug 的 PR：检出（细粒度） | 引入 bug 的 PR：平均显示条数 | 修复 bug 的 PR：至少显示一条 | 修复 bug 的 PR：平均显示条数 |",
              "|---|---|---|---|---|"]
        for c in cfgs:
            det = shown_i = alarm = shown_f = 0
            for mu in muts:
                paths = {norm_path(t["path"]) for t in mu["targets"]}
                mf = [f for r in fr[(c, "mutant", mu["id"])] for f in r["findings"] if f["reported"]]
                of = [f for r in fr[(c, "original", mu["id"])] for f in r["findings"] if f["reported"]]
                intro = [f for f in mf if f.get("category") not in {g.get("category") for g in of}]
                fix = [f for f in of if f.get("category") not in {g.get("category") for g in mf}]
                det += any(describes(f, mu["op"], paths) for f in intro)
                shown_i += len(intro)
                alarm += bool(fix)
                shown_f += len(fix)
            L.append(f"| {c} | {fmt(det, n)} | {shown_i / n:.2f} | {fmt(alarm, n)} | {shown_f / n:.2f} |")

    # 4. 成本和耗时
    L += ["", "## 成本和耗时", ""]
    for c in cfgs:
        secs = collections.defaultdict(float)
        for r in results:
            if r["cfg"] == c:
                secs[(r["kind"], r["mid"])] += r.get("seconds", 0.0)
        v = sorted(secs.values()) or [0.0]
        total = cost(usage[c])
        L.append(f"- {c}：202 个 PR 共 ¥{total:.2f}（空闲时段价），每个 PR ¥{total / (2 * n):.4f}；"
                 f"每个 PR 模型耗时中位数 {statistics.median(v):.1f} s、p95 {v[int(0.95 * (len(v) - 1))]:.1f} s（按方法串行累加）。")
    (out / "report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
