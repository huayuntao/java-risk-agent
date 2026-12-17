"""把判定结果整理成体检报告：每个仓库一份（给仓库作者看），外加一份匿名汇总（可以公开）。

用法：python make_report.py <判定结果.jsonl> <manifest.tsv> <输出目录>
正文只收录“检测 Agent 判为问题 + 证据通过校验 + 验证 Agent 保留”的条目。
模型服务异常导致没复核完的规则命中（status 不是 ok）不丢弃：放在报告末尾“未经 Agent 复核”一节，原样给出规则提示。
"""
import collections
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import prompts  # noqa: E402

SEV = {"high": "高", "medium": "中", "low": "低"}
VERDICT = {"bug": "缺陷", "risk": "隐患"}
ORDER = {"high": 0, "medium": 1, "low": 2}


def render_unreviewed(items: list[dict]) -> list[str]:
    if not items:
        return []
    lines = ["", "## 需要人工确认的规则命中", "",
             "下面这些位置被规则命中，但 Agent 的结论不可靠：要么当时模型服务异常、没有复核完（服务恢复后会重新复核），"
             "要么代码附近有疑似写给 AI 看的指令（提示词注入），Agent 又判为不报。可能是真问题，也可能是误报，请按规则说明自行确认。", "",
             "| 规则 | 问题 | 位置 | 原因 |", "|---|---|---|---|"]
    for r in sorted(items, key=lambda r: (r["rule"], r["path"], r["line"])):
        why = r.get("status") if r.get("status", "ok") != "ok" else "疑似提示词注入：" + "、".join(r.get("injection_flags") or [])
        lines.append(f"| `{r['rule']}` | {prompts.RULE_CARDS[r['rule']]['title']} | `{r['path']}:{r['line']}` | {why} |")
    return lines


def render_repo(repo: str, items: list[dict], unreviewed: list[dict] = ()) -> str:
    items = sorted(items, key=lambda r: (ORDER.get(r["finding"].get("severity"), 3), r["rule"], r["path"], r["line"]))
    lines = [f"# 后端风险体检报告：{repo}", "",
             "本报告由“规则扫描 + 检测 Agent（可读代码、搜代码、查表结构）+ 验证 Agent”自动生成，每条结论都附了可核对的代码证据。"
             "规则覆盖范围有限，没有出现在这里不代表没有问题。", "",
             "| # | 严重程度 | 类型 | 问题 | 位置 |", "|---|---|---|---|---|"]
    for i, r in enumerate(items, 1):
        f = r["finding"]
        lines.append(f"| {i} | {SEV.get(f.get('severity'), '?')} | {VERDICT.get(f.get('verdict'), '?')} | "
                     f"{prompts.RULE_CARDS[r['rule']]['title']} | `{r['path']}:{r['line']}` |")
    for i, r in enumerate(items, 1):
        f, card = r["finding"], prompts.RULE_CARDS[r["rule"]]
        lines += ["", f"## {i}. {card['title']}（{SEV.get(f.get('severity'), '?')} · {VERDICT.get(f.get('verdict'), '?')}）", "",
                  f"**结论**：{f.get('conclusion', '')}", "", "**证据**：", ""]
        for ev in f.get("evidence") or []:
            lines.append(f"- `{ev.get('path')}:{ev.get('line')}`　`{str(ev.get('quote', '')).strip()[:160]}`")
        lines += ["", f"**为什么是问题**：{f.get('explanation', '')}", "", f"**怎么改**：{f.get('fix', '')}", ""]
        if f.get("interview_followups"):
            lines += ["**面试官可能追问**：", ""] + [f"- {q}" for q in f["interview_followups"]] + [""]
        lines.append(f"参考：{card['handbook']}；规则 `{r['rule']}`")
    lines += render_unreviewed(list(unreviewed))
    return "\n".join(lines) + "\n"


def main(results, manifest, out_dir):
    out = Path(out_dir)
    (out / "repos").mkdir(parents=True, exist_ok=True)
    rs = [json.loads(l) for l in open(results, encoding="utf-8") if l.strip()]
    kept = [r for r in rs if r["kept"]]
    pending = [r for r in rs if r.get("needs_review")]
    by_repo, by_repo_pending = collections.defaultdict(list), collections.defaultdict(list)
    for r in kept:
        by_repo[r["repo"]].append(r)
    for r in pending:
        by_repo_pending[r["repo"]].append(r)
    for repo in set(by_repo) | set(by_repo_pending):
        (out / "repos" / f"{repo}.md").write_text(render_repo(repo, by_repo[repo], by_repo_pending[repo]), encoding="utf-8")

    scanned = [row for row in csv.DictReader(open(manifest, encoding="utf-8"), delimiter="\t")
               if row.get("status", "ok").startswith("ok")]
    proj_total = collections.Counter(row["local_dir"].split("__")[0] for row in scanned)
    proj_hit = collections.Counter(repo.split("__")[0] for repo in by_repo)
    cand = collections.Counter(r["rule"] for r in rs)
    keep = collections.Counter(r["rule"] for r in kept)
    bugs = collections.Counter(r["rule"] for r in kept if r["finding"].get("verdict") == "bug")
    repos_by_rule = collections.defaultdict(set)
    for r in kept:
        repos_by_rule[r["rule"]].add(r["repo"])
    lines = ["# 学生后端项目风险体检：匿名汇总", "",
             f"- 扫描仓库 {len(scanned)} 个：" + "，".join(f"{k} {v} 个" for k, v in sorted(proj_total.items())),
             f"- 规则层候选 {len(rs)} 条 → 流水线确认 {len(kept)} 条（缺陷 {sum(bugs.values())}，隐患 {len(kept) - sum(bugs.values())}），"
             f"涉及 {len(by_repo)} 个仓库（" + "，".join(f"{k} {proj_hit[k]}/{proj_total[k]}" for k in sorted(proj_total)) + "）",
             *([f"- 另有 {len(pending)} 条规则命中需要人工确认（模型服务异常未复核完，或代码附近有疑似提示词注入），已在对应仓库报告末尾单独列出"] if pending else []),
             "- 判定配置：deepseek-flash 思考模式，检测 Agent 带只读工具（最多 3 轮），证据行号校验，验证 Agent 复核",
             "- 准确性：63 条标注（按规范逐条看代码标注）上的精确率和召回率见 eval/judge_report.md；未标注部分抽查 4 条，3 条成立，1 条论证有夸大", "",
             "| 规则 | 问题 | 规则候选 | 确认 | 其中缺陷 | 涉及仓库 |", "|---|---|---|---|---|---|"]
    for rule in sorted(cand, key=lambda k: -keep[k]):
        lines.append(f"| `{rule}` | {prompts.RULE_CARDS[rule]['title']} | {cand[rule]} | {keep[rule]} | {bugs[rule]} | {len(repos_by_rule[rule])} |")
    (out / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"\n{len(by_repo)} repo reports -> {out / 'repos'}")


if __name__ == "__main__":
    main(*sys.argv[1:4])
