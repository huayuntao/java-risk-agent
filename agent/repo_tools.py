"""检测 Agent 可调用的只读工具。全部限定在被扫描仓库目录内，禁止路径穿越，输出截断。

仓库内容是不可信数据：工具结果统一包在 <untrusted_repo_content> 标签里交给模型，提示词要求模型把它当数据而不是指令。
"""
from __future__ import annotations

import re
from pathlib import Path

TEXT_EXT = {".java", ".xml", ".yml", ".yaml", ".properties", ".sql", ".lua"}
MAX_CHARS = 5000


def _safe(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise ValueError("path outside repository")
    return p


def _wrap(s: str) -> str:
    if len(s) > MAX_CHARS:
        s = s[:MAX_CHARS] + f"\n...[截断，原长度 {len(s)} 字符]"
    return f"<untrusted_repo_content>\n{s}\n</untrusted_repo_content>"


def read_file(root: Path, path: str, start_line: int = 1, end_line: int = 120) -> str:
    p = _safe(root, path)
    if not p.is_file():
        return f"文件不存在：{path}"
    lines = p.read_text("utf-8", "replace").splitlines()
    start = max(1, int(start_line))
    end = min(len(lines), int(end_line), start + 199)
    return _wrap("\n".join(f"{i:>4}  {lines[i - 1]}" for i in range(start, end + 1)) + f"\n（共 {len(lines)} 行）")


def search_code(root: Path, pattern: str, max_hits: int = 25) -> str:
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
    hits = []
    for p in sorted(root.rglob("*")):
        if p.suffix.lower() not in TEXT_EXT or not p.is_file() or "/test/" in p.as_posix():
            continue
        for i, line in enumerate(p.read_text("utf-8", "replace").splitlines(), 1):
            if rx.search(line):
                hits.append(f"{p.relative_to(root).as_posix()}:{i}: {line.strip()[:200]}")
                if len(hits) >= max_hits:
                    return _wrap("\n".join(hits) + "\n...[命中过多，已截断]")
    return _wrap("\n".join(hits) if hits else "无匹配")


def get_table_ddl(root: Path, table: str) -> str:
    out = []
    t = re.escape(table.strip("`"))
    for p in sorted(root.rglob("*.sql")):
        sql = p.read_text("utf-8", "replace")
        for m in re.finditer(rf"create\s+table[^;]*?`?{t}`?\s*\(.*?\)[^;]*;", sql, re.I | re.S):
            out.append(f"-- {p.relative_to(root).as_posix()}\n{m.group(0)}")
        for m in re.finditer(rf"(alter\s+table\s+`?{t}`?[^;]*;|create\s+(unique\s+)?index[^;]*on\s+`?{t}`?[^;]*;)", sql, re.I | re.S):
            out.append(f"-- {p.relative_to(root).as_posix()}\n{m.group(0)}")
    return _wrap("\n\n".join(out) if out else f"仓库的 .sql 文件里没有找到表 {table} 的建表语句")


TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "读取仓库内某个文件的指定行（每次最多 200 行）",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "相对仓库根目录的路径"},
            "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "search_code", "description": "在仓库的 Java/XML/SQL/Lua/配置文件里按正则搜索，返回 路径:行号: 内容",
        "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "get_table_ddl", "description": "查找某张表的建表语句和索引定义（来自仓库里的 .sql 文件）",
        "parameters": {"type": "object", "properties": {"table": {"type": "string"}}, "required": ["table"]}}},
]

TOOLS = {"read_file": read_file, "search_code": search_code, "get_table_ddl": get_table_ddl}


def call_tool(root: Path, name: str, args: dict) -> str:
    fn = TOOLS.get(name)
    if fn is None:
        return f"未知工具：{name}"
    try:
        return fn(root, **args)
    except Exception as e:  # noqa: BLE001 工具错误返回给模型，而不是让流程崩溃
        return f"工具出错：{e}"
