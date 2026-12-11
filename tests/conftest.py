import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in ("scanner", "agent", "eval/mutation"):
    sys.path.insert(0, str(ROOT / p))


@pytest.fixture
def make_repo(tmp_path):
    """把 {相对路径: 内容} 写成一个最小的仓库目录。"""
    def make(files: dict, name="repo"):
        root = tmp_path / name
        for rel, src in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(src, encoding="utf-8")
        return root
    return make
