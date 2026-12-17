"""反例引导的规则合成：Agent 的发现 + 正反例 → 一条可审查的 JSON 规则（方案见 PROTOCOL.md）。

用法：python -I synth.py --op O2_LOCK_NO_TTL [--fold A|B] --out rules/
每类只合成一次（temperature 0，带本地缓存），最多 5 轮：执行 → 把漏掉的正例、误命中的负例、解析错误反馈给模型 → 修改。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(HERE))
from dsl import SPEC, RepoFacts, RuleError, load_rule, match_method, validate  # noqa: E402
from judge import Chat  # noqa: E402

PRICE = {"hit": 0.02, "miss": 1.0, "out": 4.0}   # DeepSeek 闲时价，元 / 百万 token
CATS = {"M5b_TX_DROP_MULTI_WRITE": {"transaction"}, "O1_UNLOCK_NO_OWNER_CHECK": {"lock"},
        "O2_LOCK_NO_TTL": {"lock"}, "O3_CACHE_DELETE_FIRST": {"cache"}}
MAX_ROUNDS, SHOW_PAIRS, SHOW_LINES = 5, 6, 45

SYSTEM = ("你是静态分析规则工程师。代码审查 Agent 在几个方法里发现了同一类问题；你要把它沉淀成一条确定性规则，"
          "之后用它零成本扫描全部仓库。规则要命中“有问题的写法”，不能命中“正确的写法”，也不要宽到命中无关代码。\n"
          "规则用下面的 JSON 格式描述，由解释器执行：\n" + SPEC + "\n只输出一个 JSON 对象，不要解释。")

_facts_cache: dict[str, RepoFacts] = {}


def facts_of(path: Path) -> RepoFacts:
    k = str(path)
    if k not in _facts_cache:
        _facts_cache[k] = RepoFacts(path)
    return _facts_cache[k]


def find_method(facts: RepoFacts, t: dict):
    for m in facts.methods:
        if m.cls.file.rel == t["path"] and m.cls.name == t["class"] and m.name == t["method"]:
            return m
    return None


def code_of(m) -> str:
    return m.cls.file.lines(m.line, min(m.end_line, m.line + SHOW_LINES))


def load_examples(mutants_jsonl: Path, mutant_repos: Path, orig_repos: Path, op: str) -> list[dict]:
    """每个样本：目标方法（O1 取 unlock，即 targets[0]）在变异体（正例）和原仓库（负例）里的位置。"""
    out = []
    for line in open(mutants_jsonl, encoding="utf-8"):
        r = json.loads(line)
        if r["op"] != op:
            continue
        t = r["targets"][0]
        out.append({"id": r["id"], "target": t, "mutant": mutant_repos / r["id"], "orig": orig_repos / r["repo"]})
    return sorted(out, key=lambda x: x["id"])


def agent_findings(freescan_results: Path, ids: set, cats: set, limit: int = 4) -> list[str]:
    """自由扫描（最好配置）在这些变异体上报出的同类发现：标题 + 解释（截断）。"""
    out = []
    for line in open(freescan_results, encoding="utf-8"):
        r = json.loads(line)
        if r.get("cfg") != "full" or r.get("kind") != "mutant" or r.get("mid") not in ids:
            continue
        for f in r["findings"]:
            if f.get("reported") and f.get("category") in cats:
                out.append(f"- {f.get('title', '')}：{(f.get('explanation') or '')[:300]}")
                break
    return out[:limit]


def evaluate(rule_c: dict, exs: list[dict]) -> dict:
    res = {"pos_hit": [], "pos_miss": [], "neg_hit": [], "neg_ok": []}
    for e in exs:
        for side, key_hit, key_ok in (("mutant", "pos_hit", "pos_miss"), ("orig", "neg_hit", "neg_ok")):
            if e.get(side) is None:
                continue
            f = facts_of(e[side])
            m = find_method(f, e["target"])
            if m is None:
                raise RuntimeError(f"找不到目标方法：{e['id']} {side} {e['target']}")
            hit = match_method(rule_c, m, f) is not None
            res[key_hit if hit else key_ok].append(e)
    n_pos = sum(e.get("mutant") is not None for e in exs)
    n_neg = sum(e.get("orig") is not None for e in exs)
    res["recall"] = len(res["pos_hit"]) / max(n_pos, 1)
    res["neg_rate"] = len(res["neg_hit"]) / max(n_neg, 1)
    res["score"] = res["recall"] - res["neg_rate"]
    return res


def render_pair(e: dict, which: str) -> str:
    side = "mutant" if which == "pos" else "orig"
    if e.get(side) is None:                      # 真实仓库的样本只有原仓库一侧
        side = "orig" if side == "mutant" else "mutant"
    f = facts_of(e[side])
    m = find_method(f, e["target"])
    return f"// {e['target']['path']}  {m.cls.name}.{m.name}\n{code_of(m)}"


def first_prompt(op_findings: list[str], exs: list[dict]) -> str:
    show = exs[:SHOW_PAIRS]
    parts = ["## Agent 报告的问题（来自不同仓库）", *op_findings, "",
             "## 有问题的写法（规则要命中这些方法）"]
    parts += [render_pair(e, "pos") for e in show]
    parts += ["", "## 正确的写法（同一个方法修复前的原样，规则不能命中）"]
    parts += [render_pair(e, "neg") for e in show]
    parts += ["", f"另有 {len(exs) - len(show)} 对样本不展示，只用来检查你的规则。请写规则。"]
    return "\n".join(parts)


def feedback(ev: dict | None, err: str | None, n: int) -> str:
    if err:
        return f"规则无法执行：{err}\n请修正后输出完整的 JSON。"
    n_pos = len(ev["pos_hit"]) + len(ev["pos_miss"])
    n_neg = len(ev["neg_hit"]) + len(ev["neg_ok"])
    parts = [f"执行结果：有问题的写法命中 {len(ev['pos_hit'])}/{n_pos}，不该报的写法误命中 {len(ev['neg_hit'])}/{n_neg}。"]
    if ev["pos_miss"]:
        parts.append("\n## 漏掉的有问题写法（应该命中）")
        parts += [render_pair(e, "pos") for e in ev["pos_miss"][:2]]
    if ev["neg_hit"]:
        parts.append("\n## 误命中的正确写法（不应命中）")
        parts += [render_pair(e, "neg") for e in ev["neg_hit"][:2]]
    parts.append("\n请修改规则，只输出完整的新 JSON。")
    return "\n".join(parts)


def real_examples(judged: Path, op: str, orig_repos: Path) -> list[dict]:
    """真实仓库上被 Agent 复核过的命中：确认的当正例（路径放在 mutant 位置），否决的当负例（放在 orig 位置）。"""
    out = []
    for line in open(judged, encoding="utf-8"):
        r = json.loads(line)
        if r["op"] != op:
            continue
        t = {"path": r["path"], "class": r["class"], "method": r["method"]}
        root = orig_repos / r["repo"]
        out.append({"id": f"real:{r['repo']}:{r['class']}.{r['method']}", "target": t, "real": True,
                    "mutant": root if r["confirmed"] else None, "orig": None if r["confirmed"] else root})
    return out


def flywheel_prompt(real: list[dict]) -> str:
    rej = [e for e in real if e["orig"] is not None]
    acc = [e for e in real if e["mutant"] is not None]
    parts = [f"这条规则上线后，在真实仓库里抽查了 {len(real)} 个命中，代码审查 Agent 只确认了 {len(acc)} 个是这类问题，"
             f"其余 {len(rej)} 个被否决（这些方法不是这类问题）。下面是被否决的命中（不应命中）：",
             *[render_pair(e, "neg") for e in rej[:6]],
             "", "被确认的命中（应该命中）：", *[render_pair(e, "pos") for e in acc[:3]],
             "", "请收紧规则：继续命中原来的有问题写法和被确认的命中，不再命中被否决的命中。只输出完整的新 JSON。"]
    return "\n".join(parts)


def synthesize(op: str, exs: list[dict], findings: list[str], chat: Chat, prev: dict | None = None,
               real: list[dict] | None = None) -> dict:
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": first_prompt(findings, exs)}]
    if prev is not None:                         # 误报回流：从上一版规则继续，把真实仓库的复核结果当反例
        msgs += [{"role": "assistant", "content": json.dumps(prev, ensure_ascii=False, indent=1)},
                 {"role": "user", "content": flywheel_prompt(real)}]
        exs = exs + real
    rounds = []
    for k in range(MAX_ROUNDS):
        r = chat.complete(msgs, max_tokens=1200)
        msgs.append({"role": "assistant", "content": r["content"]})
        rule, comp, ev, err = None, None, None, None
        try:
            rule = load_rule(r["content"])
            comp = validate(rule)
            ev = evaluate(comp, exs)
        except RuleError as e:
            err = str(e)
        rec = {"round": k + 1, "rule": rule, "error": err}
        if ev:
            rec.update({"recall": ev["recall"], "neg_rate": ev["neg_rate"], "score": ev["score"],
                        "pos_miss": [e["id"] for e in ev["pos_miss"]], "neg_hit": [e["id"] for e in ev["neg_hit"]]})
        rounds.append(rec)
        print(f"  第 {k + 1} 轮：" + (f"错误 {err}" if err else f"召回 {ev['recall']:.2f}，负例命中 {ev['neg_rate']:.2f}"),
              flush=True)
        if ev and ev["recall"] == 1.0 and ev["neg_rate"] == 0.0:
            break
        msgs.append({"role": "user", "content": feedback(ev, err, len(exs))})
    ok = [x for x in rounds if x.get("score") is not None]
    best = max(ok, key=lambda x: (x["score"], -x["round"])) if ok else None
    return {"op": op, "rounds": rounds, "best_round": best["round"] if best else None,
            "rule": best["rule"] if best else None, "train_ids": [e["id"] for e in exs]}


def cost(u):
    miss = u["prompt"] - u["cache_hit"]
    return (u["cache_hit"] * PRICE["hit"] + miss * PRICE["miss"] + u["completion"] * PRICE["out"]) / 1e6


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--op", required=True)
    ap.add_argument("--fold", default="", help="O1 两折：A = 排序后前 6 个做训练，B = 后 5 个做训练")
    ap.add_argument("--mutants", default=str(ROOT / "eval/mutation/mutants.jsonl"))
    ap.add_argument("--mutant-repos", default=str(ROOT / "eval/mutation/repos"))
    ap.add_argument("--orig-repos", default=str(ROOT / "data/repos"))
    ap.add_argument("--freescan", default=str(ROOT / "eval/freescan/results.jsonl"))
    ap.add_argument("--cache", default=str(Path(__file__).resolve().parents[2] / "eval" / "llm_cache"))
    ap.add_argument("--out", default=str(HERE / "rules"))
    ap.add_argument("--flywheel", default="", help="误报回流：Agent 复核过的真实仓库命中（judged_hits.jsonl）")
    ap.add_argument("--prev", default="", help="误报回流的起点规则（rules/<op>.json）")
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    exs = load_examples(Path(a.mutants), Path(a.mutant_repos), Path(a.orig_repos), a.op)
    if a.fold:
        exs = exs[:6] if a.fold == "A" else exs[6:]
    findings = agent_findings(Path(a.freescan), {e["id"] for e in exs}, CATS[a.op])
    print(f"{a.op}{a.fold}: 训练样本 {len(exs)} 对，Agent 发现 {len(findings)} 条", flush=True)
    chat = Chat(a.cache, thinking=False)
    prev = real = None
    if a.flywheel:
        prev = json.loads(Path(a.prev).read_text(encoding="utf-8"))["rule"]
        real = real_examples(Path(a.flywheel), a.op, Path(a.orig_repos))
        print(f"  误报回流：真实仓库复核过的命中 {len(real)} 个（确认 {sum(e['mutant'] is not None for e in real)}）", flush=True)
    res = synthesize(a.op, exs, findings, chat, prev, real)
    res["fold"] = a.fold
    res["findings_shown"] = findings
    res["usage"] = chat.usage
    res["cost_yuan"] = round(cost(chat.usage), 4)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{a.op}{a.fold}{a.tag}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  选第 {res['best_round']} 轮；费用 ¥{res['cost_yuan']}", flush=True)
    print(json.dumps(res["rule"], ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
