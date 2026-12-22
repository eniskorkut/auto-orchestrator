#!/usr/bin/env python3
"""tree-sitter extractor for JavaScript and TypeScript (optional dependency).

Implements the Extractor protocol from tools/graph_types.py. The tree-sitter packages are
imported lazily, so this module imports and runs without them: available() then reports why,
and extract() returns the file node with that reason as ``error``.

Install (not done automatically):
    pip install tree-sitter tree-sitter-javascript tree-sitter-typescript
"""
from __future__ import annotations

import posixpath
from typing import Any

try:
    from .graph_types import Edge, ExtractResult, Node
except ImportError:  # loaded as a top-level module (tools/ on sys.path)
    from graph_types import Edge, ExtractResult, Node

NAME = "tree-sitter-js"
EXTENSIONS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")
INSTALL_HINT = ("tree-sitter not installed: pip install tree-sitter "
                "tree-sitter-javascript tree-sitter-typescript")

_STRIP_EXTS = (".mjs", ".cjs", ".jsx", ".tsx", ".ts", ".js")
_FUNCTION_DECL_TYPES = ("function_declaration", "generator_function_declaration")
_FUNCTION_VALUE_TYPES = ("arrow_function", "function_expression", "function")
_QUOTES = "'\"`"

_parsers: dict[str, Any] = {}


def _grammar_for(extension: str) -> str:
    ext = extension.lower()
    if ext == ".ts":
        return "typescript"
    if ext == ".tsx":
        return "tsx"
    return "javascript"


def _load_parser(grammar: str) -> Any | None:
    """Build a tree-sitter Parser for the grammar, or None when the packages are missing."""
    if grammar in _parsers:
        return _parsers[grammar]
    parser = None
    try:
        from tree_sitter import Language, Parser
        if grammar == "javascript":
            import tree_sitter_javascript as mod
            language = Language(mod.language())
        else:
            import tree_sitter_typescript as mod
            ptr = mod.language_tsx() if grammar == "tsx" else mod.language_typescript()
            language = Language(ptr)
        parser = Parser(language)
    except Exception:
        parser = None
    _parsers[grammar] = parser
    return parser


def normalize_specifier(spec: str) -> str:
    """Turn an import specifier into the name used in "mod:" edges.

    './utils/fmt.js' -> 'utils/fmt', '../x' -> 'x', '@scope/pkg' -> '@scope/pkg'.
    Only leading './' and '../' segments and known JS/TS extensions are removed.
    """
    s = spec.strip().replace("\\", "/")
    while True:
        if s.startswith("./"):
            s = s[2:]
        elif s.startswith("../"):
            s = s[3:]
        else:
            break
    for ext in _STRIP_EXTS:
        if s.endswith(ext):
            s = s[: -len(ext)]
            break
    return s


# ---- small node helpers (work on real tree-sitter nodes and on fakes) -------------------

def _type(node: Any) -> str:
    return getattr(node, "type", "") or ""


def _text(node: Any) -> str:
    if node is None:
        return ""
    value = getattr(node, "text", None)
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _field(node: Any, name: str) -> Any:
    return node.child_by_field_name(name)


def _field_text(node: Any, name: str) -> str:
    return _text(_field(node, name))


def _children(node: Any) -> list:
    return list(getattr(node, "children", None) or [])


def _line(node: Any) -> int:
    start = getattr(node, "start_point", None)
    if not start:
        return 0
    return int(start[0]) + 1


def _end_line(node: Any) -> int:
    end = getattr(node, "end_point", None)
    if not end:
        return _line(node)
    return int(end[0]) + 1


def _string_value(node: Any) -> str:
    text = _text(node).strip()
    if len(text) >= 2 and text[0] in _QUOTES and text[-1] == text[0]:
        return text[1:-1]
    return ""


def _callee_name(fn: Any) -> str | None:
    if fn is None:
        return None
    if _type(fn) == "identifier":
        return _text(fn) or None
    if _type(fn) == "member_expression":
        return _field_text(fn, "property") or None
    return None


def _require_specifier(call: Any) -> str:
    args = _field(call, "arguments")
    if args is None:
        return ""
    for child in _children(args):
        if _type(child) == "string":
            return _string_value(child)
    return ""


class _Collector:
    """Walks one file's tree and collects nodes and de-duplicated edges."""

    def __init__(self, path: str):
        self.path = path
        self.nodes: list[Node] = [
            Node(id=path, kind="file", name=posixpath.basename(path), path=path, line=0)
        ]
        self._node_ids = {path}
        self.edges: list[Edge] = []
        self._edge_keys: set[tuple[str, str, str, str]] = set()

    def _add_symbol(self, name: str, kind: str, node: Any, qualname: str) -> str:
        sid = f"{self.path}::{qualname}"
        if sid not in self._node_ids:
            self._node_ids.add(sid)
            self.nodes.append(Node(id=sid, kind=kind, name=name, path=self.path,
                                   line=_line(node), end_line=_end_line(node)))
        return sid

    def _add_edge(self, src: str, dst: str, kind: str, confidence: str, line: int = 0) -> None:
        key = (src, dst, kind, confidence)
        if key in self._edge_keys:
            return
        self._edge_keys.add(key)
        self.edges.append(Edge(src=src, dst=dst, kind=kind, confidence=confidence, line=line))

    def visit(self, node: Any, container: str, scope: str, cls: str | None = None) -> None:
        """container: id that receives defines edges; scope: id that owns calls;
        cls: class name when node is directly inside a class body."""
        kind = _type(node)
        top = scope == self.path  # not inside a function body: symbols are emitted here

        if kind == "class_declaration" and top:
            name = _field_text(node, "name")
            if name:
                sid = self._add_symbol(name, "class", node, name)
                self._add_edge(container, sid, "defines", "exact", _line(node))
                for child in _children(node):
                    self.visit(child, sid, self.path, name)
                return

        elif kind in _FUNCTION_DECL_TYPES and top:
            name = _field_text(node, "name")
            if name:
                sid = self._add_symbol(name, "function", node, name)
                self._add_edge(container, sid, "defines", "exact", _line(node))
                for child in _children(node):
                    self.visit(child, sid, sid, None)
                return

        elif kind == "method_definition" and top and cls is not None:
            name = _field_text(node, "name")
            if name:
                sid = self._add_symbol(name, "method", node, f"{cls}.{name}")
                self._add_edge(container, sid, "defines", "exact", _line(node))
                for child in _children(node):
                    self.visit(child, sid, sid, None)
                return

        elif kind == "variable_declarator" and top:
            name_node = _field(node, "name")
            value = _field(node, "value")
            if (name_node is not None and _type(name_node) == "identifier"
                    and value is not None and _type(value) in _FUNCTION_VALUE_TYPES):
                name = _text(name_node)
                sid = self._add_symbol(name, "function", node, name)
                self._add_edge(container, sid, "defines", "exact", _line(node))
                for child in _children(value):
                    self.visit(child, sid, sid, None)
                return

        elif kind == "call_expression":
            fn = _field(node, "function")
            if fn is not None and _type(fn) == "identifier" and _text(fn) == "require":
                spec = _require_specifier(node)
                if spec:
                    self._add_edge(self.path, "mod:" + normalize_specifier(spec),
                                   "imports", "exact", _line(node))
            else:
                callee = _callee_name(fn)
                if callee:
                    self._add_edge(scope, "sym:" + callee, "calls", "inferred", _line(node))

        elif kind in ("import_statement", "export_statement"):
            source = _field(node, "source")
            if source is not None:
                spec = _string_value(source)
                if spec:
                    self._add_edge(self.path, "mod:" + normalize_specifier(spec),
                                   "imports", "exact", _line(node))

        for child in _children(node):
            self.visit(child, container, scope, cls)


def extract_tree(root: Any, path: str) -> ExtractResult:
    """Extract nodes and edges from a parsed root node (real or fake). Never parses."""
    collector = _Collector(path)
    collector.visit(root, path, path, None)
    return ExtractResult(nodes=collector.nodes, edges=collector.edges)


class TreeSitterJsExtractor:
    name = NAME
    extensions = EXTENSIONS

    def available(self) -> tuple[bool, str]:
        if _load_parser("javascript") is not None:
            return (True, "")
        return (False, INSTALL_HINT)

    def _file_only(self, path: str, error: str) -> ExtractResult:
        node = Node(id=path, kind="file", name=posixpath.basename(path), path=path, line=0)
        return ExtractResult(nodes=[node], error=error)

    def extract(self, path: str, text: str) -> ExtractResult:
        ok, reason = self.available()
        if not ok:
            return self._file_only(path, reason)
        try:
            parser = _load_parser(_grammar_for(posixpath.splitext(path)[1]))
            if parser is None:
                return self._file_only(path, INSTALL_HINT)
            tree = parser.parse(text.encode("utf-8"))
            return extract_tree(tree.root_node, path)
        except Exception as exc:  # the contract: never raise on bad input
            return self._file_only(path, f"tree-sitter extraction failed: {exc}")


def register_all(register) -> None:
    """Register this extractor. Registered even when unavailable so the core can report why."""
    register(TreeSitterJsExtractor())
