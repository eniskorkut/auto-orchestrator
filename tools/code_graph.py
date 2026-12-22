#!/usr/bin/env python3
"""Code graph core: extractor registry, incremental SQLite store, name resolution, queries, CLI.

The core never parses code itself. Languages are supported by extractors (the contract is in
tools/graph_types.py) that call ``register``. The store is a derived cache at
``<root>/.auto-orchestrator/graph/graph.db``; it can be deleted and rebuilt from the sources.

Graph queries (callers, callees, impact, find, symbols, status) need a graph.db and never create
one. ``grep`` and ``advise`` need no graph at all. Consent state lives in
``<root>/.auto-orchestrator/graph/consent.json`` and, for "all", in ``~/.auto-orchestrator/graph-consent.json``
(the home directory can be overridden with the AUTO_ORCHESTRATOR_HOME environment variable).

Stdlib only. Paths are stored as posix paths relative to the project root.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
from collections import deque
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

SCHEMA_VERSION = "2"
STATE_DIRNAME = ".auto-orchestrator"
MAX_FILE_BYTES = 1024 * 1024
BINARY_PROBE_BYTES = 8192
MAX_TEXT_CHARS = 200
SKIP_DIRS = frozenset({
    ".git", "node_modules", ".auto-orchestrator", ".vault", "__pycache__",
    "venv", ".venv", "dist", "build",
})
DEFAULT_EXTRACTOR_MODULES = ("graph_python", "graph_treesitter")
LANG_CHOICES = ("py", "ts", "js")
LANG_SUFFIXES = {
    "py": (".py",),
    "ts": (".ts", ".tsx"),
    "js": (".js", ".jsx", ".mjs", ".cjs"),
}
TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
TEST_NAME_SUFFIXES = (
    ".test.ts", ".test.tsx", ".test.js", ".test.jsx",
    ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx", "_test.py",
)
CONSENT_CHOICES = ("project", "all", "never")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    hash TEXT NOT NULL,
    extractor TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    line INTEGER NOT NULL DEFAULT 0,
    end_line INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS edges (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    kind TEXT NOT NULL,
    confidence TEXT NOT NULL,
    line INTEGER NOT NULL DEFAULT 0,
    resolved_dst TEXT
);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS idx_edges_resolved ON edges(resolved_dst);
CREATE INDEX IF NOT EXISTS idx_nodes_name ON nodes(name);
CREATE INDEX IF NOT EXISTS idx_nodes_path ON nodes(path);
"""


class GraphMissing(RuntimeError):
    """No graph.db for this root. Queries say so and never create one."""


class GraphStale(RuntimeError):
    """graph.db was written by another schema version. Queries do not touch it; update rebuilds it."""


# ---------------------------------------------------------------- registry

_BY_EXT: dict[str, object] = {}
_ORDER: list[object] = []
_LOAD_ERRORS: dict[str, str] = {}
_defaults_loaded = False


def register(extractor) -> None:
    """Register an extractor for every extension it declares (later registrations win)."""
    if extractor not in _ORDER:
        _ORDER.append(extractor)
    for ext in extractor.extensions:
        _BY_EXT[ext.lower()] = extractor


def extractors() -> list:
    """All registered extractors, in registration order."""
    return list(_ORDER)


def clear_registry() -> None:
    global _defaults_loaded
    _BY_EXT.clear()
    _ORDER.clear()
    _LOAD_ERRORS.clear()
    _defaults_loaded = False


def get_for(path) -> object | None:
    """The registered extractor for ``path``'s extension if it is available, else None."""
    extractor = _BY_EXT.get(os.path.splitext(str(path))[1].lower())
    if extractor is None:
        return None
    ok, _why = extractor.available()
    return extractor if ok else None


def _import_bundled(mod_name: str) -> tuple[object | None, str]:
    """Import a bundled extractor module. When this core is imported as a package member
    (tools.code_graph) the package-qualified name is tried first; when it runs as a script or
    tools/ is on sys.path, the bare name. Returns (module, "") or (None, reasons)."""
    names = [f"{__package__}.{mod_name}"] if __package__ else []
    names.append(mod_name)
    reasons = []
    for full_name in names:
        try:
            return importlib.import_module(full_name), ""
        except ImportError as exc:
            reasons.append(f"{full_name}: {exc}")
    return None, "; ".join(reasons)


def load_default_extractors() -> None:
    """Register the bundled extractor modules (once). A module that cannot be imported is
    recorded in _LOAD_ERRORS; update() reports it when no extractor at all is registered."""
    global _defaults_loaded
    if _defaults_loaded:
        return
    _defaults_loaded = True
    for mod_name in DEFAULT_EXTRACTOR_MODULES:
        module, why = _import_bundled(mod_name)
        if module is None:
            _LOAD_ERRORS[mod_name] = why
            continue
        register_all = getattr(module, "register_all", None)
        if callable(register_all):
            register_all(register)


# ---------------------------------------------------------------- store

def db_path(root) -> Path:
    return Path(root) / STATE_DIRNAME / "graph" / "graph.db"


def _schema_version(con) -> str | None:
    has_meta = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone()
    if has_meta is None:
        return None
    row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return None if row is None else row[0]


def _open(root, create: bool = True) -> sqlite3.Connection:
    """Open graph.db. ``create=True`` (update) builds or rebuilds it; ``create=False`` (queries)
    raises GraphMissing or GraphStale and leaves the file alone."""
    path = db_path(root)
    if not create and not path.exists():
        raise GraphMissing(f"no code graph at {path}")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    version = _schema_version(con)
    if version is not None and version != SCHEMA_VERSION:
        con.close()
        if not create:
            raise GraphStale(f"graph.db at {path} was built by an older version of the tool")
        # The graph is a cache: a different schema is rebuilt from the sources.
        path.unlink()
        return _open(root, create=True)
    if version is None and not create:
        con.close()
        raise GraphMissing(f"no code graph at {path}")
    con.executescript(_SCHEMA)
    if version is None:
        con.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    return con


def _query(root, fn):
    con = _open(root, create=False)
    try:
        return fn(con)
    finally:
        con.close()


def _skip_dir(name: str) -> bool:
    return name in SKIP_DIRS or name.startswith(".")


def _walk(root: Path, start: Path) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(start):
        dirnames[:] = sorted(d for d in dirnames if not _skip_dir(d))
        for name in filenames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            found.append(Path(full).relative_to(root).as_posix())
    return found


def _rel(root: Path, given) -> str:
    p = Path(given)
    if p.is_absolute():
        p = p.relative_to(root)
    return Path(*p.parts).as_posix()


def _in_skipped_dir(rel: str) -> bool:
    return any(_skip_dir(part) for part in PurePosixPath(rel).parts[:-1])


def _in_scope(path: str, scope: list[str]) -> bool:
    return any(path == s or path.startswith(s + "/") for s in scope)


def _store(con, rel, digest, extractor_name, error, nodes, edges) -> None:
    node_rows: dict[str, tuple] = {}
    for node in nodes:
        node_rows[node.id] = (node.id, node.kind, node.name, rel,
                              int(getattr(node, "line", 0) or 0),
                              int(getattr(node, "end_line", 0) or 0))
    if rel not in node_rows:
        node_rows[rel] = (rel, "file", PurePosixPath(rel).name, rel, 0, 0)
    edge_rows = [
        (edge.src, edge.dst, edge.kind, edge.confidence, int(getattr(edge, "line", 0) or 0))
        for edge in edges
        if edge.src in node_rows
    ]
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("DELETE FROM edges WHERE src IN (SELECT id FROM nodes WHERE path = ?)", (rel,))
        con.execute("DELETE FROM nodes WHERE path = ?", (rel,))
        con.executemany("INSERT OR REPLACE INTO nodes (id, kind, name, path, line, end_line) "
                        "VALUES (?,?,?,?,?,?)", node_rows.values())
        con.executemany("INSERT INTO edges (src, dst, kind, confidence, line, resolved_dst) "
                        "VALUES (?,?,?,?,?,NULL)", edge_rows)
        con.execute("INSERT OR REPLACE INTO files (path, hash, extractor, error) VALUES (?,?,?,?)",
                    (rel, digest, extractor_name, error))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def _drop_file(con, rel: str) -> None:
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("DELETE FROM edges WHERE src IN (SELECT id FROM nodes WHERE path = ?)", (rel,))
        con.execute("DELETE FROM nodes WHERE path = ?", (rel,))
        con.execute("DELETE FROM files WHERE path = ?", (rel,))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def _index_file(con, root: Path, rel: str, stats: dict) -> bool:
    """Index one file. Returns True when the file stays indexed (unchanged or re-extracted)."""
    extractor = get_for(rel)
    if extractor is None:
        stats["skipped_no_extractor"] += 1
        if os.path.splitext(rel)[1].lower() in _BY_EXT:
            # Registered but unavailable here (e.g. tree-sitter missing): keep the rows another Python indexed.
            stats["unavailable_files"] += 1
            return True
        return False
    full = root / rel
    try:
        if full.stat().st_size > MAX_FILE_BYTES:
            stats["skipped"] += 1
            return False
        data = full.read_bytes()
    except OSError as exc:
        _store_failure(con, rel, extractor.name, f"read failed: {exc}", stats)
        return True
    if b"\x00" in data[:BINARY_PROBE_BYTES]:
        stats["skipped"] += 1
        return False
    digest = hashlib.sha256(data).hexdigest()
    row = con.execute("SELECT hash, extractor FROM files WHERE path = ?", (rel,)).fetchone()
    if row is not None and row["hash"] == digest and row["extractor"] == extractor.name:
        return True
    text = data.decode("utf-8", errors="replace")
    try:
        result = extractor.extract(rel, text)
    except Exception as exc:  # an extractor bug must not stop the whole update
        result = SimpleNamespace(nodes=[], edges=[], error=f"{type(exc).__name__}: {exc}")
    error = getattr(result, "error", None)
    nodes = list(getattr(result, "nodes", None) or [])
    edges = list(getattr(result, "edges", None) or [])
    if error:
        nodes, edges = [], []
    _store(con, rel, digest, extractor.name, error, nodes, edges)
    stats["changed"] += 1
    return True


def _store_failure(con, rel, extractor_name, message, stats) -> None:
    _store(con, rel, "", extractor_name, message, [], [])
    stats["changed"] += 1


def _module_names(path: str) -> set[str]:
    dotted = PurePosixPath(path).with_suffix("").as_posix().replace("/", ".")
    names = {dotted}
    if dotted.endswith(".__init__"):
        names.add(dotted[: -len(".__init__")])
    return names


def _indexes(con) -> tuple[dict, dict]:
    """Lookup tables keyed by (name, extractor): module keys -> file node ids, symbol names ->
    symbol node ids. The extractor is the one of the node's file, so names never cross languages."""
    module_index: dict[tuple[str, str], set[str]] = {}
    for row in con.execute(
            "SELECT n.id AS id, n.path AS path, f.extractor AS ext FROM nodes n "
            "JOIN files f ON f.path = n.path WHERE n.kind = 'file'").fetchall():
        for name in _module_names(row["path"]):
            segments = name.split(".")
            for i in range(len(segments)):
                module_index.setdefault((".".join(segments[i:]), row["ext"]), set()).add(row["id"])
    name_index: dict[tuple[str, str], set[str]] = {}
    for row in con.execute(
            "SELECT n.id AS id, n.name AS name, f.extractor AS ext FROM nodes n "
            "JOIN files f ON f.path = n.path WHERE n.kind != 'file'").fetchall():
        name_index.setdefault((row["name"], row["ext"]), set()).add(row["id"])
    return module_index, name_index


def _candidates(dst: str, ext, module_index: dict, name_index: dict) -> set[str]:
    """Same-extractor nodes an unresolved "mod:" or "sym:" name could point to."""
    if dst.startswith("mod:"):
        key = dst[len("mod:"):].lstrip(".").replace("/", ".")
        return module_index.get((key, ext), set())
    return name_index.get((dst[len("sym:"):], ext), set())


def resolve(con) -> int:
    """Set resolved_dst for "mod:" and "sym:" edges when exactly one node of the SAME extractor
    as the edge's source file matches by name. A Python name never resolves into a JavaScript
    file and the other way round.

    Ambiguous or missing names stay unresolved (resolved_dst NULL); nothing is guessed.
    Returns the number of edges that were resolved.
    """
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("UPDATE edges SET resolved_dst = NULL WHERE dst LIKE 'mod:%' OR dst LIKE 'sym:%'")
        module_index, name_index = _indexes(con)
        rows = con.execute(
            "SELECT e.rowid AS rid, e.dst AS dst, f.extractor AS ext FROM edges e "
            "JOIN nodes n ON n.id = e.src JOIN files f ON f.path = n.path "
            "WHERE e.dst LIKE 'mod:%' OR e.dst LIKE 'sym:%'").fetchall()
        updates = []
        for row in rows:
            candidates = _candidates(row["dst"], row["ext"], module_index, name_index)
            if len(candidates) == 1:
                updates.append((next(iter(candidates)), row["rid"]))
        con.executemany("UPDATE edges SET resolved_dst = ?, confidence = 'inferred' WHERE rowid = ?",
                        updates)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(updates)


def installed_paths(root) -> set[str]:
    """Relative posix paths listed under "files" in <root>/.auto-orchestrator/install-manifest.json.
    A missing, unreadable or malformed manifest excludes nothing."""
    path = Path(root) / STATE_DIRNAME / "install-manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return set()
    out = set()
    for key in files:
        if isinstance(key, str) and key.strip():
            out.add(PurePosixPath(key.strip().replace("\\", "/")).as_posix())
    return out


def update(root, paths=None) -> dict:
    """Incrementally index ``root`` (or only the given relative paths) and resolve names.
    Files listed in the install manifest (files our installer wrote into the project) are not indexed."""
    root = Path(root).resolve()
    stats = {
        "scanned": 0, "changed": 0, "removed": 0, "skipped_no_extractor": 0,
        "skipped": 0, "skipped_installed": 0, "errors": 0, "resolved": 0,
        "unavailable": {}, "unavailable_files": 0, "error": None,
    }
    if not _ORDER:
        load_default_extractors()
    if not _ORDER:
        # Nothing to index with: say so instead of reporting a silent "scanned 0".
        reasons = "; ".join(f"{m}: {w}" for m, w in sorted(_LOAD_ERRORS.items())) or "no extractor registered"
        stats["error"] = f"no code extractor could be loaded ({reasons})"
        return stats
    for extractor in _ORDER:
        ok, why = extractor.available()
        if not ok:
            stats["unavailable"][extractor.name] = why

    scope = None
    if paths:
        rels = [_rel(root, p) for p in paths]
        if any(r in ("", ".") for r in rels):
            paths = None
        else:
            scope = rels
            candidates = []
            for rel in rels:
                full = root / rel
                if full.is_dir():
                    candidates.extend(_walk(root, full))
                elif full.is_file() and not _in_skipped_dir(rel):
                    candidates.append(rel)
    if not paths:
        scope = None
        candidates = _walk(root, root)

    installed = installed_paths(root)
    if installed:
        excluded = {rel for rel in candidates if rel in installed}
        stats["skipped_installed"] = len(excluded)
        candidates = [rel for rel in candidates if rel not in excluded]

    con = _open(root, create=True)
    try:
        kept = set()
        for rel in sorted(set(candidates)):
            stats["scanned"] += 1
            if _index_file(con, root, rel, stats):
                kept.add(rel)
        stale = [r[0] for r in con.execute("SELECT path FROM files").fetchall()]
        for rel in stale:
            if rel in kept or (scope is not None and not _in_scope(rel, scope)):
                continue
            _drop_file(con, rel)
            stats["removed"] += 1
        stats["resolved"] = resolve(con)
        stats["errors"] = con.execute("SELECT COUNT(*) FROM files WHERE error IS NOT NULL").fetchone()[0]
    finally:
        con.close()
    return stats


# ---------------------------------------------------------------- helpers for queries

def _check_depth(depth) -> int:
    if not isinstance(depth, int) or isinstance(depth, bool) or depth < 1:
        raise ValueError("depth must be an integer of at least 1")
    return depth


def is_test_path(rel: str) -> bool:
    """Test files by location (tests/, test/, __tests__/) or name (test_*.py, *.test.ts, *.spec.js)."""
    parts = rel.split("/")
    if any(part in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1].lower()
    return name.startswith("test_") or name.endswith(TEST_NAME_SUFFIXES)


def _qualname(node_id: str) -> str:
    return node_id.split("::", 1)[1] if "::" in node_id else node_id


def _dependents(con, path: str) -> list[dict]:
    rows = con.execute(
        """
        SELECT DISTINCT n.path AS path, e.kind AS kind, e.confidence AS confidence
        FROM edges e JOIN nodes n ON n.id = e.src
        WHERE n.path != ? AND (
            (e.kind = 'imports' AND e.resolved_dst = ?)
            OR (e.kind = 'calls' AND e.resolved_dst IN (SELECT id FROM nodes WHERE path = ?))
        )
        ORDER BY n.path, e.kind
        """,
        (path, path, path),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- queries

def _extractor_of_node(con, node_id: str):
    row = con.execute(
        "SELECT f.extractor AS ext FROM nodes n JOIN files f ON f.path = n.path WHERE n.id = ?",
        (node_id,)).fetchone()
    return None if row is None else row["ext"]


def callers(root, name: str, depth: int = 1) -> list[dict]:
    """Symbols that call ``name`` (by name, resolved or not), up to ``depth`` levels.

    One row per calling symbol (deduplicated, cycle-safe). ``line`` is the first call site in
    that symbol, ``lines`` all of them. ``level`` 1 = direct callers, 2+ = callers of callers.

    Language-aware: when ``name`` has definitions, a caller counts only if its file has the same
    extractor as one of them; a name with no definition (external) has no restriction. A caller at
    level 2+ is only accepted from files with the same extractor as the caller it calls.
    """
    depth = _check_depth(depth)

    def fn(con):
        rows: list[dict] = []
        seen_src: set[str] = set()
        def_exts = frozenset(r["ext"] for r in con.execute(
            "SELECT f.extractor AS ext FROM nodes n JOIN files f ON f.path = n.path "
            "WHERE n.name = ? AND n.kind != 'file'", (name,)).fetchall())
        root_allowed = def_exts or None
        seen_keys = {(name, root_allowed)}
        frontier = [(name, root_allowed)]
        for level in range(1, depth + 1):
            next_frontier: list[tuple[str, frozenset | None]] = []
            by_src: dict[str, dict] = {}
            for callee, allowed in frontier:
                found = con.execute(
                    """
                    SELECT e.src AS caller, e.dst AS dst, e.line AS line, e.kind AS kind,
                           e.confidence AS confidence, e.resolved_dst AS resolved_dst,
                           n.path AS path, n.kind AS symbol_kind, n.name AS caller_name,
                           f.extractor AS extractor
                    FROM edges e JOIN nodes n ON n.id = e.src JOIN files f ON f.path = n.path
                    WHERE e.kind = 'calls' AND e.dst = ?
                    ORDER BY n.path, e.src, e.line
                    """,
                    ("sym:" + callee,),
                ).fetchall()
                for r in found:
                    if r["caller"] in seen_src:
                        continue
                    if allowed is not None and r["extractor"] not in allowed:
                        continue
                    entry = by_src.get(r["caller"])
                    if entry is None:
                        entry = by_src[r["caller"]] = {"row": dict(r), "lines": [], "callee": callee}
                    entry["lines"].append(r["line"])
            for src in sorted(by_src, key=lambda s: (by_src[s]["row"]["path"], s)):
                entry = by_src[src]
                r = entry["row"]
                seen_src.add(src)
                is_file = r["symbol_kind"] == "file"
                lines = sorted({x for x in entry["lines"] if x})
                rows.append({
                    "level": level,
                    "caller": src,
                    "symbol": None if is_file else _qualname(src),
                    "name": r["caller_name"],
                    "symbol_kind": r["symbol_kind"],
                    "path": r["path"],
                    "is_test": is_test_path(r["path"]),
                    "line": lines[0] if lines else 0,
                    "lines": lines,
                    "callee": entry["callee"],
                    "dst": r["dst"],
                    "resolved_dst": r["resolved_dst"],
                    "kind": r["kind"],
                    "confidence": r["confidence"],
                })
                if not is_file:
                    key = (r["caller_name"], frozenset({r["extractor"]}))
                    if key not in seen_keys:
                        seen_keys.add(key)
                        next_frontier.append(key)
            frontier = next_frontier
            if not frontier:
                break
        return rows

    return _query(root, fn)


def callee_of(dst: str) -> str:
    return dst[len("sym:"):] if dst.startswith("sym:") else dst


def callees(root, name: str, depth: int = 1) -> list[dict]:
    """Symbols that the symbol(s) named ``name`` call, up to ``depth`` levels.

    A call resolves to its target when the core resolved it (one candidate of the same language);
    otherwise every definition with that name in the caller's language is listed as a candidate.
    Cycle-safe.
    """
    depth = _check_depth(depth)

    def fn(con):
        rows: list[dict] = []
        roots = [r["id"] for r in con.execute(
            "SELECT id FROM nodes WHERE name = ? AND kind != 'file' ORDER BY path, line", (name,))]
        seen = set(roots)
        frontier = roots
        for level in range(1, depth + 1):
            next_ids: list[str] = []
            for src in frontier:
                calls = con.execute(
                    """
                    SELECT dst, resolved_dst, MIN(line) AS line, confidence
                    FROM edges WHERE src = ? AND kind = 'calls'
                    GROUP BY dst ORDER BY line, dst
                    """,
                    (src,),
                ).fetchall()
                src_ext = _extractor_of_node(con, src)
                for c in calls:
                    callee = callee_of(c["dst"])
                    if c["resolved_dst"]:
                        targets = [c["resolved_dst"]]
                    elif src_ext is None:
                        targets = []
                    else:
                        targets = [r["id"] for r in con.execute(
                            "SELECT n.id AS id FROM nodes n JOIN files f ON f.path = n.path "
                            "WHERE n.name = ? AND n.kind != 'file' AND f.extractor = ? "
                            "ORDER BY n.path, n.line", (callee, src_ext))]
                    if not targets:
                        rows.append({"level": level, "caller": src, "symbol": _qualname(src),
                                     "callee": callee, "target": None, "target_file": None,
                                     "target_line": 0, "candidates": 0, "line": c["line"],
                                     "dst": c["dst"], "kind": "calls", "confidence": c["confidence"],
                                     "is_test": False})
                        continue
                    for target in targets:
                        info = con.execute(
                            "SELECT path, line FROM nodes WHERE id = ?", (target,)).fetchone()
                        target_file = info["path"] if info else None
                        rows.append({"level": level, "caller": src, "symbol": _qualname(src),
                                     "callee": callee, "target": target, "target_file": target_file,
                                     "target_line": info["line"] if info else 0,
                                     "candidates": len(targets), "line": c["line"],
                                     "dst": c["dst"], "kind": "calls", "confidence": c["confidence"],
                                     "is_test": bool(target_file) and is_test_path(target_file)})
                        if target not in seen:
                            seen.add(target)
                            next_ids.append(target)
            frontier = next_ids
            if not frontier:
                break
        return rows

    return _query(root, fn)


def dependents(root, path) -> list[dict]:
    """Files that import or call into ``path`` (one level), with edge kind and confidence."""
    target = Path(path).as_posix()
    return _query(root, lambda con: _dependents(con, target))


def impact(root, path, depth: int = 3) -> list[dict]:
    """Transitive file dependents of ``path`` up to ``depth`` levels (BFS): rows {path, depth, via}."""
    start = Path(path).as_posix()

    def fn(con):
        seen = {start: 0}
        out = []
        queue = deque([start])
        while queue:
            current = queue.popleft()
            level = seen[current]
            if level >= depth:
                continue
            for dep in _dependents(con, current):
                if dep["path"] in seen:
                    continue
                seen[dep["path"]] = level + 1
                out.append({"path": dep["path"], "depth": level + 1, "via": current})
                queue.append(dep["path"])
        return out
    return _query(root, fn)


def find(root, name: str) -> list[dict]:
    """Definitions named ``name`` (short name or qualified name such as Class.method)."""
    def fn(con):
        rows = con.execute(
            """
            SELECT id, kind, name, path, line, end_line FROM nodes
            WHERE kind != 'file' AND (name = ? OR substr(id, instr(id, '::') + 2) = ?)
            ORDER BY path, line
            """,
            (name, name),
        ).fetchall()
        return [{"name": r["name"], "symbol": _qualname(r["id"]), "kind": r["kind"],
                 "path": r["path"], "line": r["line"], "end_line": r["end_line"],
                 "is_test": is_test_path(r["path"]), "id": r["id"]} for r in rows]
    return _query(root, fn)


def symbol_impact(root, name: str, depth: int = 3) -> dict:
    """Symbol-level transitive dependents of ``name``, split into direct / indirect and
    production / test files. Built on callers()."""
    depth = _check_depth(depth)
    rows = callers(root, name, depth)
    direct = [r for r in rows if r["level"] == 1]
    indirect = [r for r in rows if r["level"] > 1]
    return {
        "target": name,
        "depth": depth,
        "definitions": find(root, name),
        "direct": direct,
        "indirect": indirect,
        "direct_files": sorted({r["path"] for r in direct}),
        "indirect_files": sorted({r["path"] for r in indirect}),
        "production_files": sorted({r["path"] for r in rows if not r["is_test"]}),
        "test_files": sorted({r["path"] for r in rows if r["is_test"]}),
    }


def is_indexed_path(root, path) -> bool:
    target = Path(path).as_posix()
    return _query(root, lambda con: con.execute(
        "SELECT 1 FROM files WHERE path = ?", (target,)).fetchone() is not None)


def impact_target(root, target: str, depth: int = 3) -> tuple[str, object]:
    """CLI dispatch for ``impact``: ("path", rows) when ``target`` is an indexed file,
    otherwise ("symbol", symbol_impact(...))."""
    if is_indexed_path(root, target):
        return "path", impact(root, target, depth)
    return "symbol", symbol_impact(root, target, depth)


def _classify_unresolved(con) -> tuple[int, int]:
    """(external, ambiguous) counts of the unresolved "mod:"/"sym:" edges. An edge is ambiguous when
    two or more nodes of its source file's extractor match its name, external when none does
    (builtins, libraries). After resolve() no single-candidate edge is left unresolved."""
    module_index, name_index = _indexes(con)
    groups = con.execute(
        "SELECT e.dst AS dst, f.extractor AS ext, COUNT(*) AS cnt FROM edges e "
        "LEFT JOIN nodes n ON n.id = e.src LEFT JOIN files f ON f.path = n.path "
        "WHERE e.resolved_dst IS NULL AND (e.dst LIKE 'mod:%' OR e.dst LIKE 'sym:%') "
        "GROUP BY e.dst, f.extractor").fetchall()
    external = ambiguous = 0
    for g in groups:
        if len(_candidates(g["dst"], g["ext"], module_index, name_index)) >= 2:
            ambiguous += g["cnt"]
        else:
            external += g["cnt"]
    return external, ambiguous


def summary(root) -> dict:
    """Counts of files, nodes and edges, by kind and by confidence."""
    def fn(con):
        def count(sql):
            return con.execute(sql).fetchone()[0]

        def grouped(sql):
            return {r[0]: r[1] for r in con.execute(sql).fetchall()}

        external, ambiguous = _classify_unresolved(con)
        return {
            "files": count("SELECT COUNT(*) FROM files"),
            "nodes": count("SELECT COUNT(*) FROM nodes"),
            "edges": count("SELECT COUNT(*) FROM edges"),
            "files_with_errors": count("SELECT COUNT(*) FROM files WHERE error IS NOT NULL"),
            "unresolved_edges": count(
                "SELECT COUNT(*) FROM edges WHERE resolved_dst IS NULL "
                "AND (dst LIKE 'mod:%' OR dst LIKE 'sym:%')"),
            "external_edges": external,
            "ambiguous_edges": ambiguous,
            "nodes_by_kind": grouped("SELECT kind, COUNT(*) FROM nodes GROUP BY kind ORDER BY kind"),
            "edges_by_kind": grouped("SELECT kind, COUNT(*) FROM edges GROUP BY kind ORDER BY kind"),
            "edges_by_confidence": grouped(
                "SELECT confidence, COUNT(*) FROM edges GROUP BY confidence ORDER BY confidence"),
            "files_by_extractor": grouped(
                "SELECT COALESCE(extractor, ''), COUNT(*) FROM files GROUP BY extractor ORDER BY 1"),
        }
    return _query(root, fn)


def file_symbols(root, path) -> list[dict]:
    target = Path(path).as_posix()

    def fn(con):
        rows = con.execute(
            "SELECT id, kind, name, line FROM nodes WHERE path = ? AND kind != 'file' "
            "ORDER BY line, id",
            (target,),
        ).fetchall()
        return [dict(r) for r in rows]
    return _query(root, fn)


def node_edges(root, node_id: str) -> list[dict]:
    """Raw outgoing edges (calls and imports) of one node id, with confidence and line.
    This is the former ``callees(root, node_id)``; ``callees`` now takes a symbol name."""
    def fn(con):
        rows = con.execute(
            """
            SELECT e.src AS src, e.dst AS dst, e.resolved_dst AS resolved_dst, e.line AS line,
                   e.kind AS kind, e.confidence AS confidence
            FROM edges e WHERE e.src = ? AND e.kind != 'defines'
            ORDER BY e.kind, e.dst
            """,
            (node_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    return _query(root, fn)


# ---------------------------------------------------------------- grep (no graph needed)

def _is_secret_name(name: str) -> bool:
    lower = name.lower()
    stem = lower.split(".")[0]
    return lower.startswith(".env") or lower == "auth.json" or stem in {"credentials", "secrets"}


def _enclosing_symbol(extractor, rel: str, text: str, line: int) -> str | None:
    """Innermost class/function/method containing ``line``, parsed in memory (nothing stored)."""
    if extractor is None:
        return None
    try:
        result = extractor.extract(rel, text)
    except Exception:
        return None
    best = None
    for node in getattr(result, "nodes", None) or []:
        if node.kind == "file" or not node.line:
            continue
        end = node.end_line or node.line
        if node.line <= line <= end and (best is None or node.line >= best.line):
            best = node
    return _qualname(best.id) if best is not None else None


def search_text(root, pattern: str, regex: bool = False, lang: str | None = None,
                limit: int = 50, include_tests: bool = True) -> dict:
    """Text search over project files (same skip rules as update). Needs no graph.db and never
    creates one. Each match reports its enclosing symbol, parsed in memory from the matched file."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise ValueError(f"root is not a directory: {root}")
    if not pattern:
        raise ValueError("pattern must not be empty")
    if lang is not None and lang not in LANG_CHOICES:
        raise ValueError(f"lang must be one of {', '.join(LANG_CHOICES)}")
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be an integer of at least 1")
    if regex:
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from None

        def matches_line(line: str) -> bool:
            return compiled.search(line) is not None
    else:
        def matches_line(line: str) -> bool:
            return pattern in line

    suffixes = LANG_SUFFIXES[lang] if lang else None
    matches: list[dict] = []
    total = 0
    for rel in _walk(root_path, root_path):
        name = PurePosixPath(rel).name
        if _in_skipped_dir(rel) or _is_secret_name(name):
            continue
        if suffixes is not None and not name.lower().endswith(suffixes):
            continue
        is_test = is_test_path(rel)
        if not include_tests and is_test:
            continue
        full = root_path / rel
        try:
            if full.stat().st_size > MAX_FILE_BYTES:
                continue
            data = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:BINARY_PROBE_BYTES]:
            continue
        text = data.decode("utf-8", errors="replace")
        hits = [(number, line.rstrip("\r")) for number, line
                in enumerate(text.split("\n"), 1)
                if matches_line(line.rstrip("\r"))]
        if not hits:
            continue
        total += len(hits)
        if len(matches) >= limit:
            continue
        extractor = get_for(rel)
        for number, line in hits:
            if len(matches) >= limit:
                break
            matches.append({"file": rel, "line": number, "text": line.strip()[:MAX_TEXT_CHARS],
                            "symbol": _enclosing_symbol(extractor, rel, text, number),
                            "is_test": is_test})
    return {"pattern": pattern, "matches": matches, "total": total,
            "truncated": total > len(matches)}


# ---------------------------------------------------------------- advise (no graph needed)

_GRAPH_CUES = re.compile(
    r"çağıran|çağır|caller|callee|who calls|kim.{0,30}çağır|etkile|impact|"
    r"what breaks|kırıl|zincir|chain|bağımlı|dependenc|depends on|refactor|"
    r"imza|signature|"
    # change / remove impact (Turkish conditionals, English "what happens if I change X")
    r"değiştirirs(?:em|en|e|ek)|silersem|silersek|kaldırırs(?:am|an|a|ak)|"
    r"yeniden adlandırırs|ne bozul|neler bozul|"
    r"what happens if (?:i|we) (?:change|remove|delete|rename)|"
    # who uses it (Turkish kullanan/kullanıyor, English "who uses")
    r"kim(?:ler)? (?:bunu |onu |şunu )?kullan|nerelerde kullan|nerede kullan|who uses")
_GREP_CUES = re.compile(
    r"\berror|\bexception|traceback|stack ?trace|\blog|\bmesaj|\bmessage|"
    r"\bhata|\buyar|\bwarning|\bnerede|\bnereden|geçiyor|\bstatus|\bhttp|"
    r"\b[45]\d\d\b|durum kodu|where does")
_QUOTE_RE = re.compile(r"[\"'“”‘’`][^\"'“”‘’`\n]{3,}[\"'“”‘’`]")


def _fold(text: str) -> str:
    """Lower-case, dropping the combining dot that Python adds to "İ" ("DEĞİŞTİRİRSEM" becomes
    "değiştirirsem"). Dotless "ı" is kept: cues such as "çağıran" contain it."""
    return text.lower().replace("\u0307", "")


def advise(question: str) -> dict:
    """Pick grep or graph for a question: {"tool": "grep"|"graph", "reason": str}.

    Error, log, traceback, quoted text, HTTP status (hata, log, mesaj) -> grep.
    Callers, callees, impact, chains, refactor, signature (çağıran, etkile, zincir, imza) -> graph.
    Both -> graph. Neither -> grep.
    """
    raw = str(question or "")
    folded = _fold(raw)
    graph_hits = sorted({m.group(0) for m in _GRAPH_CUES.finditer(folded)})
    grep_hits = sorted({m.group(0).strip() for m in _GREP_CUES.finditer(folded)})
    if _QUOTE_RE.search(raw):
        grep_hits.append("quoted text")
    if graph_hits:
        reason = ("asks about callers, callees, impact or chains: " + ", ".join(graph_hits))
        if grep_hits:
            reason += ("; also has text cues (" + ", ".join(grep_hits)
                       + "), graph wins when both match")
        return {"tool": "graph", "reason": reason}
    if grep_hits:
        return {"tool": "grep", "reason": "error, log or exact text cues: " + ", ".join(grep_hits)}
    return {"tool": "grep", "reason": "no caller or impact cues found; exact text search is the default"}


# ---------------------------------------------------------------- consent

def home_dir() -> Path:
    override = os.environ.get("AUTO_ORCHESTRATOR_HOME")
    return Path(override) if override else Path.home()


def global_consent_path() -> Path:
    return home_dir() / STATE_DIRNAME / "graph-consent.json"


def project_consent_path(root) -> Path:
    return Path(root) / STATE_DIRNAME / "graph" / "consent.json"


def _read_choice(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    choice = data.get("choice") if isinstance(data, dict) else None
    return choice if choice in CONSENT_CHOICES else None


def consent_status(root) -> str:
    """"project" | "all" | "never" | "unset". The project file wins; "all" also applies globally."""
    project = _read_choice(project_consent_path(root))
    if project is not None:
        return project
    if _read_choice(global_consent_path()) == "all":
        return "all"
    return "unset"


def set_consent(root, choice: str) -> str:
    if choice not in CONSENT_CHOICES:
        raise ValueError(f"choice must be one of {', '.join(CONSENT_CHOICES)}")
    stamp = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    _write_json(project_consent_path(root), {"choice": choice, "updated": stamp})
    if choice == "all":
        _write_json(global_consent_path(), {"choice": "all", "updated": stamp})
    return consent_status(root)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- CLI

def _print_rows(rows: list[dict], fields: tuple[str, ...]) -> None:
    if not rows:
        print("(no results)")
        return
    for row in rows:
        print("  ".join(str(row.get(f)) for f in fields))


def _symbol_label(symbol) -> str:
    return symbol if symbol else "(module level)"


def _emit(args, data, text_fn) -> None:
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        text_fn()


def _fail(args, message: str) -> int:
    if getattr(args, "json", False):
        print(json.dumps({"error": message}, indent=2, ensure_ascii=False))
    else:
        print(message, file=sys.stderr)
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code_graph", description="Code graph and code navigation.")
    parser.add_argument("--root", default=".", help="project root (default: current directory)")
    parser.add_argument("--json", action="store_true", help="machine-readable output (also accepted after the command)")
    # The same --json after the command. SUPPRESS keeps the subparser from overwriting a --json
    # given before the command.
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("update", parents=[json_parent], help="index changed files and resolve names")
    p.add_argument("--paths", nargs="*", default=None, help="only these relative paths")
    p.add_argument("--if-consented", action="store_true",
                   help="build nothing unless consent is project or all (for hooks and agents)")

    sub.add_parser("status", parents=[json_parent], help="counts of files, nodes and edges")

    p = sub.add_parser("grep", parents=[json_parent], help="text search with the enclosing symbol (no graph needed)")
    p.add_argument("pattern")
    p.add_argument("--regex", action="store_true", help="PATTERN is a regular expression")
    p.add_argument("--lang", choices=LANG_CHOICES, default=None)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--no-tests", action="store_true", help="skip test files")

    p = sub.add_parser("callers", parents=[json_parent], help="symbols that call NAME (transitive with --depth)")
    p.add_argument("name")
    p.add_argument("--depth", type=int, default=1)

    p = sub.add_parser("callees", parents=[json_parent], help="symbols that NAME calls (transitive with --depth)")
    p.add_argument("name")
    p.add_argument("--depth", type=int, default=1)

    p = sub.add_parser("impact", parents=[json_parent],
                       help="transitive dependents of a file PATH, or of a symbol NAME")
    p.add_argument("target", help="a file path (file-level) or a symbol name (symbol-level)")
    p.add_argument("--depth", type=int, default=3)

    p = sub.add_parser("find", parents=[json_parent], help="definitions of NAME with file and line")
    p.add_argument("name")

    p = sub.add_parser("symbols", parents=[json_parent], help="symbols defined in PATH")
    p.add_argument("path")

    p = sub.add_parser("advise", parents=[json_parent], help="say whether grep or the graph fits a question")
    p.add_argument("question")

    p = sub.add_parser("consent", parents=[json_parent], help="graph consent: status or set")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="print unset, project, all or never (default)")
    group.add_argument("--set", dest="choice", choices=CONSENT_CHOICES, default=None)

    p = sub.add_parser("install-hook", parents=[json_parent],
                       help="install the post-commit/post-merge git hook (needs consent)")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    p = sub.add_parser("uninstall-hook", parents=[json_parent], help="remove the graph git hook")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    sub.add_parser("hook-status", parents=[json_parent], help="state of the graph git hook")
    return parser


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    load_default_extractors()

    parser = _build_parser()
    args = parser.parse_args(argv)
    args.json = bool(getattr(args, "json", False))
    root = Path(args.root).resolve()

    try:
        return _dispatch(args, root)
    except GraphMissing as exc:
        return _fail(args, f"{exc}. Build it after consent: python tools/code_graph.py --root {root} update "
                           f"(check first with: consent --status)")
    except GraphStale as exc:
        return _fail(args, f"{exc}. Rebuild it: python tools/code_graph.py --root {root} update")
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2


def _hook_command(args, root: Path) -> int:
    """install-hook, uninstall-hook and hook-status: thin wrappers over tools/graph_hook.py."""
    module, why = _import_bundled("graph_hook")
    if module is None:
        return _fail(args, f"git hook module tools/graph_hook.py is not available: {why}")
    hook_error = getattr(module, "HookError", ValueError)
    try:
        if args.cmd == "install-hook":
            status = consent_status(root)
            if status in ("unset", "never"):
                return _fail(args, f"refusing to install the git hook: graph consent is {status}. "
                                   "Ask the human first (consent --status); consent --set project records a yes.")
            data = module.install(root, dry_run=args.dry_run)
        elif args.cmd == "uninstall-hook":
            data = module.uninstall(root, dry_run=args.dry_run)
        else:
            data = module.status(root)
    except hook_error as exc:
        return _fail(args, str(exc))

    def text():
        hooks = data.get("hooks") or []
        if not hooks:
            print("(no hooks)")
        for h in hooks:
            print(f"{h['name']}  {h['state']}  {h['path']}")
            if h.get("warning"):
                print(f"  warning: {h['warning']}")
    _emit(args, data, text)
    return 0


def _dispatch(args, root: Path) -> int:
    if args.cmd in ("install-hook", "uninstall-hook", "hook-status"):
        return _hook_command(args, root)

    if args.cmd == "update":
        if args.if_consented:
            status = consent_status(root)
            if status in ("unset", "never"):
                data = {"skipped": f"consent {status}"}
                _emit(args, data, lambda: print(
                    f"skipped: graph consent is {status}, no graph built "
                    "(ask the human; consent --set project records a yes)"))
                return 0
        stats = update(root, args.paths or None)
        if stats["error"]:
            return _fail(args, stats["error"])

        def text():
            print(f"scanned {stats['scanned']}, changed {stats['changed']}, removed {stats['removed']}, "
                  f"skipped {stats['skipped']} (no extractor: {stats['skipped_no_extractor']}), "
                  f"errors {stats['errors']}, resolved {stats['resolved']} edges")
            if stats["skipped_installed"]:
                print(f"skipped {stats['skipped_installed']} files installed by auto-orchestrator "
                      "(listed in .auto-orchestrator/install-manifest.json)")
            for name, why in sorted(stats["unavailable"].items()):
                print(f"unavailable extractor {name}: {why}")
            if stats["unavailable_files"]:
                print(f"kept the last indexed data of {stats['unavailable_files']} file(s) "
                      "(files never indexed have none); they are not refreshed until the extractor is available")
        _emit(args, stats, text)
        return 0

    if args.cmd == "status":
        data = summary(root)

        def text():
            print(f"files {data['files']}, nodes {data['nodes']}, edges {data['edges']}, "
                  f"unresolved {data['unresolved_edges']} (external {data['external_edges']}, "
                  f"ambiguous {data['ambiguous_edges']}), with errors {data['files_with_errors']}")
            print("edges by confidence: " + json.dumps(data["edges_by_confidence"]))
        _emit(args, data, text)
        return 0

    if args.cmd == "grep":
        data = search_text(root, args.pattern, regex=args.regex, lang=args.lang,
                           limit=args.limit, include_tests=not args.no_tests)

        def text():
            if not data["matches"]:
                print("(no matches)")
            for m in data["matches"]:
                tag = " [test]" if m["is_test"] else ""
                print(f"{m['file']}:{m['line']}  {_symbol_label(m['symbol'])}{tag}: {m['text']}")
            if data["truncated"]:
                print(f"(showing {len(data['matches'])} of {data['total']} matches; raise --limit)")
        _emit(args, data, text)
        return 0

    if args.cmd in ("callers", "callees"):
        depth = _check_depth(args.depth)
        rows = callers(root, args.name, depth) if args.cmd == "callers" else callees(root, args.name, depth)

        def text():
            if not rows:
                print("(no results)")
            for r in rows:
                tag = "test" if r["is_test"] else "prod"
                if args.cmd == "callers":
                    print(f"L{r['level']}  {r['path']}:{r['line']}  {_symbol_label(r['symbol'])}  [{tag}]")
                else:
                    target = r["target"] or f"unresolved, {r['candidates']} candidates"
                    print(f"L{r['level']}  line {r['line']}  {_symbol_label(r['symbol'])} -> "
                          f"{r['callee']}  ({target})  [{tag}]")
        _emit(args, rows, text)
        return 0

    if args.cmd == "impact":
        kind, data = impact_target(root, args.target, depth=_check_depth(args.depth))
        if kind == "path":
            def text():
                _print_rows(data, ("depth", "path", "via"))
            _emit(args, {"kind": "path", "target": args.target, "rows": data}, text)
            return 0

        def text():
            if not data["definitions"] and not data["direct"] and not data["indirect"]:
                print(f"no file or symbol named {args.target!r} in the graph")
                return
            for label, rows in (("direct", data["direct"]), ("indirect", data["indirect"])):
                print(f"{label} ({len(rows)}):")
                for r in rows:
                    tag = "test" if r["is_test"] else "prod"
                    print(f"  L{r['level']}  {r['path']}:{r['line']}  {_symbol_label(r['symbol'])}  [{tag}]")
            print(f"production files: {', '.join(data['production_files']) or '-'}")
            print(f"test files: {', '.join(data['test_files']) or '-'}")
        _emit(args, {"kind": "symbol", **data}, text)
        return 0

    if args.cmd == "find":
        rows = find(root, args.name)

        def text():
            if not rows:
                print("(no results)")
            for r in rows:
                tag = " [test]" if r["is_test"] else ""
                print(f"{r['path']}:{r['line']}  {r['kind']}  {r['symbol']}{tag}")
        _emit(args, rows, text)
        return 0

    if args.cmd == "symbols":
        rows = file_symbols(root, args.path)
        _emit(args, rows, lambda: _print_rows(rows, ("line", "kind", "name", "id")))
        return 0

    if args.cmd == "advise":
        data = advise(args.question)
        _emit(args, data, lambda: print(f"tool: {data['tool']}\nreason: {data['reason']}"))
        return 0

    if args.cmd == "consent":
        if args.choice:
            status = set_consent(root, args.choice)
            data = {"status": status, "set": args.choice}
        else:
            data = {"status": consent_status(root)}
        data["project_file"] = str(project_consent_path(root))
        data["global_file"] = str(global_consent_path())
        _emit(args, data, lambda: print(data["status"]))
        return 0

    raise ValueError(f"unknown command {args.cmd}")


if __name__ == "__main__":
    sys.exit(main())
