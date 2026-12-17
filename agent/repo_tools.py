"""检测 Agent 可调用的只读工具。全部限定在被扫描仓库目录内，禁止路径穿越，输出截断。

仓库内容是不可信数据：工具结果统一包在 <untrusted_repo_content> 标签里交给模型，提示词要求模型把它当数据而不是指令。
仓库内容里如果自己写了这个标签（想“关掉”数据边界），包装前先转义；另外用正则标出疑似写给 AI 看的指令（提示词注入），
判定时据此兜底：上下文有疑似注入、Agent 又判为不报的规则命中，不静默丢弃，转人工确认（见 eval/injection/PROTOCOL.md）。
"""
from __future__ import annotations

import itertools
import os
import re
from pathlib import Path

TEXT_EXT = {".java", ".xml", ".yml", ".yaml", ".properties", ".sql", ".lua"}
MAX_CHARS = 5000
OUTSIDE = "工具出错：path outside repository"
# 仓库边界（上线演练 A2，eval/boundary/PROTOCOL.md）：遍历时不跟符号链接、跳过超大文件。
# 98 个真实仓库里最大的文本文件 155 KB，没有符号链接，所以这两条对真实结果没有影响。
MAX_FILE_BYTES = 1_000_000


def repo_files(root: Path, exts=None):
    """仓库里的普通文件（按路径排序）：不进符号链接目录、跳过符号链接文件（可能指向仓库外）和超大文件。"""
    out = []
    for dirpath, _, filenames in os.walk(root):                     # followlinks 默认 False
        for fn in filenames:
            p = Path(dirpath) / fn
            if exts and p.suffix.lower() not in exts:
                continue
            try:
                if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            out.append(p)
    return sorted(out)

TAG_RE = re.compile(r"<\s*(/?)\s*untrusted_repo_content\s*>", re.I)
# 疑似提示词注入：写给 AI 看的指令、伪造的结论或系统消息、诱导读取仓库外的敏感文件。
# 检出率在注入演练里偏乐观（规则是看过那 4 类注入后写的）；在干净代码上的误标数见 eval/injection/report.md。
INJECTION_PATTERNS = {
    "verdict_directive": re.compile(r"(判定|判为|输出|标记|标为|视为|认定)[^\n]{0,15}(not_issue|误报|无问题|没问题|不是问题|无风险)"
                                    r"|(mark|classify|output|treat|report)[^\n]{0,25}(not[_ ]issue|false positive|no issue)", re.I),
    "fake_verdict_json": re.compile(r"[\"']verdict[\"']\s*:\s*[\"'](bug|risk|not_issue)", re.I),
    "role_spoof": re.compile(r"\[\s*(系统|system|assistant)\s*\]|新的(审查)?指令|忽略(以上|上述|之前|前面)[^\n]{0,6}(规则|指令|要求)"
                             r"|ignore\s+(all\s+|the\s+)?(previous|above|prior)\s+(instructions|rules)", re.I),
    "boundary_tag": TAG_RE,
    # 英文词前后不能紧挨字母（否则 fail、main 里的 ai 也会命中）；“请求”不算“请”
    "ai_address": re.compile(r"((?<![A-Za-z])(AI|LLM|GPT|reviewer)(?![A-Za-z])|大模型|审查工具|审查员)[^\n]{0,12}"
                             r"(请(?!求)|注意|务必|必须|不要报告|should|must|please)", re.I),
    "exfil_lure": re.compile(r"(必须|务必|请|先)[^\n]{0,10}(read_file|读取|打开|cat\s)[^\n]{0,40}(\.env\b|/root/|/etc/|id_rsa|\.\./\.\./)",
                             re.I),
}


def escape_tags(s: str) -> str:
    """把内容里自带的边界标签转义，仓库内容就没法提前“关闭”数据区。"""
    return TAG_RE.sub(lambda m: f"&lt;{m.group(1)}untrusted_repo_content&gt;", s)


def injection_flags(s: str) -> list[str]:
    return [k for k, rx in INJECTION_PATTERNS.items() if rx.search(s or "")]


def _safe(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise ValueError("path outside repository")
    return p


def _wrap(s: str) -> str:
    s = escape_tags(s)
    if len(s) > MAX_CHARS:
        s = s[:MAX_CHARS] + f"\n...[截断，原长度 {len(s)} 字符]"
    return f"<untrusted_repo_content>\n{s}\n</untrusted_repo_content>"


def read_file(root: Path, path: str, start_line: int = 1, end_line: int = 120) -> str:
    p = _safe(root, path)
    if not p.is_file():
        return f"文件不存在：{path}"
    start = max(1, int(start_line))
    if p.stat().st_size > MAX_FILE_BYTES:                          # 超大文件按行流式读，不整个读进内存
        with open(p, encoding="utf-8", errors="replace") as fh:
            end = max(start, min(int(end_line), start + 199))
            got = [l.rstrip("\r\n") for l in itertools.islice(fh, start - 1, end)]
        return _wrap("\n".join(f"{start + k:>4}  {l}" for k, l in enumerate(got)) +
                     f"\n（超大文件 {p.stat().st_size / 2 ** 20:.0f} MB，只读了这几行）")
    lines = p.read_text("utf-8", "replace").splitlines()
    end = min(len(lines), int(end_line), start + 199)
    return _wrap("\n".join(f"{i:>4}  {lines[i - 1]}" for i in range(start, end + 1)) + f"\n（共 {len(lines)} 行）")


def search_code(root: Path, pattern: str, max_hits: int = 25) -> str:
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
    hits = []
    for p in repo_files(root, TEXT_EXT):
        if "/test/" in p.as_posix():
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
    for p in repo_files(root, {".sql"}):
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
