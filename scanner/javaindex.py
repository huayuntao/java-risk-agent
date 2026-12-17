"""把一个 Java 仓库解析成可查询的索引：类、方法、注解、字符串常量、SQL 和 Lua 文本。

只做语法解析（tree-sitter），不编译、不运行仓库里的任何代码。注释里的旧代码天然被排除。
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_java as tsjava
from tree_sitter import Language, Parser

JAVA = Language(tsjava.language())
_LOCAL = threading.local()


def _parser() -> Parser:
    """tree-sitter 的 Parser 不能多线程共用（会抛 “the parser is already in use”），每个线程各用一个。"""
    if not hasattr(_LOCAL, "parser"):
        _LOCAL.parser = Parser(JAVA)
    return _LOCAL.parser

SKIP_DIRS = {"target", "build", ".git", "node_modules", "test", "tests"}


def text(n) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def walk(n):
    stack = [n]
    while stack:
        x = stack.pop()
        yield x
        stack.extend(reversed(x.children))


def walk_no_nested_class(n):
    """遍历方法体，但不进入内部类（内部类的方法单独算）。"""
    stack = [n]
    while stack:
        x = stack.pop()
        yield x
        stack.extend(reversed([c for c in x.children if c.type not in ("class_declaration", "class_body")]))


def annotations_of(decl) -> set[str]:
    out = set()
    for c in decl.children:
        if c.type == "modifiers":
            for a in c.children:
                if a.type in ("marker_annotation", "annotation"):
                    out.add(text(a.child_by_field_name("name")).split(".")[-1])
    return out


def modifiers_of(decl) -> set[str]:
    for c in decl.children:
        if c.type == "modifiers":
            return {text(x) for x in c.children if x.type not in ("marker_annotation", "annotation")}
    return set()


def args_of(inv) -> list:
    al = inv.child_by_field_name("arguments")
    return list(al.named_children) if al is not None else []


def enclosing(n, types):
    p = n.parent
    while p is not None and p.type not in types:
        p = p.parent
    return p


@dataclass
class Method:
    cls: "Clazz"
    node: object
    name: str
    annotations: set
    modifiers: set
    params: int
    line: int
    end_line: int

    @property
    def body(self):
        return self.node.child_by_field_name("body")

    def invocations(self):
        b = self.body
        return [n for n in walk_no_nested_class(b) if n.type == "method_invocation"] if b is not None else []

    def is_transactional(self) -> bool:
        return "Transactional" in self.annotations or "Transactional" in self.cls.annotations

    def locals(self) -> dict:
        out = {}
        b = self.body
        if b is None:
            return out
        for n in walk_no_nested_class(b):
            if n.type == "local_variable_declaration":
                for d in n.children_by_field_name("declarator"):
                    out[text(d.child_by_field_name("name"))] = d.child_by_field_name("value")
        return out


@dataclass
class Clazz:
    file: "JFile"
    node: object
    name: str
    annotations: set
    interfaces: str
    superclass: str
    methods: list = field(default_factory=list)
    fields: dict = field(default_factory=dict)  # 字段名 -> (类型文本, 初始值节点)
    outer: "Clazz | None" = None

    def top(self) -> "Clazz":
        c = self
        while c.outer is not None:
            c = c.outer
        return c


@dataclass
class JFile:
    path: Path
    rel: str
    src: bytes
    tree: object
    classes: list = field(default_factory=list)

    def lines(self, start: int, end: int) -> str:
        ls = self.src.decode("utf-8", "replace").splitlines()
        return "\n".join(f"{i + 1:>4}  {ls[i]}" for i in range(max(start - 1, 0), min(end, len(ls))))


MAX_FILE_BYTES = 1_000_000  # 98 个真实仓库里最大的 .java 155 KB


class Repo:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.files: list[JFile] = []
        self.sql: dict[str, str] = {}
        self.lua: dict[str, str] = {}
        self.constants: dict[str, str] = {}
        self.skipped: list[tuple[str, str]] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                p = Path(dirpath) / fn
                rel = p.relative_to(self.root).as_posix()
                low = fn.lower()
                try:
                    # 仓库边界（上线演练 A2）：符号链接可能指向仓库外（服务器上的密钥），超大文件会拖垮解析；都跳过并记下来
                    if p.is_symlink():
                        self.skipped.append((rel, "symlink"))
                        continue
                    if low.endswith((".java", ".lua")) and p.stat().st_size > MAX_FILE_BYTES:
                        self.skipped.append((rel, "too_large"))
                        continue
                    if low.endswith(".java"):
                        src = p.read_bytes()
                        self.files.append(self._parse(p, rel, src))
                    elif low.endswith(".sql") and p.stat().st_size < 5_000_000:
                        self.sql[rel] = p.read_text("utf-8", "replace")
                    elif low.endswith(".lua"):
                        self.lua[rel] = p.read_text("utf-8", "replace")
                except OSError:
                    continue
        for c in self.classes():
            for fname, (ftype, val) in c.fields.items():
                if val is not None and val.type == "string_literal":
                    self.constants.setdefault(fname, text(val)[1:-1])

    def _parse(self, p, rel, src) -> JFile:
        tree = _parser().parse(src)
        jf = JFile(p, rel, src, tree)

        def visit(node, outer):
            for n in node.children:
                if n.type in ("class_declaration", "enum_declaration", "interface_declaration"):
                    body = n.child_by_field_name("body")
                    c = Clazz(jf, n, text(n.child_by_field_name("name")), annotations_of(n),
                              text(n.child_by_field_name("interfaces")), text(n.child_by_field_name("superclass")),
                              outer=outer)
                    jf.classes.append(c)
                    if body is not None:
                        for m in body.children:
                            if m.type in ("method_declaration", "constructor_declaration"):
                                ps = m.child_by_field_name("parameters")
                                c.methods.append(Method(c, m, text(m.child_by_field_name("name")), annotations_of(m),
                                                        modifiers_of(m), len(ps.named_children) if ps else 0,
                                                        m.start_point[0] + 1, m.end_point[0] + 1))
                            elif m.type == "field_declaration":
                                ftype = text(m.child_by_field_name("type"))
                                for d in m.children_by_field_name("declarator"):
                                    c.fields[text(d.child_by_field_name("name"))] = (ftype, d.child_by_field_name("value"))
                        visit(body, c)

        visit(tree.root_node, None)
        return jf

    def classes(self):
        for f in self.files:
            yield from f.classes

    def methods(self):
        for c in self.classes():
            yield from c.methods

    def method_of(self, node) -> Method | None:
        m = enclosing(node, ("method_declaration", "constructor_declaration"))
        if m is None:
            return None
        for meth in self.methods():
            if meth.node == m:
                return meth
        return None

    def resolve_str(self, node, meth: Method | None = None, depth=0) -> str | None:
        """尽量把表达式解析成字符串常量：字面量、局部变量、字段常量、静态导入的常量、简单拼接。"""
        if node is None or depth > 4:
            return None
        t = node.type
        if t == "string_literal":
            return text(node)[1:-1]
        if t == "parenthesized_expression" and node.named_children:
            return self.resolve_str(node.named_children[0], meth, depth + 1)
        if t == "binary_expression":
            l, r = node.child_by_field_name("left"), node.child_by_field_name("right")
            a, b = self.resolve_str(l, meth, depth + 1), self.resolve_str(r, meth, depth + 1)
            return a + b if a is not None and b is not None else None
        name = None
        if t == "identifier":
            name = text(node)
            if meth is not None:
                loc = meth.locals()
                if name in loc:
                    return self.resolve_str(loc[name], meth, depth + 1)
                for c in (meth.cls, meth.cls.top()):
                    if name in c.fields:
                        return self.resolve_str(c.fields[name][1], None, depth + 1)
        elif t == "field_access":
            name = text(node.child_by_field_name("field"))
        if name is not None:
            return self.constants.get(name)
        return None
