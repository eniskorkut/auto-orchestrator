#!/usr/bin/env python3
"""Python extractor for the code graph (stdlib ``ast``); implements tools/graph_types.py Extractor.

Emits, per the contract in graph_types.py:
  file node (id = path), class / function / method nodes (id = "<path>::<qualname>"),
  defines (class or file -> symbol, exact), imports (file -> "mod:<name>", exact),
  calls (symbol or file -> "sym:<callee simple name>", inferred). Never raises on bad source.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath

try:
    from .graph_types import Edge, ExtractResult, Node  # tools.graph_python: same copy as the core
except ImportError:  # loaded as a top-level module (tools/ on sys.path or run as a script)
    from graph_types import Edge, ExtractResult, Node


class _Ctx:
    """Scope of the statements being walked.

    container: node id that ``defines`` edges start from (file, or nearest enclosing class).
    prefix:    qualname prefix for symbols defined here ("" at module level).
    call_src:  node id that ``calls`` edges start from (file, or enclosing function/method).
    kind:      "module" | "class" | "function" -- decides function vs method.
    """

    __slots__ = ("container", "prefix", "call_src", "kind")

    def __init__(self, container: str, prefix: str, call_src: str, kind: str):
        self.container = container
        self.prefix = prefix
        self.call_src = call_src
        self.kind = kind


class PythonExtractor:
    name = "python-ast"
    extensions = (".py",)

    def available(self) -> tuple[bool, str]:
        return True, ""

    def extract(self, path: str, text: str) -> ExtractResult:
        posix = path.replace("\\", "/")
        file_node = Node(id=path, kind="file", name=PurePosixPath(posix).name, path=path, line=1)
        if text.startswith("\ufeff"):  # a UTF-8 byte order mark is not Python source; ast rejects it
            text = text[1:]
        try:
            tree = ast.parse(text, filename=path)
        except (SyntaxError, ValueError, RecursionError) as exc:
            return ExtractResult(nodes=[file_node], edges=[], error=str(exc) or type(exc).__name__)
        walker = _Walker(path, file_node)
        try:
            walker.walk_module(tree)
        except RecursionError as exc:
            return ExtractResult(nodes=[file_node], edges=[], error=f"nesting too deep: {exc}")
        return ExtractResult(
            nodes=list(walker.nodes.values()),
            edges=list(walker.edges.values()),
            error=None,
        )


class _Walker:
    def __init__(self, path: str, file_node: Node):
        self.path = path
        self.nodes: dict[str, Node] = {path: file_node}
        self.edges: dict[tuple[str, str, str, str], Edge] = {}

    # -- helpers -------------------------------------------------------------------------
    def _add_node(self, node: Node) -> None:
        # A name defined twice (e.g. in if/else branches) keeps its first node.
        self.nodes.setdefault(node.id, node)

    def _add_edge(self, src: str, dst: str, kind: str, confidence: str, line: int = 0) -> None:
        # one edge per (src, dst, kind, confidence); the first occurrence keeps its line
        key = (src, dst, kind, confidence)
        if key not in self.edges:
            self.edges[key] = Edge(src=src, dst=dst, kind=kind, confidence=confidence, line=line)

    def _calls_in(self, expr: ast.AST, ctx: _Ctx) -> None:
        for sub in ast.walk(expr):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            else:
                continue
            self._add_edge(ctx.call_src, f"sym:{name}", "calls", "inferred", getattr(sub, "lineno", 0))

    # -- walking -------------------------------------------------------------------------
    def walk_module(self, tree: ast.Module) -> None:
        ctx = _Ctx(container=self.path, prefix="", call_src=self.path, kind="module")
        self._other(tree, ctx)

    def _stmt(self, node: ast.AST, ctx: _Ctx) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._function(node, ctx)
        elif isinstance(node, ast.ClassDef):
            self._class(node, ctx)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                self._add_edge(self.path, f"mod:{alias.name}", "imports", "exact", node.lineno)
        elif isinstance(node, ast.ImportFrom):
            self._import_from(node, ctx)
        else:
            self._other(node, ctx)

    def _other(self, node: ast.AST, ctx: _Ctx) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case)):
                self._stmt(child, ctx)
            elif isinstance(child, ast.expr):
                self._calls_in(child, ctx)
            else:
                self._other(child, ctx)

    def _import_from(self, node: ast.ImportFrom, ctx: _Ctx) -> None:
        if node.module:
            # absolute ("from a.b import c") and "from .m import y" (relative, dots dropped)
            self._add_edge(self.path, f"mod:{node.module}", "imports", "exact", node.lineno)
            return
        # "from . import x": the imported names are the modules
        for alias in node.names:
            if alias.name != "*":
                self._add_edge(self.path, f"mod:{alias.name}", "imports", "exact", node.lineno)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, ctx: _Ctx) -> None:
        # decorators, defaults and return annotations run in the enclosing scope
        for dec in node.decorator_list:
            self._calls_in(dec, ctx)
        args = node.args
        for default in list(args.defaults) + [d for d in args.kw_defaults if d is not None]:
            self._calls_in(default, ctx)

        qual = ctx.prefix + node.name
        sym_id = f"{self.path}::{qual}"
        kind = "method" if ctx.kind == "class" else "function"
        self._add_node(Node(id=sym_id, kind=kind, name=node.name, path=self.path, line=node.lineno,
                            end_line=getattr(node, "end_lineno", None) or node.lineno))
        self._add_edge(ctx.container, sym_id, "defines", "exact", node.lineno)

        body_ctx = _Ctx(container=ctx.container, prefix=qual + ".", call_src=sym_id, kind="function")
        for stmt in node.body:
            self._stmt(stmt, body_ctx)

    def _class(self, node: ast.ClassDef, ctx: _Ctx) -> None:
        for expr in list(node.bases) + [kw.value for kw in node.keywords] + list(node.decorator_list):
            self._calls_in(expr, ctx)

        qual = ctx.prefix + node.name
        sym_id = f"{self.path}::{qual}"
        self._add_node(Node(id=sym_id, kind="class", name=node.name, path=self.path, line=node.lineno,
                            end_line=getattr(node, "end_lineno", None) or node.lineno))
        self._add_edge(ctx.container, sym_id, "defines", "exact", node.lineno)

        # class body: its defines start at the class; calls still belong to the enclosing scope
        body_ctx = _Ctx(container=sym_id, prefix=qual + ".", call_src=ctx.call_src, kind="class")
        for stmt in node.body:
            self._stmt(stmt, body_ctx)


def register_all(register) -> None:
    register(PythonExtractor())
