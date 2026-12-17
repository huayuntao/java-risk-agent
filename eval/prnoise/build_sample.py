"""从带历史的仓库里抽真实提交当 PR（方案见 PROTOCOL.md）。不调用模型。

用法：python build_sample.py <带历史的仓库目录> <工作目录>
输出 <工作目录>/sample.jsonl（每行一个抽中的提交和改动方法数）和 <工作目录>/wt/<仓库>（检出到该提交）。
仓库内容是不可信数据：禁 hooks、禁符号链接、不用外部 diff，不构建、不运行。
"""
import collections
import json
import random
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "scanner"))
from javaindex import Repo  # noqa: E402
from pr_review import changed_methods, parse_diff  # noqa: E402

SEED = 20261217
PATTERNS = ["*.java", "*.xml", "*.yml", "*.yaml", "*.properties", "*.sql", "*.lua"]


def git(d, *a, t=300):
    r = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *a], cwd=d, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=t)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:200])
    return r.stdout


def commits(d: Path):
    """(sha, 改了几个 java 文件)：非合并、有父提交、改了 java。只用目录树，不取文件内容。"""
    out = []
    for block in git(d, "log", "head0", "--no-merges", "--min-parents=1", "--name-only", "--no-renames", "--format=%x00%H").split("\0")[1:]:
        lines = [x for x in block.splitlines() if x.strip()]
        n = sum(x.endswith(".java") for x in lines[1:])
        if n:
            out.append((lines[0], n))
    return out


def prepare(job):
    d, sha, work = job
    wt = work / "wt" / d.name
    try:
        if not wt.exists():
            git(d, "worktree", "add", "-q", "--no-checkout", "--detach", str(wt), sha)
            git(wt, "sparse-checkout", "set", "--no-cone", *PATTERNS)
            git(wt, "checkout", "-q", sha)
        diff = git(wt, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--unified=3", f"{sha}^", sha, "--", "*.java")
        hunks = parse_diff(diff)
        ms = changed_methods(Repo(wt), hunks)
        return {"repo": d.name, "sha": sha, "java_files": len({h.path for h in hunks}), "methods": len(ms),
                "diff_lines": sum(x[:1] in "+-" and x[:3] not in ("+++", "---") for x in diff.splitlines())}
    except Exception as e:  # noqa: BLE001
        return {"repo": d.name, "sha": sha, "error": str(e)[:200]}


def main():
    src, work = Path(sys.argv[1]), Path(sys.argv[2])
    work.mkdir(parents=True, exist_ok=True)
    repos = sorted(d for d in src.iterdir() if (d / ".done").exists())
    cs = {d: commits(d) for d in repos}
    seen = collections.Counter(s for v in cs.values() for s, _ in v)
    rng = random.Random(SEED)
    jobs, tot, dup = [], 0, 0
    for d in repos:
        own = [s for s, _ in cs[d] if seen[s] == 1]
        tot += len(cs[d])
        dup += len(cs[d]) - len(own)
        if own:
            jobs.append((d, rng.choice(sorted(own)), work))
    with ThreadPoolExecutor(6) as ex:
        rows = list(ex.map(prepare, jobs))
    rng.shuffle(rows)
    acc = 0
    for r in rows:
        r["run"] = False
        if 1 <= r.get("methods", 0) <= 20 and acc < 90:
            r["run"], acc = True, acc + r["methods"]
    with open(work / "sample.jsonl", "w", encoding="utf-8") as fo:
        for r in rows:
            fo.write(json.dumps(r, ensure_ascii=False) + "\n")
    ok = sorted(r["methods"] for r in rows if "methods" in r)
    print(json.dumps({"repos": len(repos), "java_commits": tot, "shared_commits_removed": dup, "repos_with_sample": len(jobs),
                      "errors": sum("error" in r for r in rows), "methods_p50": ok[len(ok) // 2], "methods_p90": ok[int(len(ok) * .9)],
                      "methods_max": ok[-1], "zero": sum(m == 0 for m in ok), "over20": sum(m > 20 for m in ok),
                      "run_prs": sum(r["run"] for r in rows), "run_methods": acc}, ensure_ascii=False))


if __name__ == "__main__":
    main()
