"""PR 模式：只重跑验证这一步，比较原来的二分类验证（v1）和三分类验证（v2，“加重已有问题”单列）。
方案运行前定稿：PROTOCOL_aggravated.md。检测 Agent 的输出沿用 out/results.jsonl（cfg=full），不重跑。

用法：python reverify.py <mutants.jsonl> <变异体目录> <原仓库目录> <out 目录> [--workers 4] [--budget 2.0] [--smoke N]
结果写到 <out>/aggravated.jsonl 和 <out>/report_aggravated.md；模型结果按内容缓存，重跑不重复计费。
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in ("scanner", "agent", "eval/mutation", "eval/freescan"):
    sys.path.insert(0, str(ROOT / p))
import prompts  # noqa: E402
from free_scan import unit_of  # noqa: E402
from javaindex import Repo  # noqa: E402
from judge import Chat  # noqa: E402
from posthoc import describes  # noqa: E402
from pr_review import MAX_DIFF_CHARS, changed_methods, parse_diff, reverse_diff, verify_pr  # noqa: E402
from run_freescan import norm_path  # noqa: E402
from run_mutation import cost, fmt  # noqa: E402


def units_for(mu, kind, mutant_repos, orig_repos):
    """和 run_prmode.build_jobs 相同的构造：返回 {(path, class, method): unit}。每次只建一个仓库的索引，用完即丢（省内存）。"""
    root, diff = ((Path(mutant_repos) / mu["id"], mu["diff"]) if kind == "intro"
                  else (Path(orig_repos) / mu["repo"], reverse_diff(mu["diff"])))
    out = {}
    for m, hs in changed_methods(Repo(root), parse_diff(diff)):
        u = unit_of(m)
        u["diff"] = "\n".join(l for h in hs for l in h.text)[:MAX_DIFF_CHARS]
        out[(u["path"], u["class"], u["method"])] = u
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mutants")
    ap.add_argument("mutant_repos")
    ap.add_argument("orig_repos")
    ap.add_argument("out")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--budget", type=float, default=2.0, help="本项花费上限（元，闲时价），超出就停")
    ap.add_argument("--smoke", type=int, default=0, help="只重判前 N 条，打印结果和单价")
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    a = ap.parse_args()
    out = Path(a.out)
    muts = {m["id"]: m for m in map(json.loads, open(a.mutants, encoding="utf-8")) if m}
    rows = [r for r in map(json.loads, open(out / "results.jsonl", encoding="utf-8")) if r["cfg"] == "full"]
    # 需要重判的：原来送进验证的结论（有 verifier 字段）
    todo = [(i, j) for i, r in enumerate(rows) for j, f in enumerate(r["findings"]) if "verifier" in f]
    if a.smoke:
        todo = todo[:a.smoke]
    print(f"最好配置的审查单元 {len(rows)} 个，需要重判的结论 {len(todo)} 条", flush=True)
    chat = Chat(a.cache, thinking=True)
    units = {}
    lock = threading.Lock()
    stop = threading.Event()

    def unit(i):
        r = rows[i]
        key = (r["mid"], r["kind"])
        with lock:
            if key not in units:
                units[key] = units_for(muts[r["mid"]], r["kind"], a.mutant_repos, a.orig_repos)
            return units[key].get((r["path"], r["class"], r["method"]))

    def one(ij):
        i, j = ij
        if stop.is_set():
            return ij, None
        u = unit(i)
        if u is None:
            return ij, {"error": "找不到审查单元"}
        v, _ = verify_pr(u, rows[i]["findings"][j], chat, scope3=True)
        if cost(chat.usage) > a.budget:
            stop.set()
        return ij, v

    with ThreadPoolExecutor(a.workers) as ex:
        res = dict(ex.map(one, todo))
    spent = cost(chat.usage)
    done = sum(1 for v in res.values() if v is not None)
    print(f"重判 {done}/{len(todo)} 条，花费 ¥{spent:.3f}（闲时价）" + ("；超过预算已停" if stop.is_set() else ""), flush=True)
    for (i, j), v in res.items():
        rows[i]["findings"][j]["verifier_v2"] = v
    with open(out / ("aggravated_smoke.jsonl" if a.smoke else "aggravated.jsonl"), "w", encoding="utf-8") as fo:
        for r in rows:
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    (out / ("aggravated_smoke_usage.json" if a.smoke else "aggravated_usage.json")).write_text(
        json.dumps(chat.usage), encoding="utf-8")
    if a.smoke:
        for (i, j), v in res.items():
            f = rows[i]["findings"][j]
            print(rows[i]["kind"], rows[i]["mid"][-24:], (f.get("title") or "")[:40], "| v1:", f["reported"],
                  "| v2:", v and {k: v.get(k) for k in ("keep", "fake", "scope")})
        print(f"单价 ¥{spent / max(done, 1):.4f}/条")
        return
    if not stop.is_set():
        report(out, rows, muts)


def v2_level(f):
    """v2 的报出和级别：None 表示不报。"""
    v = f.get("verifier_v2")
    if "verifier" not in f:
        return None                                        # 没进验证（verdict 不是 bug/risk 或证据没通过），两版都不报
    if not isinstance(v, dict) or not v.get("keep") or (v.get("fake") or 7) > 3:
        return None
    sc = v.get("scope") if v.get("scope") in prompts.SCOPES else "introduced"
    if sc == "preexisting":
        return None
    return "note" if sc == "aggravated" else "main"


def report(out, rows, muts):
    by = collections.defaultdict(list)
    for r in rows:
        by[(r["kind"], r["mid"])].append(r)

    def fs(kind, mid):
        return [f for r in by[(kind, mid)] for f in r["findings"]]

    ids = sorted(muts)
    n = len(ids)
    det = collections.Counter()
    cache_ops = [m for m in ids if muts[m]["op"] == "O3_CACHE_DELETE_FIRST"]   # 先删缓存再更新数据库
    det_cache = collections.Counter()
    for mid in ids:
        mu = muts[mid]
        paths = {norm_path(t["path"]) for t in mu["targets"]}
        F = fs("intro", mid)
        hit = {"v1": any(f["reported"] and describes(f, mu["op"], paths) for f in F),
               "v2_main": any(v2_level(f) == "main" and describes(f, mu["op"], paths) for f in F),
               "v2_all": any(v2_level(f) is not None and describes(f, mu["op"], paths) for f in F)}
        for k, h in hit.items():
            det[k] += h
            if mid in cache_ops:
                det_cache[k] += h
    noise = {}
    for name, pick in (("v1", lambda f: f["reported"]), ("v2 error/warning", lambda f: v2_level(f) == "main"),
                       ("v2 note（加重已有问题）", lambda f: v2_level(f) == "note"), ("v2 合计", lambda f: v2_level(f) is not None)):
        per = [sum(1 for f in fs("fix", mid) if pick(f)) for mid in ids]
        noise[name] = (sum(per) / n, sum(1 for x in per if x))
    scopes = collections.Counter((r["kind"], (f.get("verifier_v2") or {}).get("scope"), f["reported"])
                                 for r in rows for f in r["findings"] if "verifier" in f)
    usage = json.loads((out / "aggravated_usage.json").read_text(encoding="utf-8"))
    L = ["# PR 模式：“加重已有问题”单列为较低严重度（结果）", "", "方案见 [PROTOCOL_aggravated.md](../PROTOCOL_aggravated.md)。"
         "检测 Agent 的输出沿用原评测，只重跑验证这一步。", "",
         "## 引入 bug 的 PR：检出（细粒度匹配器）", "",
         "| 口径 | 全部 101 个 | 其中“先删缓存再更新”" + f" {len(cache_ops)} 个 |", "|---|---|---|",
         f"| v1（原二分类验证） | {fmt(det['v1'], n)} | {det_cache['v1']}/{len(cache_ops)} |",
         f"| v2 只算“这次引入” | {fmt(det['v2_main'], n)} | {det_cache['v2_main']}/{len(cache_ops)} |",
         f"| v2 “这次引入” + “加重已有问题” | {fmt(det['v2_all'], n)} | {det_cache['v2_all']}/{len(cache_ops)} |", "",
         "## 修复 bug 的 PR：噪声", "", "| 口径 | 平均报出条数/PR | 至少报出一条的 PR |", "|---|---|---|"]
    L += [f"| {k} | {a:.2f} | {fmt(b, n)} |" for k, (a, b) in noise.items()]
    L += ["", "## v2 的 scope 分布（送进验证的结论）", "", "| PR 类型 | v2 scope | v1 是否报出 | 条数 |", "|---|---|---|---|"]
    L += [f"| {k[0]} | {k[1]} | {k[2]} | {c} |" for k, c in sorted(scopes.items(), key=lambda x: (x[0][0], str(x[0][1]), x[0][2]))]
    d_main = noise["v2 error/warning"][0] - noise["v1"][0]
    adopt = det["v2_all"] > det["v1"] and d_main <= 0.1
    L += ["", "## 判定（按方案）", "",
          f"- 检出：v2（引入 + 加重）{det['v2_all']} vs v1 {det['v1']}；修复 PR 上 error/warning 级别平均条数变化 {d_main:+.2f}（上限 +0.10）。",
          f"- **{'采用 v2' if adopt else '不采用 v2'}**。", "",
          f"花费：重判 {sum(1 for r in rows for f in r['findings'] if 'verifier_v2' in f)} 条，¥{cost(usage):.3f}（闲时价）。"]
    (out / "report_aggravated.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
