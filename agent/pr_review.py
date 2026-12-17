"""PR 模式：只审查一次改动（diff）涉及的方法，只报这次改动引入的问题。
输出 SARIF 2.1.0（可上传到 GitHub 代码扫描，在 PR 的改动行上显示）和 PR 评论用的 Markdown 摘要。

用法（在待审查仓库的工作区里，head 已检出）：
  python agent/pr_review.py <仓库目录> --base <基准提交> [--sarif out.sarif] [--md out.md] [--thinking]
  --thinking：开思考模式并加验证 Agent 复核，更准，耗时和费用约 3 倍。
  --scope3：验证 Agent 把结论分成“这次引入 / 加重已有问题 / 改动前就有”，加重的按较低级别（note）报出
            （方案和评测见 eval/prmode/PROTOCOL_aggravated.md）。

只读文件，不构建、不运行被审查仓库的任何代码；git 调用关闭外部 diff 和 textconv。方案和评测见 eval/prmode/。

模型服务不可用（重试用完或熔断，见 judge.Chat）时降级：没审查完的方法改为只跑规则层，摘要评论里写明“规则命中、未经模型复核”；
这时不写 SARIF。上传一份缺了模型结论的 SARIF 可能会让代码扫描把之前报过的告警当成“已修复”关掉（没有在真实仓库上验证过）。
在 GitHub Actions 里会把 degraded=true 写进步骤输出，工作流据此跳过上传（见 examples/pr-risk-scan.yml）。演练见 eval/faults/PROTOCOL.md 的 A4 补充。
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# 用 python -I 运行时脚本目录不在 sys.path 里（CI 里当前目录是被审查的仓库，-I 防止加载其中同名的 .py），所以显式加上
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scanner"))
import prompts  # noqa: E402
from checks import ALL_CHECKS  # noqa: E402
from free_scan import collect, raw_count, unit_of  # noqa: E402
from javaindex import Repo  # noqa: E402
from judge import Chat, LLMUnavailable, run_agent  # noqa: E402

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
MAX_METHODS = 20      # 一个 PR 最多审查的方法数，超出的在摘要里列出，防止大 PR 费用失控
MAX_DIFF_CHARS = 6000
MAX_ROWS = 5          # 摘要评论里最多列出的问题数，其余只给条数（完整列表在 SARIF 里）。见 eval/prnoise/
MAX_FILES = 40        # 提示词里最多列出的同一 PR 的改动文件数
SAME_TITLE = 0.3      # 两条发现共享证据行且标题相似度（字符二元组 Jaccard）不低于它，就算同一个问题
# 整次审查的时间预算（秒）。CI 作业超时 15 分钟，留出检出、装依赖、上传的时间。
# 超出预算后剩下的方法改为只跑规则层；单次请求的超时也不超过剩余时间。演练见 eval/faults/PROTOCOL.md 的 A4 补充。
RUN_BUDGET = 600.0
LEVEL = {"bug": "error", "risk": "warning"}


@dataclass
class Hunk:
    path: str
    new_start: int
    new_end: int
    text: list = field(default_factory=list)
    changed: list = field(default_factory=list)   # 改动后版本里受影响的行号（删除记在删除位置的下一行）


def parse_diff(diff: str) -> list[Hunk]:
    """统一 diff → hunk 列表，行号都是改动后的版本。只看 .java 文件，删除的文件跳过。
    按 hunk 头里的行数判断 hunk 在哪结束，这样下一个文件的 “--- a/...” 不会被当成删除行。"""
    hunks, path, cur, new_line, old_rem, new_rem = [], None, None, 0, 0, 0
    for line in diff.splitlines():
        if old_rem <= 0 and new_rem <= 0:
            cur = None
            if line.startswith("+++ "):
                p = line[4:].strip().split("\t")[0]
                path = None if p == "/dev/null" or not p.endswith(".java") else re.sub(r"^b/", "", p)
                continue
            m = HUNK.match(line)
            if m:
                new_line = int(m.group(3))
                old_rem = int(m.group(2)) if m.group(2) is not None else 1
                new_rem = int(m.group(4)) if m.group(4) is not None else 1
                if path:
                    cur = Hunk(path, new_line, new_line, [line])
                    hunks.append(cur)
            continue
        if line.startswith("\\"):
            continue
        tag = line[:1]
        if tag == "+":
            new_rem -= 1
        elif tag == "-":
            old_rem -= 1
        else:
            old_rem -= 1
            new_rem -= 1
        if cur is None:
            if tag != "-":
                new_line += 1
            continue
        cur.text.append(line)
        if tag == "+":
            cur.changed.append(new_line)
            new_line += 1
        elif tag == "-":
            cur.changed.append(new_line)
        else:
            new_line += 1
        cur.new_end = max(cur.new_start, new_line - 1)
    return [h for h in hunks if h.changed]


def reverse_diff(diff: str) -> str:
    """把 diff 反过来（新旧互换），用来构造“修复 bug 的 PR”。"""
    out = []
    for line in diff.splitlines():
        m = HUNK.match(line)
        if m:
            a, b, c, d = m.group(1), m.group(2), m.group(3), m.group(4)
            old = c + ("," + d if d is not None else "")
            new = a + ("," + b if b is not None else "")
            out.append(f"@@ -{old} +{new} @@" + line[m.end():])
        elif line.startswith("--- ") or line.startswith("+++ "):
            out.append(line)
        elif line.startswith("+"):
            out.append("-" + line[1:])
        elif line.startswith("-"):
            out.append("+" + line[1:])
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def changed_files(diff: str) -> list[tuple[str, str]]:
    """这个 PR 改动的 Java 文件：[(A/M/D, 路径)]。"""
    out, old = [], None
    for line in diff.splitlines():
        if line.startswith("--- "):
            old = line[4:].strip().split("\t")[0]
        elif line.startswith("+++ ") and old is not None:
            new = line[4:].strip().split("\t")[0]
            st, p = ("A", new) if old == "/dev/null" else ("D", old) if new == "/dev/null" else ("M", new)
            p = re.sub(r"^[ab]/", "", p)
            if p.endswith(".java"):
                out.append((st, p))
            old = None
    return out


def files_note(diff: str) -> str:
    """改了多个文件时，把文件清单附在提示词后面。单独看一个方法会把“挪到新增切面里的逻辑”当成“被删掉了”（A6 的 7 条误报）。"""
    fs = changed_files(diff)
    if len(fs) < 2:
        return ""
    lst = "\n".join(f"{st} {p}" for st, p in fs[:MAX_FILES]) + (f"\n…共 {len(fs)} 个" if len(fs) > MAX_FILES else "")
    return ("\n\n这个 PR 一共改了这些 Java 文件（A 新增，M 修改，D 删除）：\n<untrusted_repo_content>\n" + lst +
            "\n</untrusted_repo_content>\n如果你要报告“某个逻辑被删掉了”或“某个字段没有赋值”，先用工具看看它是不是被挪到了上面的其他文件里"
            "（例如新增的切面、拦截器、公共方法）。用到的类在仓库里找不到源码时，不要断言它的实现。")


COMMENT = ("//", "/*", "*")


def comment_only(m, hunks: list[Hunk]) -> bool:
    """这个方法范围内的改动是不是只有注释和空行：这种改动不可能引入行为问题，不用花钱审查。"""
    seen = False
    for h in hunks:
        n = h.new_start
        for line in h.text[1:]:
            tag, body = line[:1], line[1:].strip()
            if tag in "+-" and m.line <= n <= m.end_line:
                seen = True
                if body and not body.startswith(COMMENT):
                    return False
            if tag != "-":
                n += 1
    return seen


def changed_methods(repo: Repo, hunks: list[Hunk]) -> list[tuple[object, list[Hunk]]]:
    """改动行落在方法范围内的方法（有方法体的），以及和它相关的 hunk。"""
    by_path = {}
    for h in hunks:
        by_path.setdefault(h.path, []).append(h)
    out = []
    for m in repo.methods():
        hs = by_path.get(m.cls.file.rel.replace("\\", "/"))
        if not hs or m.body is None:
            continue
        rel = [h for h in hs if any(m.line <= x <= m.end_line for x in h.changed)]
        if rel:
            out.append((m, rel))
    return out


def review_method(m, hunks: list[Hunk], root: Path, chat: Chat, verify: bool, max_tool_rounds: int = 3,
                  scope3: bool = False, files: str = "") -> dict:
    unit = unit_of(m)
    unit["diff"] = "\n".join(l for h in hunks for l in h.text)[:MAX_DIFF_CHARS]
    msgs = [{"role": "system", "content": prompts.PR_SYSTEM},
            {"role": "user", "content": prompts.PR_USER.format(
                path=unit["path"], cls=unit["class"], method=unit["method"], start=unit["start"], end=unit["end"],
                diff=unit["diff"], code=unit["code"]) + files}]
    base = {"path": unit["path"], "class": unit["class"], "method": unit["method"], "start": m.line, "end": m.end_line}
    try:
        d = run_agent(msgs, root, chat, max_tool_rounds)
        out = d["finding"]
        findings, vsecs = collect(out, unit, root, chat, verify, functools.partial(verify_pr, scope3=scope3))
    except LLMUnavailable as e:   # 检测或验证中途不可用：这个方法整体算没审查，交给规则层兜底
        return {**base, "findings": [], "raw_count": 0, "parse_failed": False, "rounds": 0, "seconds": 0.0,
                "status": "llm_unavailable", "error": str(e)[:200]}
    if scope3:
        apply_scope(findings)
    return {**base, "findings": findings, "raw_count": raw_count(out), "parse_failed": out is None,
            "rounds": d["rounds"], "seconds": round(d.get("api_seconds", 0.0) + vsecs, 2), "status": "ok"}


def verify_pr(unit: dict, f: dict, chat: Chat, scope3: bool = False):
    from judge import parse_json
    slim = {k: f.get(k) for k in ("category", "verdict", "severity", "title", "explanation", "evidence")}
    tpl = prompts.PR_VERIFIER_USER_V2 if scope3 else prompts.PR_VERIFIER_USER
    msgs = [{"role": "system", "content": prompts.VERIFIER_SYSTEM},
            {"role": "user", "content": tpl.format(
                category=prompts.CATEGORIES.get(f.get("category"), "其他"),
                finding=json.dumps(slim, ensure_ascii=False, indent=1), diff=unit["diff"], code=unit["code"])}]
    r = chat.complete(msgs, json_mode=not chat.thinking, max_tokens=400)
    return parse_json(r["content"]), r.get("seconds", 0.0)


def apply_scope(findings: list[dict]) -> None:
    """三分类验证的报出规则：结论成立（collect 已按 keep 和 fake 判过）且 scope 是“这次引入”或“加重已有问题”。
    scope 缺失或不认识的按“这次引入”处理（宁可多报，级别照原样）。"""
    for f in findings:
        v = f.get("verifier")
        if not isinstance(v, dict):
            continue
        sc = v.get("scope") if v.get("scope") in prompts.SCOPES else "introduced"
        f["scope"] = sc
        f["reported"] = bool(f["reported"] and sc != "preexisting")


def level_of(f: dict) -> str:
    return "note" if f.get("scope") == "aggravated" else LEVEL.get(f.get("verdict"), "note")


def rule_hits(repo: Repo, methods: list) -> list[dict]:
    """规则层在这些方法里的命中（降级用）。规则只负责召回，没经过模型复核，可能误报；规则只有 6 条，没命中不代表没问题。"""
    spans = [(m.cls.file.rel.replace("\\", "/"), m.line, m.end_line) for m in methods]
    out = []
    for chk in ALL_CHECKS:
        for c in chk(repo, ""):
            p = c["path"].replace("\\", "/")
            if any(p == sp and a <= c["line"] <= b for sp, a, b in spans):
                out.append({k: c[k] for k in ("rule", "path", "line", "class", "method")})
    return sorted(out, key=lambda c: (c["path"], c["line"], c["rule"]))


def review_pr(root: Path, diff: str, chat: Chat, verify: bool, scope3: bool = False,
              budget: float | None = RUN_BUDGET) -> dict:
    if budget is not None and hasattr(chat, "deadline"):
        chat.deadline = chat.now() + budget
    hunks = parse_diff(diff)
    repo = Repo(root)
    targets = [(m, hs) for m, hs in changed_methods(repo, hunks) if not comment_only(m, hs)]
    files = files_note(diff)
    skipped = [f"{m.cls.file.rel}:{m.cls.name}.{m.name}" for m, _ in targets[MAX_METHODS:]]
    results = [review_method(m, hs, root, chat, verify, scope3=scope3, files=files) for m, hs in targets[:MAX_METHODS]]
    down = [m for (m, _), r in zip(targets, results) if r.get("status") == "llm_unavailable"]
    return {"methods": results, "skipped": skipped, "files": sorted({h.path for h in hunks}),
            "status": "degraded" if down else "ok", "rule_hits": rule_hits(repo, down) if down else []}


def reported(pr: dict) -> list[tuple[dict, dict]]:
    return [(r, f) for r in pr["methods"] for f in r["findings"] if f["reported"]]


def _bigrams(t) -> set:
    t = "".join(ch for ch in str(t or "") if ch.isalnum())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def same_issue(a: dict, b: dict) -> bool:
    ea, eb = ({(e["path"], int(e["line"])) for e in f["evidence_valid"]} for f in (a, b))
    ta, tb = _bigrams(a.get("title")), _bigrams(b.get("title"))
    return bool(ea & eb) and len(ta & tb) >= SAME_TITLE * max(1, len(ta | tb))


def merged(pr: dict) -> list[dict]:
    """逐个方法审查时，同一个问题会从每个相关方法各报一遍（A6 里一个 bug 最多被报了 6 遍）。把它们并成一条。
    代表条目优先取“证据就在自己方法里”的那条，这样告警指纹跨提交稳定；其次取结论重、严重度高的。按重要程度排序返回。"""
    rows = reported(pr)
    parent = list(range(len(rows)))

    def find(x):
        while parent[x] != x:
            x = parent[x]
        return x
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            if same_issue(rows[i][1], rows[j][1]):
                parent[find(j)] = find(i)
    groups = {}
    for i in range(len(rows)):
        groups.setdefault(find(i), []).append(i)
    sev = {"high": 0, "medium": 1, "low": 2}

    def weight(i):
        f = rows[i][1]
        return (f.get("scope") == "aggravated", f.get("verdict") != "bug", sev.get(f.get("severity"), 3))

    def outside(i):
        r, f = rows[i]
        e = f["evidence_valid"][0]
        return not (e["path"].replace("\\", "/") == r["path"].replace("\\", "/") and r.get("start", 0) <= int(e["line"]) <= r.get("end", 10**9))
    out = []
    for g in groups.values():
        best = min(g, key=lambda i: (outside(i), weight(i), i))
        out.append({"r": rows[best][0], "f": rows[best][1], "n": len({(rows[i][0]["path"], rows[i][0]["class"], rows[i][0]["method"]) for i in g}),
                    "w": min(weight(i) for i in g), "i": min(g)})
    return sorted(out, key=lambda x: (x["w"], x["i"]))


def fingerprint(r: dict, f: dict) -> str:
    """同一个方法上同一类问题算同一条告警：GitHub 代码扫描靠它跨提交跟踪告警，开发者标记“误报”后不再重复出现。
    不用标题和行号，因为模型每次措辞不同、改代码后行号会移动。"""
    return hashlib.sha256(f"{r['path']}|{r['class']}.{r['method']}|{f.get('category')}".encode("utf-8")).hexdigest()[:32]


def to_sarif(pr: dict, version: str = "0.1") -> dict:
    rules = {c: {"id": c, "name": c, "shortDescription": {"text": prompts.CATEGORIES[c]}} for c in prompts.CATEGORIES}
    results = []
    for x in merged(pr):
        r, f = x["r"], x["f"]
        ev = f["evidence_valid"][0]
        results.append({
            "ruleId": f.get("category") if f.get("category") in rules else "other",
            "level": level_of(f),
            "message": {"text": f"{f.get('title')}\n\n{f.get('explanation') or ''}\n\n修复建议：{f.get('fix') or '（无）'}"},
            "locations": [{"physicalLocation": {"artifactLocation": {"uri": ev["path"].replace("\\", "/")},
                                                "region": {"startLine": int(ev["line"])}}}],
            "partialFingerprints": {"javaRiskAgent/v1": fingerprint(r, f)},
            "properties": {"severity": f.get("severity"), "method": f"{r['class']}.{r['method']}",
                           "scope": f.get("scope", "introduced")},
        })
    return {"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0",
            "runs": [{"tool": {"driver": {"name": "java-risk-agent", "version": version, "rules": list(rules.values())}},
                      "results": results}]}


def to_markdown(pr: dict) -> str:
    rows = merged(pr)
    n = len(pr["methods"])
    down = sum(r.get("status") == "llm_unavailable" for r in pr["methods"])
    if down:
        why = ("模型服务响应太慢，超出了本次检查的时间预算" if any("deadline" in (r.get("error") or "") for r in pr["methods"])
               else "模型服务暂时不可用")
        head = (f"### 后端风险检查：{why}，{n} 个改动方法里有 {down} 个没有完成审查"
                f"（其余 {n - down} 个发现 {len(rows)} 个问题）")
    else:
        head = f"### 后端风险检查：审查了 {n} 个改动方法，发现 {len(rows)} 个可能由本次改动引入的问题"
    if not rows:
        lines = [head] if down else [head, "", "没有发现这次改动引入的事务、并发、缓存、消息或幂等问题。"]
    else:
        lines = [head, "", "| 级别 | 位置 | 结论 |", "|---|---|---|"]
        for x in rows[:MAX_ROWS]:
            f = x["f"]
            ev = f["evidence_valid"][0]
            lv = "加重已有问题" if f.get("scope") == "aggravated" else f"{f.get('verdict')}/{f.get('severity')}"
            lines.append(f"| {lv} | `{ev['path']}:{ev['line']}` | {f.get('title')} |")
        if len(rows) > MAX_ROWS:
            lines += ["", f"另有 {len(rows) - MAX_ROWS} 个优先级较低的问题没有列出，完整列表见代码扫描结果。"]
    if down:
        hits = pr.get("rule_hits") or []
        lines += ["", f"没审查完的方法改为只跑规则层（规则只覆盖 {len(prompts.RULE_CARDS)} 类问题，命中未经模型复核，可能误报；"
                      "没有命中也不代表没有问题）。稍后重新运行这项检查即可补上完整审查。"]
        if hits:
            lines += ["", "| 规则命中 | 位置 |", "|---|---|"]
            for h in hits:
                title = prompts.RULE_CARDS.get(h["rule"], {}).get("title", h["rule"])
                lines.append(f"| {title}（`{h['rule']}`） | `{h['path']}:{h['line']}` |")
        else:
            lines += ["", "规则层在这些方法里没有命中。"]
    if pr["skipped"]:
        lines += ["", f"改动方法超过 {MAX_METHODS} 个，以下未审查：" + "、".join(pr["skipped"][:10])]
    lines += ["", "<sub>由大模型生成，可能有误；证据行号已校验存在。</sub>"]
    return "\n".join(lines) + "\n"


def git_diff(repo: Path, base: str) -> str:
    cmd = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "diff", "--no-color", "--no-ext-diff",
           "--no-textconv", "--unified=3", f"{base}...HEAD", "--", "*.java"]
    return subprocess.run(cmd, capture_output=True, text=True, check=True, encoding="utf-8").stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("--base", required=True)
    ap.add_argument("--sarif", default="")
    ap.add_argument("--md", default="")
    ap.add_argument("--thinking", action="store_true")
    ap.add_argument("--scope3", action="store_true", help="验证时区分“加重已有问题”，按 note 级别报出（需要 --thinking）")
    ap.add_argument("--cache", default=".risk-agent-cache")
    a = ap.parse_args()
    root = Path(a.repo).resolve()
    t0 = time.time()
    chat = Chat(a.cache, thinking=a.thinking)
    pr = review_pr(root, git_diff(root, a.base), chat, verify=a.thinking, scope3=a.scope3 and a.thinking)
    degraded = pr["status"] == "degraded"
    if a.sarif and not degraded:
        Path(a.sarif).write_text(json.dumps(to_sarif(pr), ensure_ascii=False, indent=1), encoding="utf-8")
    if degraded:
        print("模型服务不可用，已降级为只跑规则层；不写 SARIF（避免把之前的告警当成已修复关掉）", file=sys.stderr)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"degraded={'true' if degraded else 'false'}\n")
    md = to_markdown(pr)
    if a.md:
        Path(a.md).write_text(md, encoding="utf-8")
    print(md)
    print(f"用时 {time.time() - t0:.0f}s，模型用量 {json.dumps(chat.usage, ensure_ascii=False)}", file=sys.stderr)


if __name__ == "__main__":
    main()
