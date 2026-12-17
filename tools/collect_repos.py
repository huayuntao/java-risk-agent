"""采集项目②的评测仓库：通过 GitHub 搜索找最近更新的黑马点评、苍穹外卖学生仓库，稀疏浅克隆（只取 Java/XML/YAML/properties/SQL）。

用法：python -I collect_repos.py <仓库存放目录> <清单输出.tsv>
仓库内容一律当作不可信数据：只读取文件，不构建、不运行。只在本地分析，对外只发布匿名统计。
"""
import json, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path

QUERIES = [("hm-dianping language:Java", 60), ("sky-take-out language:Java", 40)]

def search(q, n):
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({"q": q, "sort": "updated", "per_page": n})
    req = urllib.request.Request(url, headers={"User-Agent": "repo-survey-script", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["items"]

def run(args, cwd=None):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=300)

def main(dest, manifest):
    dest = Path(dest); dest.mkdir(parents=True, exist_ok=True)
    rows = []
    for q, n in QUERIES:
        for it in search(q, n):
            rows.append((q.split()[0], it["full_name"], it["default_branch"], it["size"]))
        time.sleep(7)
    out = ["project\trepo\tbranch\tsize_kb\tlocal_dir\thead_sha\tstatus"]
    for i, (proj, full, branch, size) in enumerate(rows):
        local = dest / f"{proj}__{i:03d}"
        status, sha = "ok", ""
        if size > 300_000:
            status = "skip_too_large"
        else:
            if not local.exists():
                r = run(["git", "-c", "core.hooksPath=NUL", "-c", "core.symlinks=false", "clone", "--depth", "1", "--filter=blob:none", "--sparse", "--no-tags",
                         f"https://github.com/{full}.git", str(local)])
                if r.returncode != 0:
                    status = "clone_failed"
            if status == "ok":
                run(["git", "sparse-checkout", "set", "--no-cone", "*.java", "*.xml", "*.yml", "*.yaml", "*.properties", "*.sql"], cwd=local)
                sha = run(["git", "rev-parse", "HEAD"], cwd=local).stdout.strip()
        out.append(f"{proj}\t{full}\t{branch}\t{size}\t{local.name}\t{sha}\t{status}")
        print(f"[{i+1}/{len(rows)}] {full} {status}", flush=True)
    Path(manifest).write_text("\n".join(out) + "\n", encoding="utf-8")

if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
