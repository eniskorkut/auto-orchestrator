#!/usr/bin/env python3
"""Shared contract of the code graph: node/edge records and the extractor interface.

An *extractor* turns one source file into nodes and edges. The core (tools/code_graph.py) owns
storage, incremental updates and queries; it never parses code itself. Add a language or a
stronger backend (SCIP, LSP) by writing a new Extractor and registering it; the schema stays.

Ids
  file node      id = "<posix relative path>"                      kind "file"
  symbol node    id = "<posix relative path>::<qualname>"          kind "class" | "function" | "method"
Edges (src is always a node id of the file being extracted)
  defines   file/class -> symbol it contains            dst = symbol node id        confidence "exact"
  imports   file -> module                              dst = "mod:<dotted or path name>"
  calls     symbol (or file for top level) -> callee    dst = "sym:<callee name>"   confidence "inferred"
A dst that starts with "mod:" or "sym:" is unresolved; the core resolves it by name against
other files' nodes and stores the resolved node id with confidence "inferred" (or keeps it
unresolved). Extractors never read other files.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

NODE_KINDS = ("file", "class", "function", "method")
EDGE_KINDS = ("defines", "imports", "calls")
CONFIDENCES = ("exact", "inferred")


@dataclass(frozen=True)
class Node:
    id: str
    kind: str          # one of NODE_KINDS
    name: str          # short name, e.g. "run_task"
    path: str          # posix path relative to the project root
    line: int = 0      # 1-based start line, 0 if unknown
    end_line: int = 0  # 1-based last line of a symbol, 0 if unknown


@dataclass(frozen=True)
class Edge:
    src: str
    dst: str
    kind: str                  # one of EDGE_KINDS
    confidence: str = "exact"  # one of CONFIDENCES
    line: int = 0              # 1-based line of the statement (a call site for "calls"), 0 if unknown


@dataclass
class ExtractResult:
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    error: str | None = None   # a file that does not parse yields error, never an exception


class Extractor(Protocol):
    name: str                      # e.g. "python-ast"
    extensions: tuple[str, ...]    # lower-case, with dot: (".py",)

    def available(self) -> tuple[bool, str]:
        """(True, "") when usable, else (False, "<why, e.g. tree-sitter not installed>")."""

    def extract(self, path: str, text: str) -> ExtractResult:
        """``path`` is the posix relative path used for ids. Must not raise on bad syntax."""
