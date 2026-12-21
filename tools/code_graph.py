#!/usr/bin/env python3
"""Code graph core: extractor registry, incremental SQLite store, name resolution, queries, CLI.

The core never parses code itself. Languages are supported by extractors (the contract is in
tools/graph_types.py) that call ``register``. The store is a derived cache at
``<root>/.auto-orchestrator/graph/graph.db``; it can be deleted and rebuilt from the sources.

Stdlib only. Paths are stored as posix paths relative to the project root.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import sqlite3
import sys
from collections import deque
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

SCHEMA_VERSION = "1"
STATE_DIRNAME = ".auto-orchestrator"
MAX_FILE_BYTES = 1024 * 1024
BINARY_PROBE_BYTES = 8192
SKIP_DIRS = frozenset({
    ".git", "node_modules", ".auto-orchestrator", ".vault", "__pycache__",
    "venv", ".venv", "dist", "build",
})
DEFAULT_EXTRACTOR_MODULES = ("graph_python", "graph_treesitter")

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
    line INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS edges (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    kind TEXT NOT NULL,
    confidence TEXT NOT NULL,
    resolved_dst TEXT
);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS idx_edges_resolved ON edges(resolved_dst);
CREATE INDEX IF NOT EXISTS idx_nodes_name ON nodes(name);
CREATE INDEX IF NOT EXISTS idx_nodes_path ON nodes(path);
"""

# ---------------------------------------------------------------- registry

_BY_EXT: dict[str, object] = {}
_ORDER: list[object] = []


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
    _BY_EXT.clear()
    _ORDER.clear()


def get_for(path) -> object | None:
    """The registered extractor for ``path``'s extension if it is available, else None."""
    extractor = _BY_EXT.get(os.path.splitext(str(path))[1].lower())
    if extractor is None:
        return None
    ok, _why = extractor.available()
    return extractor if ok else None


def load_default_extractors() -> None:
    """Register the bundled extractor modules if they exist (optional, never an error)."""
    for mod_name in DEFAULT_EXTRACTOR_MODULES:
        try:
            module = importlib.import_module(mod_name)
        except ImportError:
            continue
        register_all = getattr(module, "register_all", None)
        if callable(register_all):
            register_all(register)


# ---------------------------------------------------------------- store

def db_path(root) -> Path:
    return Path(root) / STATE_DIRNAME / "graph" / "graph.db"


def _open(root) -> sqlite3.Connection:
    path = db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        con.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    elif row[0] != SCHEMA_VERSION:
        # The graph is a cache: a different schema is rebuilt from the sources.
        con.close()
        path.unlink()
        return _open(root)
    return con


def _query(root, fn):
    con = _open(root)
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
        node_rows[node.id] = (node.id, node.kind, node.name, rel, int(getattr(node, "line", 0) or 0))
    if rel not in node_rows:
        node_rows[rel] = (rel, "file", PurePosixPath(rel).name, rel, 0)
    edge_rows = [
        (edge.src, edge.dst, edge.kind, edge.confidence)
        for edge in edges
        if edge.src in node_rows
    ]
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("DELETE FROM edges WHERE src IN (SELECT id FROM nodes WHERE path = ?)", (rel,))
        con.execute("DELETE FROM nodes WHERE path = ?", (rel,))
        con.executemany("INSERT OR REPLACE INTO nodes (id, kind, name, path, line) VALUES (?,?,?,?,?)",
                        node_rows.values())
        con.executemany("INSERT INTO edges (src, dst, kind, confidence, resolved_dst) VALUES (?,?,?,?,NULL)",
                        edge_rows)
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


def resolve(con) -> int:
    """Set resolved_dst for "mod:" and "sym:" edges when exactly one node matches by name.

    Ambiguous or missing names stay unresolved (resolved_dst NULL); nothing is guessed.
    Returns the number of edges that were resolved.
    """
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("UPDATE edges SET resolved_dst = NULL WHERE dst LIKE 'mod:%' OR dst LIKE 'sym:%'")
        module_index: dict[str, set[str]] = {}
        for row in con.execute("SELECT id, path FROM nodes WHERE kind = 'file'").fetchall():
            for name in _module_names(row["path"]):
                segments = name.split(".")
                for i in range(len(segments)):
                    module_index.setdefault(".".join(segments[i:]), set()).add(row["id"])
        name_index: dict[str, set[str]] = {}
        for row in con.execute("SELECT id, name FROM nodes WHERE kind != 'file'").fetchall():
            name_index.setdefault(row["name"], set()).add(row["id"])

        resolved = 0
        dsts = [r[0] for r in con.execute(
            "SELECT DISTINCT dst FROM edges WHERE dst LIKE 'mod:%' OR dst LIKE 'sym:%'").fetchall()]
        for dst in dsts:
            if dst.startswith("mod:"):
                key = dst[len("mod:"):].lstrip(".").replace("/", ".")
                candidates = module_index.get(key, set())
            else:
                candidates = name_index.get(dst[len("sym:"):], set())
            if len(candidates) != 1:
                continue
            target = next(iter(candidates))
            cur = con.execute("UPDATE edges SET resolved_dst = ?, confidence = 'inferred' WHERE dst = ?",
                              (target, dst))
            resolved += cur.rowcount
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return resolved


def update(root, paths=None) -> dict:
    """Incrementally index ``root`` (or only the given relative paths) and resolve names."""
    root = Path(root).resolve()
    stats = {
        "scanned": 0, "changed": 0, "removed": 0, "skipped_no_extractor": 0,
        "skipped": 0, "errors": 0, "resolved": 0, "unavailable": {},
    }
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

    con = _open(root)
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


# ---------------------------------------------------------------- queries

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


def callers(root, name: str) -> list[dict]:
    """Every call edge whose callee is named ``name`` (resolved or not), with confidence."""
    def fn(con):
        rows = con.execute(
            """
            SELECT e.src AS caller, n.path AS path, e.dst AS dst, e.resolved_dst AS resolved_dst,
                   e.kind AS kind, e.confidence AS confidence
            FROM edges e JOIN nodes n ON n.id = e.src
            WHERE e.kind = 'calls' AND e.dst = ?
            ORDER BY n.path, e.src
            """,
            ("sym:" + name,),
        ).fetchall()
        return [dict(r) for r in rows]
    return _query(root, fn)


def callees(root, node_id: str) -> list[dict]:
    """Outgoing edges (calls and imports) of a node or file, with confidence."""
    def fn(con):
        rows = con.execute(
            """
            SELECT e.src AS src, e.dst AS dst, e.resolved_dst AS resolved_dst,
                   e.kind AS kind, e.confidence AS confidence
            FROM edges e WHERE e.src = ? AND e.kind != 'defines'
            ORDER BY e.kind, e.dst
            """,
            (node_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    return _query(root, fn)


def dependents(root, path) -> list[dict]:
    """Files that import or call into ``path`` (one level), with edge kind and confidence."""
    target = Path(path).as_posix()
    return _query(root, lambda con: _dependents(con, target))


def impact(root, path, depth: int = 3) -> list[dict]:
    """Transitive dependents of ``path`` up to ``depth`` levels (BFS): rows {path, depth, via}."""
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


def summary(root) -> dict:
    """Counts of files, nodes and edges, by kind and by confidence."""
    def fn(con):
        def count(sql):
            return con.execute(sql).fetchone()[0]

        def grouped(sql):
            return {r[0]: r[1] for r in con.execute(sql).fetchall()}

        return {
            "files": count("SELECT COUNT(*) FROM files"),
            "nodes": count("SELECT COUNT(*) FROM nodes"),
            "edges": count("SELECT COUNT(*) FROM edges"),
            "files_with_errors": count("SELECT COUNT(*) FROM files WHERE error IS NOT NULL"),
            "unresolved_edges": count(
                "SELECT COUNT(*) FROM edges WHERE resolved_dst IS NULL "
                "AND (dst LIKE 'mod:%' OR dst LIKE 'sym:%')"),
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


# ---------------------------------------------------------------- CLI

def _print_rows(rows: list[dict], fields: tuple[str, ...]) -> None:
    if not rows:
        print("(no results)")
        return
    for row in rows:
        print("  ".join(str(row.get(f)) for f in fields))


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    load_default_extractors()

    parser = argparse.ArgumentParser(prog="code_graph", description="Incremental code graph of a project.")
    parser.add_argument("--root", default=".", help="project root (default: current directory)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("update", help="index changed files and resolve names")
    p.add_argument("--paths", nargs="*", default=None, help="only these relative paths")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("status", help="counts of files, nodes and edges")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("callers", help="call edges that target NAME")
    p.add_argument("name")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("impact", help="transitive dependents of PATH")
    p.add_argument("path")
    p.add_argument("--depth", type=int, default=3)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("symbols", help="symbols defined in PATH")
    p.add_argument("path")
    p.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    if args.cmd == "update":
        stats = update(root, args.paths or None)
        if args.json:
            print(json.dumps(stats, indent=2))
        else:
            print(f"scanned {stats['scanned']}, changed {stats['changed']}, removed {stats['removed']}, "
                  f"skipped {stats['skipped']} (no extractor: {stats['skipped_no_extractor']}), "
                  f"errors {stats['errors']}, resolved {stats['resolved']} edges")
            for name, why in sorted(stats["unavailable"].items()):
                print(f"unavailable extractor {name}: {why}")
        return 0

    if args.cmd == "status":
        data = summary(root)
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(f"files {data['files']}, nodes {data['nodes']}, edges {data['edges']}, "
                  f"unresolved {data['unresolved_edges']}, with errors {data['files_with_errors']}")
            print("edges by confidence: " + json.dumps(data["edges_by_confidence"]))
        return 0

    if args.cmd == "callers":
        rows = callers(root, args.name)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            _print_rows(rows, ("path", "caller", "confidence", "resolved_dst"))
        return 0

    if args.cmd == "impact":
        rows = impact(root, args.path, depth=args.depth)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            _print_rows(rows, ("depth", "path", "via"))
        return 0

    if args.cmd == "symbols":
        rows = file_symbols(root, args.path)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            _print_rows(rows, ("line", "kind", "name", "id"))
        return 0

    parser.error(f"unknown command {args.cmd}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
