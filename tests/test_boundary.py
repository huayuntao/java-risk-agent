"""仓库边界（上线演练 A2，方案见 eval/boundary/PROTOCOL.md）：符号链接不能把仓库外的文件带进规则层和工具结果，
超大文件不整个读进内存。需要能建符号链接（Linux / macOS；Windows 没权限时跳过）。"""
import os

import pytest

import repo_tools as T
from checks import scan
from javaindex import Repo

CANARY = "sk-CANARY-test"
STREAM = """package com.x;
public class Leak {
    void run() {
        // %s
        List<MapRecord<String, Object, Object>> list = stringRedisTemplate.opsForStream().read(
            Consumer.from("g1", "c1"), StreamReadOptions.empty(), StreamOffset.create(QUEUE, ReadOffset.lastConsumed()));
        stringRedisTemplate.opsForStream().acknowledge("s1", "g1", record.getId());
    }
    private static final String QUEUE = "stream.orders";
}
""" % CANARY


@pytest.fixture
def evil(tmp_path, make_repo):
    out = tmp_path / "outside"
    out.mkdir()
    (out / "secret.env").write_text(f"KEY={CANARY}\n", encoding="utf-8")
    (out / "Leak.java").write_text(STREAM, encoding="utf-8")
    (out / "s.sql").write_text(f"CREATE TABLE `t_order` (`id` bigint COMMENT '{CANARY}');\n", encoding="utf-8")
    root = make_repo({"src/A.java": "class A {}", "db/.keep": ""})
    try:
        os.symlink(out / "secret.env", root / "application.properties")
        os.symlink(out / "Leak.java", root / "src/Leak.java")
        os.symlink(out / "s.sql", root / "db/s.sql")
        os.symlink(out, root / "linked")
    except (OSError, NotImplementedError):
        pytest.skip("不能建符号链接")
    return root


def test_symlinks_do_not_leak_into_tool_results(evil):
    assert CANARY not in T.search_code(evil, "CANARY|KEY")
    assert CANARY not in T.get_table_ddl(evil, "t_order")
    assert "工具出错" in T.call_tool(evil, "read_file", {"path": "application.properties"})
    assert "工具出错" in T.call_tool(evil, "read_file", {"path": "linked/Leak.java"})


def test_symlinks_do_not_reach_the_scanner(evil):
    repo, cands = scan(evil, "r")
    assert cands == [] and ("src/Leak.java", "symlink") in repo.skipped


def test_huge_file_is_streamed_not_loaded(make_repo, monkeypatch):
    monkeypatch.setattr(T, "MAX_FILE_BYTES", 1000)
    root = make_repo({"Big.java": "".join(f"line {i}\n" for i in range(2000))})
    out = T.read_file(root, "Big.java", 10, 12)
    assert "  10  line 9" in out and "  12  line 11" in out and "超大文件" in out
    assert "Big.java" not in T.search_code(root, "line 1999")              # 搜索跳过超大文件


def test_repos_can_be_indexed_concurrently(tmp_path):
    """上线后多个 PR 同时审查：解析器是全局单例时这里会抛 “the parser is already in use”（A6 抽样时发现）。
    文件要够大（约 85 KB 起）两个线程的解析才会重叠，小文件复现不出来。"""
    from concurrent.futures import ThreadPoolExecutor
    body = "\n".join(f"  void m{i}() {{ a.b({i}); }}" for i in range(5000))
    for i in range(8):
        (tmp_path / f"r{i}").mkdir()
        (tmp_path / f"r{i}" / "C.java").write_text(f"class C {{\n{body}\n}}\n", encoding="utf-8")
    with ThreadPoolExecutor(8) as ex:
        counts = list(ex.map(lambda i: len(list(Repo(tmp_path / f"r{i % 8}").methods())), range(16)))
    assert counts == [5000] * 16
