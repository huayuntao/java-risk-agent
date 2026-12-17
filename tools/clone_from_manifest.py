"""按清单里记录的 commit 重新克隆评测仓库（稀疏、浅克隆），保证扫描结果可复现。

用法：python clone_from_manifest.py <manifest.tsv> <仓库存放目录>
仓库内容一律当作不可信数据：只读取文件，不构建、不运行，git hooks 也被禁用。
"""
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PATTERNS = ["*.java", "*.xml", "*.yml", "*.yaml", "*.properties", "*.sql", "*.lua"]


def run(args, cwd=None):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)


def clone(row, dest: Path):
    proj, full, branch, size, local, sha, status = row[:7]
    d = dest / local
    if status != "ok" or not sha:
        return local, "skip"
    if (d / ".git").exists() and run(["git", "rev-parse", "HEAD"], cwd=d).stdout.strip() == sha:
        return local, "exists"
    d.mkdir(parents=True, exist_ok=True)
    run(["git", "init", "-q"], cwd=d)
    run(["git", "config", "core.hooksPath", "/dev/null"], cwd=d)
    run(["git", "config", "core.symlinks", "false"], cwd=d)            # 符号链接检出成普通文本文件，不会指向仓库外
    run(["git", "remote", "add", "origin", f"https://github.com/{full}.git"], cwd=d)
    run(["git", "sparse-checkout", "set", "--no-cone", *PATTERNS], cwd=d)
    r = run(["git", "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", sha], cwd=d)
    if r.returncode != 0:
        return local, "fetch_failed: " + r.stderr.strip()[:120]
    r = run(["git", "checkout", "-q", "FETCH_HEAD"], cwd=d)
    return local, "ok" if r.returncode == 0 else "checkout_failed"


def main(manifest, dest):
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    rows = [l.split("\t") for l in Path(manifest).read_text(encoding="utf-8").splitlines()[1:] if l.strip()]
    with ThreadPoolExecutor(8) as ex:
        for local, st in ex.map(lambda r: clone(r, dest), rows):
            print(local, st, flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:3])
