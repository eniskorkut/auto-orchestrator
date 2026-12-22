#!/usr/bin/env python3
"""Per-project Obsidian vault: decisions, tasks and an agent inbox.

Markdown files under ``<root>/.vault`` are the source of truth. The SQLite
index at ``<root>/.auto-orchestrator/vault-index.sqlite3`` is a disposable
search cache that ``rebuild_index`` reproduces from the Markdown files.
``MEMORY.md`` is a short generated index (hard capped) that agents read first;
details are fetched on demand with ``search`` / ``get_note``.

Stdlib only. Paths use pathlib. Every write is atomic (tmp file in the same
directory + ``os.replace``) and UTF-8 with ``\\n`` line endings.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
from collections import deque
from pathlib import Path

VAULT_DIRNAME = ".vault"
STATE_DIRNAME = ".auto-orchestrator"
INDEX_FILENAME = "vault-index.sqlite3"
MEMORY_FILENAME = "MEMORY.md"
MEMORY_MAX_LINES = 200
MEMORY_MAX_BYTES = 8192
MEMORY_FOOTER_RESERVE_BYTES = 64
INBOX_MAX_BYTES = 64 * 1024
LOG_MAX_CHARS = 2000

KINDS = ("decision", "task")
INBOX_KINDS = ("decision", "task", "note")
DECISION_STATUSES = ("proposed", "accepted", "rejected", "deprecated", "superseded")
TASK_STATUSES = ("todo", "doing", "blocked", "done")
OPEN_TASK_ORDER = ("doing", "blocked", "todo")
PLATFORMS = ("codex", "opencode", "claude", "antigravity", "cursor")
# ProjectMemory decision status -> ADR status used by sync_from_ledger.
LEDGER_STATUS_MAP = {
    "confirmed": "accepted",
    "code_derived": "proposed",
    "unresolved": "proposed",
    "rejected": "rejected",
    "superseded": "superseded",
    "invalidated": "deprecated",
}
LEDGER_STATUSES = tuple(LEDGER_STATUS_MAP)

DIR_FOR = {"decision": "decisions", "task": "tasks"}
PREFIX_FOR = {"decision": "ADR", "task": "T"}
DECISION_ORDER = (
    "type", "id", "title", "project", "status", "supersedes", "superseded_by",
    "depends_on", "related", "date", "deciders", "source_task", "ledger_id", "ledger_status",
    "confidence", "agent", "session_id", "created", "updated",
)
TASK_ORDER = (
    "type", "id", "title", "project", "status", "platform", "role", "model",
    "effort", "session_id", "branch", "decisions", "created", "updated",
)
INBOX_ORDER = (
    "type", "proposed_kind", "target", "title", "agent", "platform",
    "session_id", "created",
)
DECISION_FIELDS = frozenset(DECISION_ORDER) - {"type", "id", "created", "updated"}
TASK_FIELDS = frozenset(TASK_ORDER) - {"type", "id", "created", "updated"}
INBOX_FIELDS = frozenset({"proposed_kind", "target", "title", "agent", "platform", "session_id"})

_KEY_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]+(.*))?$")
_LIST_LINE = re.compile(r"^[ \t]*-(?:[ \t]+(.*))?$")
_KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_INT = re.compile(r"[-+]?\d+")
_FLOAT = re.compile(r"[-+]?\d+\.\d+")
_WIKILINK = re.compile(r"\[\[([^\[\]|\n]+)\]\]")
_ID_HEAD = re.compile(r"(ADR|T)-\d{4,}(?:-.*)?")
_ID_ONLY = re.compile(r"(ADR|T)-(\d{4,})(?:-[^/\\]*)?(?:\.md)?")
_NOTE_NAME = re.compile(r"(?:ADR-\d{4,}|T-\d{4,})-.+\.md")
_NAME_ID = re.compile(r"(ADR-\d{4,}|T-\d{4,})")
_WIN_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_TRANSLIT = str.maketrans({"ı": "i", "İ": "i", "ß": "ss", "ł": "l", "ø": "o", "đ": "d"})
_DECISION_SECTION = re.compile(r"^## Decision[ \t]*$", re.MULTILINE)
_TASK_SECTION = re.compile(r"^## Goal[ \t]*$", re.MULTILINE)


class VaultError(ValueError):
    """Invalid vault operation, unsafe path or malformed note."""


# ---------------------------------------------------------------------------
# YAML subset: frontmatter parser and writer
# ---------------------------------------------------------------------------

def _split_flow(inner: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote = None
    i = 0
    while i < len(inner):
        ch = inner[i]
        if quote:
            current.append(ch)
            if quote == '"' and ch == "\\" and i + 1 < len(inner):
                current.append(inner[i + 1])
                i += 2
                continue
            if ch == quote:
                if quote == "'" and i + 1 < len(inner) and inner[i + 1] == "'":
                    current.append("'")
                    i += 2
                    continue
                quote = None
        elif ch in "\"'":
            quote = ch
            current.append(ch)
        elif ch == ",":
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    if quote:
        raise VaultError("unterminated quote in inline list")
    parts.append("".join(current))
    return parts


def _parse_scalar(raw: str, allow_list: bool = True):
    s = raw.strip()
    if s == "" or s in ("~", "null", "Null", "NULL"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if s[0] == '"':
        if len(s) < 2 or not s.endswith('"'):
            raise VaultError(f"unterminated double-quoted value: {s[:60]!r}")
        try:
            value = json.loads(s)
        except ValueError as exc:
            raise VaultError(f"invalid double-quoted value: {s[:60]!r}") from exc
        if not isinstance(value, str):
            raise VaultError("invalid double-quoted value")
        return value
    if s[0] == "'":
        if len(s) < 2 or not s.endswith("'"):
            raise VaultError(f"unterminated single-quoted value: {s[:60]!r}")
        return s[1:-1].replace("''", "'")
    if allow_list and s[0] == "[" and s.endswith("]"):
        return [
            _parse_scalar(part, allow_list=False)
            for part in _split_flow(s[1:-1])
            if part.strip()
        ]
    if _INT.fullmatch(s):
        return int(s)
    if _FLOAT.fullmatch(s):
        return float(s)
    return s


def _parse_frontmatter(lines: list[str]) -> dict:
    meta: dict = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _KEY_LINE.match(line)
        if not match:
            raise VaultError(f"unsupported frontmatter line: {line[:60]!r}")
        key, raw = match.group(1), (match.group(2) or "")
        if key in meta:
            raise VaultError(f"duplicate frontmatter key: {key}")
        if raw.strip() == "":
            items = []
            while i < len(lines):
                item = _LIST_LINE.match(lines[i])
                if not item:
                    break
                items.append(_parse_scalar(item.group(1) or "", allow_list=False))
                i += 1
            meta[key] = items if items else None
        else:
            meta[key] = _parse_scalar(raw)
    return meta


def _needs_quotes(text: str) -> bool:
    if text == "" or text != text.strip():
        return True
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return True
    if text[0] in "[]{},&*#?|-<>=!%@`\"':":
        return True
    if ": " in text or " #" in text or text.endswith(":"):
        return True
    if text.lower() in ("null", "~", "true", "false", "yes", "no", "on", "off", "y", "n"):
        return True
    if _INT.fullmatch(text) or _FLOAT.fullmatch(text):
        return True
    return False


def _dump_scalar(value) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        text = repr(value)
        return text if _FLOAT.fullmatch(text) else f"{value:.12f}"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False) if _needs_quotes(value) else value
    raise VaultError(f"unsupported frontmatter value type: {type(value).__name__}")


def _normalize_body(body: str) -> str:
    if body is None:
        return ""
    if not isinstance(body, str):
        raise VaultError("body must be a string")
    return body.replace("\r\n", "\n").strip("\n")


def parse_note(text: str) -> tuple[dict, str]:
    """Split a Markdown note into (frontmatter dict, body)."""
    if not isinstance(text, str):
        raise VaultError("note text must be a string")
    text = text.lstrip("﻿").replace("\r\n", "\n")
    lines = text.split("\n")
    if lines[0].rstrip() != "---":
        return {}, text.strip("\n")
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].rstrip() == "---":
            end = idx
            break
    if end is None:
        raise VaultError("frontmatter is not terminated")
    meta = _parse_frontmatter(lines[1:end])
    body = "\n".join(lines[end + 1:]).strip("\n")
    return meta, body


def render_note(meta: dict, body: str = "") -> str:
    """Render (meta, body) to a note. parse_note(render_note(m, b)) == (m, b)."""
    if not isinstance(meta, dict):
        raise VaultError("meta must be a dict")
    lines = ["---"]
    for key, value in meta.items():
        if not isinstance(key, str) or not _KEY_NAME.fullmatch(key):
            raise VaultError(f"invalid frontmatter key: {key!r}")
        if isinstance(value, (list, tuple)):
            if not value:
                lines.append(f"{key}: []")
                continue
            lines.append(f"{key}:")
            for item in value:
                if isinstance(item, (list, tuple, dict)):
                    raise VaultError(f"nested value in list field: {key}")
                lines.append(f"  - {_dump_scalar(item)}")
        else:
            lines.append(f"{key}: {_dump_scalar(value)}")
    lines.append("---")
    text = "\n".join(lines) + "\n"
    normalized = _normalize_body(body)
    return text + ("\n" + normalized + "\n" if normalized else "")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def _is_windows() -> bool:
    return os.name == "nt"


def _one_line(text, limit: int | None = None) -> str:
    flat = " ".join(str(text or "").split())
    if limit is not None and len(flat) > limit:
        flat = flat[: max(0, limit - 3)].rstrip() + "..."
    return flat


def _clean_line(value, field: str, *, required: bool = True, limit: int = 200):
    if value is None:
        if required:
            raise VaultError(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise VaultError(f"{field} must be a string")
    text = " ".join(value.split())
    if not text:
        if required:
            raise VaultError(f"{field} is required")
        return None
    if len(text) > limit:
        raise VaultError(f"{field} is longer than {limit} characters")
    return text


def _as_list(value) -> list:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _body_text(body) -> str:
    text = _normalize_body(body)
    return text


def _byte_len(lines: list[str]) -> int:
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


def _safe_component(name, field: str) -> str:
    text = str(name or "").strip()
    if (
        not text
        or text in (".", "..")
        or _WIN_BAD_CHARS.search(text)
        or text.endswith((".", " "))
        or text.split(".")[0].upper() in _RESERVED_NAMES
        or len(text) > 100
    ):
        raise VaultError(f"{field} is not a valid, Windows-safe name: {name!r}")
    return text


def slugify(title) -> str:
    """ASCII lowercase [a-z0-9-], at most 50 chars, never a reserved Windows name."""
    text = unicodedata.normalize("NFKD", str(title or "")).translate(_TRANSLIT)
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:50].rstrip("-")
    if not text:
        text = "note"
    if text.upper() in _RESERVED_NAMES:
        text = f"{text}-note"
    return text


def _derive_title(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            stripped = stripped.lstrip("#").strip()
        if stripped:
            return _one_line(stripped, 80)
    return "Untitled"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        _replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _replace(src: Path, dst: Path) -> None:
    attempts = 40 if _is_windows() else 1
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise VaultError(f"note not found: {path.name}") from exc


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise VaultError(f"corrupt JSON file: {path}") from exc


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

def vault_dir(root) -> Path:
    return Path(root).expanduser().resolve() / VAULT_DIRNAME


def _root(root) -> Path:
    path = Path(root).expanduser().resolve()
    if not path.is_dir():
        raise VaultError("project root does not exist")
    return path


def _ensure_dirs(root) -> Path:
    root_p = _root(root)
    vault = root_p / VAULT_DIRNAME
    if vault.is_symlink():
        raise VaultError("vault directory must not be a symlink")
    for rel in ("decisions", "tasks", "log", "inbox", ".ids"):
        (vault / rel).mkdir(parents=True, exist_ok=True)
    return vault


def _project_name(vault: Path) -> str:
    data = _read_json(vault / ".vault.json", {})
    name = data.get("project") if isinstance(data, dict) else None
    if isinstance(name, str) and name.strip():
        return _one_line(name, 120)
    return vault.parent.name or "project"


def init_vault(root, *, project_name=None) -> Path:
    """Create the vault layout. Idempotent; never overwrites user .obsidian files."""
    vault = _ensure_dirs(root)
    meta_path = vault / ".vault.json"
    current = _read_json(meta_path, {})
    name = _clean_line(project_name, "project_name", required=False, limit=120)
    project = name or current.get("project") or vault.parent.name
    created = current.get("created") or _utc_now()
    new_meta = {"version": 1, "project": project, "created": created}
    if new_meta != current:
        _write_atomic(meta_path, json.dumps(new_meta, ensure_ascii=False, indent=2) + "\n")
    app_json = vault / ".obsidian" / "app.json"
    if not app_json.exists() and not app_json.is_symlink():
        _write_atomic(
            app_json,
            json.dumps({"attachmentFolderPath": "attachments"}, indent=2) + "\n",
        )
    for rel in ("inbox/.processed", "inbox/.rejected", "inbox/.processing"):
        (vault / rel).mkdir(parents=True, exist_ok=True)
    write_memory_index(root)
    return vault


def _inside(vault: Path, path) -> Path:
    resolved = Path(path).expanduser().resolve()
    try:
        resolved.relative_to(vault.resolve())
    except ValueError as exc:
        raise VaultError("path escapes the vault") from exc
    return resolved


def _load(path: Path) -> dict:
    meta, body = parse_note(_read_text(path))
    return {"path": path, "meta": meta, "body": body}


def _id_from_name(name: str) -> str:
    match = _NAME_ID.match(name)
    return match.group(1) if match else Path(name).stem


def _find_by_id(vault: Path, note_id) -> Path | None:
    match = _ID_ONLY.fullmatch(str(note_id or "").strip())
    if not match:
        return None
    folder = vault / ("decisions" if match.group(1) == "ADR" else "tasks")
    if not folder.is_dir():
        return None
    canonical = f"{match.group(1)}-{match.group(2)}"
    found = sorted(
        p for p in folder.glob(f"{canonical}-*.md") if _NOTE_NAME.fullmatch(p.name)
    )
    exact = folder / f"{canonical}.md"
    if exact.is_file():
        found.append(exact)
    if len(found) > 1:
        raise VaultError(f"ambiguous note id: {canonical}")
    return found[0] if found else None


def _require_note(vault: Path, note_id) -> Path:
    path = _find_by_id(vault, note_id)
    if path is None:
        raise VaultError(f"note not found: {note_id}")
    return _inside(vault, path)


def _link_for(vault: Path, value, field: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, Path):
        value = value.stem
    text = str(value).strip()
    if not text:
        return None
    wiki = _WIKILINK.fullmatch(text)
    if wiki:
        return f"[[{wiki.group(1).strip()}]]"
    if _ID_HEAD.fullmatch(text):
        path = _find_by_id(vault, text)
        return f"[[{path.stem}]]" if path else f"[[{text}]]"
    raise VaultError(f"{field} must be a note id or a [[wikilink]]: {text!r}")


def _iso_date(value) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.date):
        return value.isoformat()
    try:
        return dt.date.fromisoformat(str(value)).isoformat()
    except ValueError as exc:
        raise VaultError("date must be YYYY-MM-DD") from exc


def _confidence(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise VaultError("confidence must be a number between 0 and 1") from exc
    if not 0.0 <= number <= 1.0:
        raise VaultError("confidence must be between 0 and 1")
    return number


def _normalize_value(vault: Path, kind: str, key: str, value):
    if key == "title":
        return _clean_line(value, "title", limit=200)
    if key == "status":
        valid = DECISION_STATUSES if kind == "decision" else TASK_STATUSES
        if value not in valid:
            raise VaultError(f"invalid {kind} status: {value!r}")
        return value
    if key == "platform" and kind == "task":
        if value is not None and value not in PLATFORMS:
            raise VaultError(f"task platform must be one of {', '.join(PLATFORMS)}")
        return value
    if key in ("supersedes", "superseded_by", "source_task", "target"):
        return _link_for(vault, value, key)
    if key == "decisions":
        links = [_link_for(vault, item, key) for item in _as_list(value)]
        return [link for link in links if link]
    if key in ("depends_on", "related"):
        return _link_list(vault, value, key)
    if key == "deciders":
        return [_clean_line(item, "deciders", limit=120) for item in _as_list(value)
                if str(item).strip()]
    if key == "date":
        return _iso_date(value)
    if key == "confidence":
        return _confidence(value)
    if key == "proposed_kind":
        if value not in INBOX_KINDS:
            raise VaultError(f"proposed_kind must be one of {', '.join(INBOX_KINDS)}")
        return value
    return _clean_line(value, key, required=False, limit=200)


def _normalize_fields(vault: Path, kind: str, fields: dict) -> dict:
    allowed = {"decision": DECISION_FIELDS, "task": TASK_FIELDS,
               "inbox": INBOX_FIELDS}[kind]
    out = {}
    for key, value in fields.items():
        if key not in allowed:
            raise VaultError(f"unsupported {kind} field: {key}")
        out[key] = _normalize_value(vault, kind, key, value)
    return out


def _defaults(kind: str) -> dict:
    if kind == "decision":
        return {
            "status": "proposed", "supersedes": None, "superseded_by": None,
            "depends_on": [], "related": [], "date": _today(), "deciders": [], "source_task": None,
            "ledger_id": None, "ledger_status": None, "confidence": None,
            "agent": None, "session_id": None,
        }
    return {
        "status": "todo", "platform": None, "role": None, "model": None,
        "effort": None, "session_id": None, "branch": None, "decisions": [],
    }


def _accepted_decision_body(body: str) -> str:
    """The body of an accepted decision whose answer has no ``## Decision`` heading yet.

    The answer goes under ``## Decision`` alone, with no ``_pending_`` placeholder sections.
    """
    return "## Decision\n\n" + body.strip()


def _kind_body(kind: str, body: str, status: str | None = None) -> str:
    if kind == "decision":
        if _DECISION_SECTION.search(body):
            return body
        if status == "accepted" and body.strip():
            return _accepted_decision_body(body)
        return (
            "## Context\n\n" + (body or "_TBD_")
            + "\n\n## Options\n\n- _not recorded_"
            + "\n\n## Decision\n\n_pending_"
            + "\n\n## Consequences\n\n_pending_"
        )
    if kind == "task":
        if _TASK_SECTION.search(body):
            return body
        return "## Goal\n\n" + (body or "_TBD_") + "\n\n## Notes\n\n_none_"
    return body


# ---------------------------------------------------------------------------
# SQLite index (disposable cache)
# ---------------------------------------------------------------------------

def _index_file(vault: Path) -> Path:
    return vault.parent / STATE_DIRNAME / INDEX_FILENAME


def _index_conn(vault: Path) -> sqlite3.Connection:
    path = _index_file(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notes ("
        "path TEXT PRIMARY KEY, id TEXT, kind TEXT, title TEXT, "
        "status TEXT, body TEXT)"
    )
    if not _has_fts(conn):
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING "
                "fts5(path UNINDEXED, title, body)"
            )
        except sqlite3.OperationalError:
            pass  # SQLite built without FTS5: LIKE fallback is used.
    return conn


def _has_fts(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='notes_fts'"
    ).fetchone() is not None


def _indexable(vault: Path, path: Path) -> bool:
    if path.parent == vault / "decisions" or path.parent == vault / "tasks":
        return bool(_NOTE_NAME.fullmatch(path.name))
    return path.parent == vault / "inbox" and path.suffix == ".md" \
        and not path.name.startswith(".")


def _index_row(vault: Path, path: Path, meta: dict, body: str) -> tuple:
    rel = path.relative_to(vault).as_posix()
    if path.parent == vault / "inbox":
        kind, status, note_id = "inbox", "pending", path.stem
    else:
        kind = "decision" if path.parent == vault / "decisions" else "task"
        status = str(meta.get("status") or "")
        note_id = _id_from_name(path.name)
    title = str(meta.get("title") or _derive_title(body))
    return (rel, note_id, kind, title, status, body)


def _index_delete(conn: sqlite3.Connection, rel: str, fts: bool) -> None:
    conn.execute("DELETE FROM notes WHERE path=?", (rel,))
    if fts:
        conn.execute("DELETE FROM notes_fts WHERE path=?", (rel,))


def _index_insert(conn: sqlite3.Connection, row: tuple, fts: bool) -> None:
    conn.execute("INSERT INTO notes(path,id,kind,title,status,body) VALUES (?,?,?,?,?,?)", row)
    if fts:
        conn.execute("INSERT INTO notes_fts(path,title,body) VALUES (?,?,?)",
                     (row[0], row[3], row[5]))


def _index_apply(vault: Path, upserts=(), removals=()) -> None:
    rows = []
    gone = [path_rel for path_rel in (_rel(vault, p) for p in removals) if path_rel]
    for path in upserts:
        path = Path(path)
        if not _indexable(vault, path):
            continue
        if path.is_file():
            note = _load(path)
            rows.append(_index_row(vault, path, note["meta"], note["body"]))
        else:
            gone.append(path.relative_to(vault).as_posix())
    conn = _index_conn(vault)
    try:
        conn.execute("BEGIN IMMEDIATE")
        fts = _has_fts(conn)
        for rel in gone + [row[0] for row in rows]:
            _index_delete(conn, rel, fts)
        for row in rows:
            _index_insert(conn, row, fts)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _rel(vault: Path, path) -> str | None:
    try:
        return Path(path).relative_to(vault).as_posix()
    except ValueError:
        return None


def rebuild_index(root) -> int:
    """Rebuild the SQLite index from the Markdown files. Returns notes indexed."""
    vault = _ensure_dirs(root)
    rows = []
    for kind in KINDS:
        folder = vault / DIR_FOR[kind]
        for path in sorted(folder.glob("*.md")):
            if _NOTE_NAME.fullmatch(path.name):
                note = _load(path)
                rows.append(_index_row(vault, path, note["meta"], note["body"]))
    inbox = vault / "inbox"
    for path in sorted(inbox.glob("*.md")):
        if not path.name.startswith("."):
            note = _load(path)
            rows.append(_index_row(vault, path, note["meta"], note["body"]))
    conn = _index_conn(vault)
    try:
        conn.execute("BEGIN IMMEDIATE")
        fts = _has_fts(conn)
        conn.execute("DELETE FROM notes")
        if fts:
            conn.execute("DELETE FROM notes_fts")
        for row in rows:
            _index_insert(conn, row, fts)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return len(rows)


def _tokens(query) -> list[str]:
    return [t for t in re.findall(r"\w+", str(query or ""), flags=re.UNICODE) if t]


def _snippet(body: str, tokens: list[str], width: int = 160) -> str:
    flat = " ".join(body.split())
    low = flat.casefold()
    position = -1
    for token in tokens:
        found = low.find(token.casefold())
        if found != -1 and (position == -1 or found < position):
            position = found
    start = max(0, position - 50) if position > 0 else 0
    return flat[start:start + width]


# ---------------------------------------------------------------------------
# Notes: decisions and tasks
# ---------------------------------------------------------------------------

def _allocate_id(vault: Path, kind: str) -> str:
    prefix = PREFIX_FOR[kind]
    claims = vault / ".ids"
    claims.mkdir(parents=True, exist_ok=True)
    pattern = re.compile(rf"^{prefix}-(\d+)")
    for _ in range(10000):
        used = 0
        for folder in (vault / DIR_FOR[kind], claims):
            if folder.is_dir():
                for name in os.listdir(folder):
                    match = pattern.match(name)
                    if match:
                        used = max(used, int(match.group(1)))
        candidate = f"{prefix}-{used + 1:04d}"
        try:
            fd = os.open(claims / candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise VaultError("could not allocate a note id")


# Decision links: depends_on (this holds only while the other holds) and related.
# Stored as full-stem wikilinks so Obsidian draws them. Dependents are looked up by id.
INACTIVE_DECISION_STATUSES = ("superseded", "rejected", "deprecated")


def _ids_in(value) -> list[str]:
    """Canonical ids (ADR-0002, T-0001) named by ids or wikilinks in a list field. Unknown text is skipped."""
    out: list[str] = []
    for item in _as_list(value):
        text = str(item).strip()
        wiki = _WIKILINK.fullmatch(text)
        if wiki:
            text = wiki.group(1).strip()
        match = _ID_ONLY.fullmatch(text)
        if match:
            cid = f"{match.group(1)}-{match.group(2)}"
            if cid not in out:
                out.append(cid)
    return out


def _resolve_link(vault: Path, value, field: str) -> tuple[str, Path]:
    text = str(value).strip()
    wiki = _WIKILINK.fullmatch(text)
    if wiki:
        text = wiki.group(1).strip()
    match = _ID_ONLY.fullmatch(text)
    if not match:
        raise VaultError(f"{field} must be a decision id or [[wikilink]]: {str(value)!r}")
    cid = f"{match.group(1)}-{match.group(2)}"
    if match.group(1) != "ADR":
        raise VaultError(f"{field} must name a decision, not a task: {cid}")
    path = _find_by_id(vault, cid)
    if path is None:
        raise VaultError(f"{field} names an unknown decision: {cid}")
    return cid, path


def _resolve_list(vault: Path, value, field: str) -> list[tuple[str, Path]]:
    seen: set[str] = set()
    out: list[tuple[str, Path]] = []
    for item in _as_list(value):
        if item is None or str(item).strip() == "":
            continue
        cid, path = _resolve_link(vault, item, field)
        if cid not in seen:
            seen.add(cid)
            out.append((cid, path))
    return out


def _link_list(vault: Path, value, field: str) -> list[str]:
    return [f"[[{path.stem}]]" for _, path in _resolve_list(vault, value, field)]


def _find_chain(graph: dict, own: str, starts: list[str]) -> list[str] | None:
    """Shortest depends_on chain own -> start -> ... -> own, or None. Cycle-safe."""
    parent: dict[str, str | None] = {}
    queue: deque[str] = deque()
    for start in starts:
        if start not in parent:
            parent[start] = None
            queue.append(start)
    while queue:
        node = queue.popleft()
        for nxt in graph.get(node, []):
            if nxt == own:
                chain = [node]
                cur = node
                while parent[cur] is not None:
                    cur = parent[cur]
                    chain.append(cur)
                chain.reverse()
                return [own, *chain, own]
            if nxt not in parent:
                parent[nxt] = node
                queue.append(nxt)
    return None


def _finalize_links(vault: Path, own_id, depends_on, related):
    """Validate and normalize the two link lists before anything is written.

    Returns (depends_on, related) as wikilinks. A target in both lists stays only in
    depends_on. own_id is None for a new note (it cannot form a cycle yet).
    """
    dep_pairs = _resolve_list(vault, depends_on, "depends_on")
    dep_ids = [cid for cid, _ in dep_pairs]
    rel_pairs = [(cid, path) for cid, path in _resolve_list(vault, related, "related")
                 if cid not in dep_ids]
    if own_id is not None:
        if own_id in dep_ids or any(cid == own_id for cid, _ in rel_pairs):
            raise VaultError(f"{own_id} cannot link to itself")
        if dep_ids:
            graph = {cid: _ids_in(note["meta"].get("depends_on"))
                     for cid, note in _decision_index(vault).items()}
            graph[own_id] = dep_ids
            chain = _find_chain(graph, own_id, dep_ids)
            if chain:
                raise VaultError(
                    "depends_on would create a cycle (each arrow reads 'depends on'): "
                    + " -> ".join(chain))
    return ([f"[[{path.stem}]]" for _, path in dep_pairs],
            [f"[[{path.stem}]]" for _, path in rel_pairs])


def _decision_index(vault: Path) -> dict:
    return {note["id"]: note for note in _scan(vault, "decision")}


def _merge_link_options(args, fields: dict) -> dict:
    for key in ("depends_on", "related"):
        extra = getattr(args, key, None)
        if extra:
            fields[key] = _as_list(fields.get(key)) + list(extra)
    return fields


def _create_note(root, kind: str, title, body, fields: dict) -> tuple[Path, dict]:
    if kind not in KINDS:
        raise VaultError(f"kind must be decision or task, got {kind!r}")
    if "title" in fields:
        raise VaultError("pass the title as the positional argument")
    vault = _ensure_dirs(root)
    title_s = _clean_line(title, "title", limit=200)
    norm = _normalize_fields(vault, kind, fields)
    values = {**_defaults(kind), **norm}
    if kind == "decision":
        values["depends_on"], values["related"] = _finalize_links(
            vault, None, values["depends_on"], values["related"])
    note_id = _allocate_id(vault, kind)
    now = _utc_now()
    meta = {"type": kind, "id": note_id, "title": title_s,
            "project": values.pop("project", None) or _project_name(vault)}
    meta.update(values)
    meta["created"] = now
    meta["updated"] = now
    order = DECISION_ORDER if kind == "decision" else TASK_ORDER
    ordered = {key: meta[key] for key in order if key in meta}
    ordered.update({key: value for key, value in meta.items() if key not in ordered})
    path = vault / DIR_FOR[kind] / f"{note_id}-{slugify(title_s)}.md"
    text = render_note(ordered, _kind_body(kind, _body_text(body), ordered.get("status")))
    _write_atomic(path, text)
    _index_apply(vault, upserts=[path])
    return path, ordered


def write_note(root, kind: str, title: str, body: str, **fields) -> Path:
    """Create a decision or task with the next id. Returns the note path."""
    root_p = _root(root)
    path, _ = _create_note(root_p, kind, title, body, fields)
    write_memory_index(root_p)
    return path


def get_note(root, note_id) -> dict:
    vault = vault_dir(root)
    path = _require_note(vault, note_id)
    note = _load(path)
    return {"id": _id_from_name(path.name), "path": str(path),
            "meta": note["meta"], "body": note["body"]}


def _scan(vault: Path, kind: str) -> list[dict]:
    folder = vault / DIR_FOR[kind]
    notes = []
    if not folder.is_dir():
        return notes
    for path in sorted(folder.glob("*.md")):
        if _NOTE_NAME.fullmatch(path.name):
            note = _load(path)
            note["id"] = _id_from_name(path.name)
            notes.append(note)
    return notes


def list_notes(root, kind=None, status=None) -> list[dict]:
    """Frontmatter of matching decisions/tasks plus "path"; bodies are not loaded into results."""
    if kind not in (None, "decision", "task", "inbox"):
        raise VaultError("kind must be decision, task or inbox")
    vault = vault_dir(root)
    if kind == "inbox":
        return inbox_list(root, status=status)
    kinds = [kind] if kind else list(KINDS)
    out = []
    if vault.is_dir():
        for item in kinds:
            for note in _scan(vault, item):
                meta = note["meta"]
                if status is not None and meta.get("status") != status:
                    continue
                out.append({**meta, "path": str(note["path"])})
    out.sort(key=lambda row: str(row.get("id", "")))
    return out


def update_note(root, note_id, **fields) -> Path:
    """Change frontmatter (and body, if the decision is not accepted)."""
    root_p = _root(root)
    vault = vault_dir(root_p)
    path = _require_note(vault, note_id)
    note = _load(path)
    meta = dict(note["meta"])
    body = note["body"]
    for key in ("id", "type", "created"):
        if key in fields:
            raise VaultError(f"{key} cannot be changed")
    new_body = fields.pop("body", None)
    kind = "decision" if path.parent == vault / "decisions" else "task"
    norm = _normalize_fields(vault, kind, fields)
    if kind == "decision" and ("depends_on" in norm or "related" in norm):
        norm["depends_on"], norm["related"] = _finalize_links(
            vault, _id_from_name(path.name),
            norm.get("depends_on", _as_list(meta.get("depends_on"))),
            norm.get("related", _as_list(meta.get("related"))))
    if kind == "decision" and meta.get("status") == "accepted":
        if "title" in norm and norm["title"] != meta.get("title"):
            raise VaultError("accepted decisions are immutable; use supersede()")
        if new_body is not None and _body_text(new_body) != body:
            raise VaultError("accepted decisions are immutable; use supersede()")
    meta.update(norm)
    if new_body is not None:
        body = _body_text(new_body)
        # An update that accepts a waiting decision and gives its answer stores the answer under
        # ## Decision, the same as a new accepted decision (see _kind_body).
        if (kind == "decision" and norm.get("status") == "accepted" and body.strip()
                and not _DECISION_SECTION.search(body)):
            body = _accepted_decision_body(body)
    meta["updated"] = _utc_now()
    _write_atomic(path, render_note(meta, body))
    _index_apply(vault, upserts=[path])
    write_memory_index(root_p)
    return path


def supersede(root, old_id, title, body, **fields) -> Path:
    """Create a new decision that supersedes old_id; links both ways."""
    root_p = _root(root)
    vault = vault_dir(root_p)
    old_path = _require_note(vault, old_id)
    if old_path.parent != vault / "decisions":
        raise VaultError("only decisions can be superseded")
    old = _load(old_path)
    if old["meta"].get("status") == "superseded":
        raise VaultError(f"{old_path.stem} is already superseded")
    fields = dict(fields)
    fields.pop("supersedes", None)
    fields["supersedes"] = f"[[{old_path.stem}]]"
    new_path, _ = _create_note(root_p, "decision", title, body, fields)
    old_meta = dict(old["meta"])
    old_meta["status"] = "superseded"
    old_meta["superseded_by"] = f"[[{new_path.stem}]]"
    old_meta["updated"] = _utc_now()
    _write_atomic(old_path, render_note(old_meta, old["body"]))
    _index_apply(vault, upserts=[old_path, new_path])
    write_memory_index(root_p)
    return new_path


def link_note(root, note_id, *, depends_on=None, related=None, remove=None) -> Path:
    """Add or remove decision links. Metadata only: the decision body is never touched."""
    root_p = _root(root)
    vault = vault_dir(root_p)
    path = _require_note(vault, note_id)
    if path.parent != vault / "decisions":
        raise VaultError("only decisions can be linked")
    add_dep = list(depends_on or [])
    add_rel = list(related or [])
    rem = list(remove or [])
    if not (add_dep or add_rel or rem):
        raise VaultError("link needs --depends-on, --related or --remove")
    meta = _load(path)["meta"]
    cur_dep = _as_list(meta.get("depends_on"))
    cur_rel = _as_list(meta.get("related"))
    removed: set[str] = set()
    for item in rem:
        ids = _ids_in([item])
        if not ids:
            raise VaultError(f"--remove expects a decision id: {item!r}")
        removed.add(ids[0])
    linked = set(_ids_in(cur_dep)) | set(_ids_in(cur_rel))
    missing = sorted(removed - linked)
    if missing:
        raise VaultError(f"not linked from {_id_from_name(path.name)}: {', '.join(missing)}")

    def keep(items: list) -> list:
        return [item for item in items if not (set(_ids_in([item])) & removed)]

    new_dep = keep(cur_dep) + _link_list(vault, add_dep, "depends_on")
    new_rel = keep(cur_rel) + _link_list(vault, add_rel, "related")
    return update_note(root_p, note_id, depends_on=new_dep, related=new_rel)


def affected(root, note_id) -> dict:
    """Decisions and tasks to re-check when this decision changes.

    direct: decisions whose depends_on names it. indirect: their dependents, transitively.
    related: decisions linked by related, either direction. tasks: tasks whose decisions name
    it or any decision reached above. Superseded, rejected and deprecated decisions are left
    out of the decision groups, but traversal continues through them.
    """
    root_p = _root(root)
    vault = vault_dir(root_p)
    path = _require_note(vault, note_id)
    if path.parent != vault / "decisions":
        raise VaultError("affected works on decisions only")
    target = _id_from_name(path.name)
    index = _decision_index(vault)
    dependents: dict[str, list[str]] = {}
    for cid, note in index.items():
        for dep in _ids_in(note["meta"].get("depends_on")):
            dependents.setdefault(dep, []).append(cid)

    depth: dict[str, int] = {}
    queue: deque = deque((cid, 1) for cid in dependents.get(target, []))
    while queue:
        node, level = queue.popleft()
        if node == target or node in depth:
            continue
        depth[node] = level
        for nxt in dependents.get(node, []):
            queue.append((nxt, level + 1))

    def visible(cid: str) -> bool:
        return index[cid]["meta"].get("status") not in INACTIVE_DECISION_STATUSES

    direct = sorted(c for c, lvl in depth.items() if lvl == 1 and visible(c))
    indirect = sorted(c for c, lvl in depth.items() if lvl > 1 and visible(c))
    out_rel = _ids_in(index[target]["meta"].get("related")) if target in index else []
    in_rel = [cid for cid, note in index.items()
              if target in _ids_in(note["meta"].get("related"))]
    related_ids = sorted({c for c in out_rel + in_rel
                          if c != target and c in index and visible(c)})
    reached = {target, *depth}
    tasks = {task["id"]: task for task in _scan(vault, "task")
             if reached & set(_ids_in(task["meta"].get("decisions")))}

    def row(cid: str) -> dict:
        note = index.get(cid) or tasks[cid]
        return {"id": cid, "title": note["meta"].get("title"),
                "status": note["meta"].get("status"), "path": str(note["path"])}

    return {
        "id": target,
        "direct": [row(c) for c in direct],
        "indirect": [row(c) for c in indirect],
        "related": [row(c) for c in related_ids],
        "tasks": [row(t) for t in sorted(tasks)],
    }


# ---------------------------------------------------------------------------
# Inbox: unreviewed agent writes
# ---------------------------------------------------------------------------

def inbox_add(root, body, *, proposed_kind="note", agent, platform=None,
              session_id=None, target=None, title=None) -> Path:
    root_p = _root(root)
    vault = _ensure_dirs(root_p)
    text = _body_text(body)
    if not text.strip():
        raise VaultError("inbox body is required")
    if len(text.encode("utf-8")) > INBOX_MAX_BYTES:
        raise VaultError("inbox body is larger than 64 KiB")
    if proposed_kind not in INBOX_KINDS:
        raise VaultError(f"proposed_kind must be one of {', '.join(INBOX_KINDS)}")
    agent_name = _clean_line(agent, "agent", limit=80)
    agent_slug = slugify(agent_name)[:24].rstrip("-") or "agent"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = f"{stamp}-{agent_slug}-{secrets.token_hex(3)}.md"
    meta = {
        "type": "inbox",
        "proposed_kind": proposed_kind,
        "target": _link_for(vault, target, "target") if target else None,
        "title": _clean_line(title, "title", required=False, limit=200),
        "agent": agent_name,
        "platform": _clean_line(platform, "platform", required=False, limit=40),
        "session_id": _clean_line(session_id, "session_id", required=False, limit=200),
        "created": _utc_now(),
    }
    path = vault / "inbox" / name
    _write_atomic(path, render_note(meta, text))
    _index_apply(vault, upserts=[path])
    write_memory_index(root_p)
    return path


def inbox_list(root, status=None) -> list[dict]:
    vault = vault_dir(root)
    folder = vault / "inbox"
    out = []
    if folder.is_dir():
        for path in sorted(folder.glob("*.md")):
            if path.name.startswith("."):
                continue
            note = _load(path)
            out.append({**note["meta"], "name": path.name, "path": str(path)})
    return out


def _inbox_file_name(text: str) -> str:
    """Add ``.md`` unless present: search shows inbox ids without it. Dots in ids are kept."""
    return text if text.endswith(".md") else text + ".md"


def _resolve_inbox_item(vault: Path, ref) -> Path:
    text = str(ref)
    inbox = (vault / "inbox")
    if "/" not in text and "\\" not in text and ".." not in text:
        if not text.strip() or text == ".":
            raise VaultError("inbox item must be a .md file directly inside inbox/")
        candidate = inbox / _inbox_file_name(text)
    else:
        # A relative path (for example ``inbox/<id>``) is relative to the vault, not the cwd.
        raw = Path(_inbox_file_name(text)).expanduser()
        candidate = _inside(vault, raw if raw.is_absolute() else vault / raw)
    candidate = Path(candidate)
    if candidate.parent.resolve() != inbox.resolve() or candidate.suffix != ".md":
        raise VaultError("inbox item must be a .md file directly inside inbox/")
    return candidate


def _claim(vault: Path, src: Path) -> Path:
    processing = vault / "inbox" / ".processing"
    processing.mkdir(parents=True, exist_ok=True)
    claimed = processing / src.name
    try:
        _replace(src, claimed)
    except FileNotFoundError as exc:
        raise VaultError(f"inbox item not found or already handled: {src.name}") from exc
    return claimed


def _restore(claimed: Path, src: Path) -> None:
    if claimed.exists():
        _replace(claimed, src)


def _append_section(vault: Path, target: Path, kind: str, inbox_meta: dict,
                    body: str) -> Path:
    note = _load(target)
    meta = dict(note["meta"])
    if kind == "decision" and meta.get("status") == "accepted":
        raise VaultError("target decision is accepted; supersede it instead")
    stamp = _utc_now()
    section = (
        f"## Inbox update {stamp}\n\n"
        f"From {inbox_meta.get('agent') or 'agent'}"
        f" ({inbox_meta.get('platform') or 'unknown'}):\n\n{body}"
    )
    new_body = (note["body"] + "\n\n" + section) if note["body"] else section
    meta["updated"] = stamp
    _write_atomic(target, render_note(meta, new_body))
    _index_apply(vault, upserts=[target])
    return target


def promote(root, inbox_path_or_name, *, kind=None, title=None, **overrides) -> Path:
    """Turn an inbox item into a decision/task (or append it to ``target``).

    The original moves to ``inbox/.processed/`` with ``promoted_to`` set.
    """
    root_p = _root(root)
    vault = _ensure_dirs(root_p)
    src = _resolve_inbox_item(vault, inbox_path_or_name)
    claimed = _claim(vault, src)
    try:
        note = _load(claimed)
        meta, body = note["meta"], note["body"]
        kind = kind or meta.get("proposed_kind") or "note"
        if kind not in KINDS:
            raise VaultError("only decision or task inbox items can be promoted")
        target_link = meta.get("target")
        if target_link:
            target_path = _find_by_id(vault, str(target_link).strip("[]"))
            if target_path is None:
                raise VaultError(f"inbox target does not exist: {target_link}")
            target_kind = "decision" if target_path.parent == vault / "decisions" else "task"
            if target_kind != kind:
                raise VaultError("inbox target kind does not match the promoted kind")
            result = _append_section(vault, target_path, kind, meta, body)
        else:
            if kind == "decision":
                fields = {"agent": meta.get("agent"), "session_id": meta.get("session_id")}
            else:
                fields = {"platform": meta.get("platform"),
                          "session_id": meta.get("session_id")}
            fields.update(overrides)
            note_title = title or meta.get("title") or _derive_title(body)
            result, _ = _create_note(root_p, kind, note_title, body, fields)
        finished = dict(meta)
        finished["promoted_to"] = f"[[{result.stem}]]"
        finished["promoted_at"] = _utc_now()
        _write_atomic(vault / "inbox" / ".processed" / claimed.name,
                      render_note(finished, body))
        claimed.unlink()
        _index_apply(vault, removals=[src])
        write_memory_index(root_p)
        return result
    except BaseException:
        _restore(claimed, src)
        raise


def reject(root, inbox_path_or_name, reason) -> Path:
    """Move an inbox item to ``inbox/.rejected/`` with the reason in frontmatter."""
    root_p = _root(root)
    vault = _ensure_dirs(root_p)
    reason_text = _clean_line(reason, "reason", limit=500)
    src = _resolve_inbox_item(vault, inbox_path_or_name)
    claimed = _claim(vault, src)
    try:
        note = _load(claimed)
        meta = dict(note["meta"])
        meta["rejected_reason"] = reason_text
        meta["rejected_at"] = _utc_now()
        dest = vault / "inbox" / ".rejected" / claimed.name
        _write_atomic(dest, render_note(meta, note["body"]))
        claimed.unlink()
        _index_apply(vault, removals=[src])
        write_memory_index(root_p)
        return dest
    except BaseException:
        _restore(claimed, src)
        raise


# ---------------------------------------------------------------------------
# Append-only run log
# ---------------------------------------------------------------------------

def append_log(root, text, *, agent, platform=None, session_id=None) -> Path:
    root_p = _root(root)
    vault = _ensure_dirs(root_p)
    message = _clean_line(text, "log text", limit=LOG_MAX_CHARS)
    agent_name = _clean_line(agent, "agent", limit=80)
    now = dt.datetime.now(dt.timezone.utc)
    day = now.strftime("%Y-%m-%d")
    parts = [f"- {now.strftime('%H:%M:%SZ')}", f"agent={agent_name}"]
    plat = _clean_line(platform, "platform", required=False, limit=40)
    if plat:
        parts.append(f"platform={plat}")
    sess = _clean_line(session_id, "session_id", required=False, limit=200)
    if sess:
        parts.append(f"session={sess}")
    line = " ".join(parts) + f" | {message}\n"
    path = vault / "log" / f"{day}.md"
    header = "" if path.exists() else f"# {day}\n\n"
    data = (header + line).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)
    return path


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def search(root, query, *, kind=None, limit=5) -> list[dict]:
    """Compact hits: id, title, kind, status, path, snippet (<=160 chars)."""
    if kind not in (None, "decision", "task", "inbox"):
        raise VaultError("kind must be decision, task or inbox")
    root_p = _root(root)
    vault = vault_dir(root_p)
    limit = max(1, min(int(limit), 50))
    if not _index_file(vault).exists():
        rebuild_index(root_p)
    tokens = _tokens(query)
    conn = _index_conn(vault)
    try:
        params: list = []
        clause = ""
        if kind:
            clause = "n.kind = ?"
            params.append(kind)
        if tokens and _has_fts(conn):
            match = " AND ".join('"%s"*' % t.replace('"', '""') for t in tokens)
            where = "notes_fts MATCH ?" + (f" AND {clause}" if clause else "")
            rows = conn.execute(
                "SELECT n.path,n.id,n.kind,n.title,n.status,n.body "
                "FROM notes_fts JOIN notes AS n ON n.path = notes_fts.path "
                f"WHERE {where} ORDER BY bm25(notes_fts) LIMIT ?",
                [match, *params, limit],
            ).fetchall()
        else:
            sql = "SELECT path,id,kind,title,status,body FROM notes"
            if clause:
                sql += " WHERE " + clause
            rows = conn.execute(sql + " ORDER BY path", params).fetchall()
            if tokens:
                wanted = [t.casefold() for t in tokens]
                rows = [r for r in rows
                        if all(w in (r[3] + " " + r[5]).casefold() for w in wanted)]
            rows = rows[:limit]
    finally:
        conn.close()
    hits = []
    for rel, note_id, row_kind, title, status, body in rows:
        hits.append({
            "id": note_id,
            "title": title,
            "kind": row_kind,
            "status": status,
            "path": str(vault / rel),
            "snippet": _snippet(body, tokens),
        })
    return hits


# ---------------------------------------------------------------------------
# MEMORY.md (generated, capped)
# ---------------------------------------------------------------------------

def _fit_sections(head: list[str], sections: list[tuple[str, list[str]]]) -> str:
    lines = list(head)
    budget_lines = MEMORY_MAX_LINES - 1
    budget_bytes = MEMORY_MAX_BYTES - MEMORY_FOOTER_RESERVE_BYTES
    used = _byte_len(lines)
    omitted = 0
    full = False
    for title, items in sections:
        pending = ["", f"## {title}"]
        if not items:
            add = pending + ["- none"]
            if len(lines) + len(add) <= budget_lines and used + _byte_len(add) <= budget_bytes:
                lines.extend(add)
                used += _byte_len(add)
            continue
        for item in items:
            if full:
                omitted += 1
                continue
            add = (pending if pending else []) + [item]
            if len(lines) + len(add) > budget_lines or used + _byte_len(add) > budget_bytes:
                full = True
                omitted += 1
                continue
            lines.extend(add)
            used += _byte_len(add)
            pending = []
    if omitted:
        lines.append(f"... {omitted} more, use search")
    return "\n".join(lines) + "\n"


def _memory_text(vault: Path) -> str:
    project = _project_name(vault)
    decisions = _scan(vault, "decision")
    tasks = _scan(vault, "task")
    accepted = sorted(
        (n for n in decisions if n["meta"].get("status") == "accepted"),
        key=lambda n: (str(n["meta"].get("date") or ""), n["id"]),
        reverse=True,
    )
    proposed = sum(1 for n in decisions if n["meta"].get("status") == "proposed")
    open_tasks = sorted(
        (t for t in tasks if t["meta"].get("status") in OPEN_TASK_ORDER),
        key=lambda t: (OPEN_TASK_ORDER.index(t["meta"]["status"]), t["id"]),
    )
    inbox_pending = len(list((vault / "inbox").glob("*.md"))) if (vault / "inbox").is_dir() else 0
    head = [
        f"# {project} - project memory",
        "",
        "Generated from the vault's Markdown notes; regenerated on every write. Do not edit.",
        'Details on demand: search "<words>" (kept out of this index to save context).',
        "",
        f"Counts: accepted decisions {len(accepted)}, proposed decisions {proposed}, "
        f"open tasks {len(open_tasks)}, inbox pending {inbox_pending}.",
    ]
    decision_lines = [
        f"- [[{n['path'].stem}]] - {_one_line(n['meta'].get('title'), 90)}"
        + (f" ({n['meta'].get('date')})" if n["meta"].get("date") else "")
        + (f" [depends on {', '.join(deps)}]"
           if (deps := _ids_in(n["meta"].get("depends_on"))) else "")
        for n in accepted
    ]
    task_lines = []
    for t in open_tasks:
        meta = t["meta"]
        extra = meta.get("status")
        if meta.get("platform"):
            extra = f"{extra}, {meta['platform']}"
        task_lines.append(
            f"- [[{t['path'].stem}]] - {_one_line(meta.get('title'), 90)} [{extra}]"
        )
    sections = [
        ("Accepted decisions (newest first)", decision_lines),
        ("Open tasks", task_lines),
    ]
    return _fit_sections(head, sections)


def write_memory_index(root) -> Path:
    root_p = _root(root)
    vault = root_p / VAULT_DIRNAME
    vault.mkdir(parents=True, exist_ok=True)
    path = vault / MEMORY_FILENAME
    _write_atomic(path, _memory_text(vault))
    return path


# ---------------------------------------------------------------------------
# Ledger sync (ProjectMemory -> ADR notes)
# ---------------------------------------------------------------------------

def _load_project_memory():
    try:
        from tools.project_memory import ProjectMemory  # type: ignore
    except ModuleNotFoundError:
        from project_memory import ProjectMemory  # type: ignore
    return ProjectMemory


def _ledger_body(d: dict) -> str:
    options = [f"- {_one_line(alt)}" for alt in (d.get("alternatives") or [])]
    consequences = [f"- Ledger decision: {d['decision_id']} (source: {d.get('source')})"]
    if d.get("source_ref"):
        consequences.append(f"- Source ref: {_one_line(d['source_ref'])}")
    if d.get("affected_tasks"):
        consequences.append("- Affected tasks: " + ", ".join(str(x) for x in d["affected_tasks"]))
    rationale = d.get("rationale") or "(no rationale recorded)"
    return (
        f"## Context\n\n{rationale}\n\n"
        f"## Options\n\n" + ("\n".join(options) if options else "- (none recorded)") + "\n\n"
        f"## Decision\n\n{d.get('decision') or ''}\n\n"
        f"## Consequences\n\n" + "\n".join(consequences)
    )


def sync_from_ledger(root) -> dict:
    """Import ProjectMemory decisions into ADR notes, keyed by ledger_id. Idempotent."""
    root_p = _root(root)
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    if not (root_p / STATE_DIRNAME / "memory.sqlite3").exists():
        return counts  # never create a ledger just to sync it
    ProjectMemory = _load_project_memory()
    with ProjectMemory(root_p) as memory:
        decisions: list[dict] = []
        for status in LEDGER_STATUSES:
            decisions.extend(memory.list_decisions(status=status, limit=500))
    decisions.sort(key=lambda d: float(d.get("updated_at") or 0))
    vault = _ensure_dirs(root_p)

    notes: dict[str, dict] = {}
    for note in _scan(vault, "decision"):
        ledger_id = note["meta"].get("ledger_id")
        if ledger_id:
            notes[str(ledger_id)] = {"path": note["path"], "meta": dict(note["meta"])}

    changed: set[str] = set()
    created: set[str] = set()

    def _apply(lid: str, updates: dict) -> None:
        entry = notes[lid]
        meta = dict(entry["meta"])
        meta.update(updates)
        meta["updated"] = _utc_now()
        _write_atomic(entry["path"], render_note(meta, _load(entry["path"])["body"]))
        _index_apply(vault, upserts=[entry["path"]])
        entry["meta"] = meta
        changed.add(lid)

    for d in decisions:
        lid = str(d["decision_id"])
        if lid in notes:
            if notes[lid]["meta"].get("ledger_status") != d["status"]:
                _apply(lid, {"status": LEDGER_STATUS_MAP.get(d["status"], "proposed"),
                             "ledger_status": d["status"]})
            continue
        fields = {
            "status": LEDGER_STATUS_MAP.get(d["status"], "proposed"),
            "ledger_id": lid,
            "ledger_status": d["status"],
            "date": dt.datetime.fromtimestamp(
                float(d.get("confirmed_at") or d.get("updated_at") or time.time()),
                dt.timezone.utc).date().isoformat(),
            "deciders": [d["confirmed_by"]] if d.get("confirmed_by") else [],
        }
        topic = " ".join(str(d.get("topic") or "Untitled").split())[:200]
        path, meta = _create_note(root_p, "decision", topic, _ledger_body(d), fields)
        notes[lid] = {"path": path, "meta": dict(meta)}
        created.add(lid)

    for d in decisions:
        lid = str(d["decision_id"])
        old_lid = d.get("supersedes")
        if not old_lid or lid not in notes or str(old_lid) not in notes:
            continue
        new_entry, old_entry = notes[lid], notes[str(old_lid)]
        want_supersedes = f"[[{old_entry['path'].stem}]]"
        want_superseded_by = f"[[{new_entry['path'].stem}]]"
        if new_entry["meta"].get("supersedes") != want_supersedes:
            _apply(lid, {"supersedes": want_supersedes})
        if old_entry["meta"].get("superseded_by") != want_superseded_by:
            _apply(str(old_lid), {"superseded_by": want_superseded_by})

    for d in decisions:
        lid = str(d["decision_id"])
        if lid in created:
            counts["created"] += 1
        elif lid in changed:
            counts["updated"] += 1
        else:
            counts["unchanged"] += 1
    write_memory_index(root_p)
    return counts


# ---------------------------------------------------------------------------
# Central link (one vault folder visible from a shared directory)
# ---------------------------------------------------------------------------

def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(_is_windows() and isjunction and isjunction(str(path)))


def _points_to(link: Path, target: Path) -> bool:
    return os.path.realpath(str(link)) == os.path.realpath(str(target))


def _record_link(home, record: dict) -> None:
    base = (Path(home).expanduser() if home else Path.home()) / STATE_DIRNAME
    base.mkdir(parents=True, exist_ok=True)
    path = base / "vaults.json"
    data = _read_json(path, {"version": 1, "vaults": []})
    entries = [v for v in data.get("vaults", []) if v.get("link") != record["link"]]
    entries.append(record)
    _write_atomic(path, json.dumps({"version": 1, "vaults": entries},
                                   ensure_ascii=False, indent=2) + "\n")


def link_central(root, central_dir, *, name=None, home=None) -> dict:
    vault = _ensure_dirs(root)
    root_p = vault.parent
    central = Path(central_dir).expanduser().resolve()
    central.mkdir(parents=True, exist_ok=True)
    link = central / _safe_component(name or root_p.name, "link name")
    if os.path.lexists(link):
        if not _is_link(link) or not _points_to(link, vault):
            raise VaultError(f"refusing to overwrite existing path: {link}")
        method = "existing"
    elif _is_windows():
        try:
            os.symlink(str(vault), str(link), target_is_directory=True)
            method = "symlink"
        except OSError:
            import _winapi  # type: ignore  # Windows only
            _winapi.CreateJunction(str(vault), str(link))
            method = "junction"
    else:
        os.symlink(str(vault), str(link), target_is_directory=True)
        method = "symlink"
    record = {"link": str(link), "target": str(vault), "method": method,
              "project_root": str(root_p), "updated": _utc_now()}
    _record_link(home, record)
    return {"link": str(link), "target": str(vault), "method": method}


# ---------------------------------------------------------------------------
# Obsidian registration (the global vault list, obsidian.json)
# ---------------------------------------------------------------------------

def _obsidian_config_dirs(home=None) -> list[Path]:
    """Global Obsidian settings folders, in the order they are tried."""
    if _is_windows():
        appdata = None if home else os.environ.get("APPDATA")
        base = Path(appdata) if appdata else (Path(home or Path.home()) / "AppData" / "Roaming")
        return [base / "obsidian"]
    if sys.platform == "darwin":
        return [Path(home or Path.home()) / "Library" / "Application Support" / "obsidian"]
    dirs = []
    xdg = None if home else os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        dirs.append(Path(xdg) / "obsidian")
    base = Path(home or Path.home())
    dirs.append(base / ".config" / "obsidian")
    # Flatpak is not in Obsidian's official docs; this is the usual location.
    dirs.append(base / ".var" / "app" / "md.obsidian.Obsidian" / "config" / "obsidian")
    return dirs


def obsidian_running() -> bool:
    """True when Obsidian runs. Raises VaultError when the check cannot run."""
    if _is_windows():
        cmd = ["tasklist", "/FI", "IMAGENAME eq Obsidian.exe", "/NH"]
    elif sys.platform == "darwin":
        cmd = ["pgrep", "-x", "Obsidian"]
    else:
        cmd = ["pgrep", "-x", "obsidian"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise VaultError(f"cannot check whether Obsidian runs ({cmd[0]} failed: {exc}); "
                         "quit Obsidian and check again") from exc
    if _is_windows():
        if proc.returncode != 0:
            raise VaultError("cannot check whether Obsidian runs (tasklist failed); "
                             "quit Obsidian and check again")
        return "obsidian.exe" in proc.stdout.lower()
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise VaultError(f"cannot check whether Obsidian runs ({cmd[0]} exit {proc.returncode}); "
                     "quit Obsidian and check again")


def _real_key(path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _within(child: str, parent: str) -> bool:
    """True when child is parent or lies below it, compared by path components."""
    c, p = Path(child).parts, Path(parent).parts
    return len(c) >= len(p) and c[:len(p)] == p


def _load_obsidian_registry(cfg: Path) -> dict:
    if not cfg.exists():
        return {"vaults": {}}
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise VaultError(f"invalid Obsidian vault list, nothing changed: {cfg} ({exc})") from exc
    vaults = data.get("vaults") if isinstance(data, dict) else None
    if not isinstance(vaults, dict) or not all(
            isinstance(v, dict) and isinstance(v.get("path"), str) for v in vaults.values()):
        raise VaultError(f"unexpected shape in {cfg}; nothing changed. "
                         'Expected {"vaults": {"<id>": {"path": "..."}}}')
    return data


def register_obsidian(directory, *, dry_run=False, config_dir=None, home=None) -> dict:
    """Add a folder to Obsidian's vault list. Only obsidian.json is written.

    Refuses a folder that is inside, or contains, a registered vault, so project
    notes never mix with another vault. The running check runs only before a write.
    """
    target = Path(directory).expanduser()
    if not target.is_dir():
        raise VaultError(f"not a folder: {directory}")
    target = Path(os.path.abspath(target))
    if config_dir:
        cfg_dir = Path(config_dir).expanduser()
    else:
        cfg_dir = next((d for d in _obsidian_config_dirs(home) if d.is_dir()), None)
        if cfg_dir is None:
            tried = _obsidian_config_dirs(home)[0]
            raise VaultError(f"Obsidian settings folder not found ({tried}). Start Obsidian "
                             "once, quit it, and run this command again.")
    if not cfg_dir.is_dir():
        raise VaultError(f"Obsidian settings folder not found: {cfg_dir}. Start Obsidian "
                         "once, quit it, and run this command again.")
    cfg = cfg_dir / "obsidian.json"
    data = _load_obsidian_registry(cfg)
    vaults = data["vaults"]
    wanted = _real_key(target)
    registered = [(vid, entry["path"]) for vid, entry in vaults.items()]
    for vid, path in registered:
        other = _real_key(path)
        if other != wanted and (_within(wanted, other) or _within(other, wanted)):
            raise VaultError(f"refusing: {target} overlaps the registered vault {path} "
                             f"(id {vid}). A projects vault must not be inside or contain "
                             "another vault.")
    existing_id = next((vid for vid, path in registered if _real_key(path) == wanted), None)
    base = {"path": str(target), "config": str(cfg),
            "vaults": [path for _, path in registered]}
    if existing_id is not None:
        return {**base, "method": "existing", "id": existing_id, "backup": None,
                "uri": f"obsidian://open?vault={existing_id}"}
    if dry_run:
        return {**base, "method": "would-register", "id": None, "backup": None, "uri": None}
    if obsidian_running():
        raise VaultError("Obsidian is running. Quit Obsidian (File > Quit, or Cmd+Q on macOS), "
                         "then run this command again. Nothing was written.")
    backup = None
    if cfg.exists():
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = cfg.with_name(f"obsidian.json.ao-backup-{stamp}")
        shutil.copy2(cfg, backup_path)
        backup = str(backup_path)
    new_id = secrets.token_hex(8)
    while new_id in vaults:
        new_id = secrets.token_hex(8)
    vaults[new_id] = {"path": str(target), "ts": int(time.time() * 1000)}
    _write_atomic(cfg, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return {**base, "method": "registered", "id": new_id, "backup": backup,
            "uri": f"obsidian://open?vault={new_id}"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_LIST_FIELDS = {"deciders", "decisions", "depends_on", "related"}


def _parse_sets(items) -> dict:
    fields: dict = {}
    for item in items or []:
        if "=" not in item:
            raise VaultError(f"--set expects key=value, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        if key in _LIST_FIELDS:
            fields[key] = [v.strip() for v in value.split(",") if v.strip()]
        elif value == "":
            fields[key] = None
        else:
            fields[key] = value
    return fields


def _body_arg(value) -> str:
    if value is not None:
        return value
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def _emit(args, payload, text: str) -> None:
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        print(text)


def _note_id(path) -> str:
    return _id_from_name(Path(path).name)


def _cmd_init(args, root):
    path = init_vault(root, project_name=args.project)
    _emit(args, {"vault": str(path)}, f"vault ready -> {path}")


def _cmd_new(kind):
    def run(args, root):
        fields = _merge_link_options(args, _parse_sets(args.set))
        if args.status:
            fields["status"] = args.status
        path = write_note(root, kind, args.title, _body_arg(args.body), **fields)
        _emit(args, {"path": str(path)}, f"created {_note_id(path)} -> {path}")
    return run


def _cmd_get(args, root):
    note = get_note(root, args.id)
    if args.json:
        _emit(args, note, "")
    else:
        print(render_note(note["meta"], note["body"]), end="")


def _cmd_list(args, root):
    rows = list_notes(root, kind=args.kind, status=args.status)
    text = "\n".join(f"{r.get('id', r.get('name', ''))}  {r.get('status', '')}  {r.get('title', '')}"
                     for r in rows)
    _emit(args, rows, text if rows else "no notes")


def _cmd_search(args, root):
    hits = search(root, args.query, kind=args.kind, limit=args.limit)
    text = "\n".join(f"{h['id']}  {h['status']}  {h['title']}\n    {h['snippet']}" for h in hits)
    _emit(args, hits, text if hits else "no matches")


def _cmd_inbox_add(args, root):
    path = inbox_add(root, _body_arg(args.body), proposed_kind=args.kind, agent=args.agent,
                     platform=args.platform, session_id=args.session_id,
                     target=args.target, title=args.title)
    _emit(args, {"path": str(path)}, f"queued {path.name} -> {path}")


def _cmd_inbox_list(args, root):
    rows = inbox_list(root)
    text = "\n".join(f"{r['name']}  {r.get('proposed_kind')}  agent={r.get('agent')}" for r in rows)
    _emit(args, rows, text if rows else "inbox is empty")


def _cmd_promote(args, root):
    fields = _parse_sets(args.set)
    path = promote(root, args.ref, kind=args.kind, title=args.title, **fields)
    _emit(args, {"path": str(path)}, f"promoted {args.ref} -> {_note_id(path)} ({path})")


def _cmd_reject(args, root):
    path = reject(root, args.ref, args.reason)
    _emit(args, {"path": str(path)}, f"rejected {args.ref} -> {path}")


def _cmd_log(args, root):
    path = append_log(root, args.text, agent=args.agent, platform=args.platform,
                      session_id=args.session_id)
    _emit(args, {"path": str(path)}, f"logged -> {path}")


def _cmd_sync(args, root):
    counts = sync_from_ledger(root)
    text = (f"ledger sync: created={counts['created']} updated={counts['updated']} "
            f"unchanged={counts['unchanged']}")
    _emit(args, counts, text)


def _cmd_rebuild(args, root):
    count = rebuild_index(root)
    _emit(args, {"indexed": count}, f"indexed {count} notes")


def _cmd_link(args, root):
    result = link_central(root, args.central_dir, name=args.name, home=args.home)
    _emit(args, result, f"linked {result['link']} -> {result['target']} ({result['method']})")


def _cmd_register_obsidian(args, root):
    result = register_obsidian(args.dir, dry_run=args.dry_run,
                               config_dir=args.config_dir, home=args.home)
    lines = [f"{result['method']}: {result['path']}"]
    if result["id"]:
        lines.append(f"id: {result['id']}")
    lines.append(f"config: {result['config']}")
    if result["backup"]:
        lines.append(f"backup: {result['backup']}")
    if result["uri"]:
        lines.append(f"uri: {result['uri']}")
    if result["method"] == "would-register":
        lines.append("DRY RUN: nothing was written. Registered vaults (left unchanged):")
        lines.extend(f"  {path}" for path in result["vaults"])
    _emit(args, result, "\n".join(lines))


def _cmd_memory(args, root):
    path = write_memory_index(root)
    _emit(args, {"path": str(path)}, f"memory index -> {path}")


def _refuse_subagent_done(root, note_id, fields: dict) -> None:
    """A subagent task is closed with task_card.py finish, which checks its E2E result."""
    if str(fields.get("status") or "").strip().lower() != "done":
        return
    meta = get_note(root, note_id)["meta"]
    if meta.get("type") == "task" and meta.get("role") == "subagent":
        raise VaultError(
            f"{note_id} is a subagent task: its done status is set by task_card.py finish, which "
            f"checks E2E. Use: python tools/task_card.py finish {note_id} --status done "
            "--report-file <worker reply> (its last line must be E2E: passed), or --status blocked")


def _cmd_update(args, root):
    fields = _parse_sets(args.set)
    if args.status:
        fields["status"] = args.status
    if args.body is not None:
        fields["body"] = _body_arg(args.body)
    _refuse_subagent_done(root, args.id, fields)
    path = update_note(root, args.id, **fields)
    _emit(args, {"path": str(path)}, f"updated {args.id} -> {path}")


def _affected_text(result: dict, header: str) -> str:
    rows = []
    seen = set()
    for key in ("direct", "indirect", "related", "tasks"):
        for item in result[key]:
            if item["id"] not in seen:
                seen.add(item["id"])
                rows.append(f"{item['id']}  {item['status']}  {item['title']}")
    return "\n".join([header, *rows]) if rows else ""


def _cmd_supersede(args, root):
    fields = _merge_link_options(args, _parse_sets(args.set))
    path = supersede(root, args.old_id, args.title, _body_arg(args.body), **fields)
    result = affected(root, args.old_id)
    text = f"superseded {args.old_id} by {_note_id(path)} -> {path}"
    block = _affected_text(result, f"Re-check, they depend on {result['id']}:")
    if block:
        text = f"{text}\n{block}"
    _emit(args, {"path": str(path), "affected": result}, text)


def _cmd_link_decision(args, root):
    path = link_note(root, args.id, depends_on=args.depends_on, related=args.related,
                     remove=args.remove)
    _emit(args, {"path": str(path)}, f"linked {args.id} -> {path}")


def _section(title: str, rows: list[dict]) -> str:
    body = "\n".join(f"{r['id']}  {r['status']}  {r['title']}" for r in rows) or "- none"
    return f"{title}\n{body}"


def _cmd_affected(args, root):
    result = affected(root, args.id)
    text = "\n\n".join([
        _section("Direct dependents (depends_on):", result["direct"]),
        _section("Indirect dependents:", result["indirect"]),
        _section("Related decisions:", result["related"]),
        _section("Tasks using them:", result["tasks"]),
    ])
    _emit(args, result, text)


def _add_link_options(parser) -> None:
    parser.add_argument("--depends-on", dest="depends_on", action="append", metavar="ID",
                        default=None, help="decision this one depends on (repeatable)")
    parser.add_argument("--related", dest="related", action="append", metavar="ID",
                        default=None, help="related decision (repeatable)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vault.py", description="Per-project Obsidian vault")
    # Top-level defaults apply when an option is omitted everywhere. The shared
    # parent uses SUPPRESS so a value given before the subcommand survives when
    # the same option is not repeated after it; a value given after wins.
    parser.add_argument("--root", default=None, help="project root (default: cwd)")
    parser.add_argument("--home", default=None, help="home dir for global registry")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--root", default=argparse.SUPPRESS, help="project root (default: cwd)")
    shared.add_argument("--home", default=argparse.SUPPRESS, help="home dir for global registry")
    shared.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)

    def new(name, **kwargs):
        return sub.add_parser(name, parents=[shared], **kwargs)

    new("init").add_argument("--project", default=None)
    for name, kind in (("new-decision", "decision"), ("new-task", "task")):
        p = new(name)
        p.add_argument("--title", required=True)
        p.add_argument("--body", default=None, help="body text (default: stdin)")
        p.add_argument("--status", default=None)
        p.add_argument("--set", action="append", metavar="KEY=VALUE")
        if kind == "decision":
            _add_link_options(p)
        p.set_defaults(func=_cmd_new(kind))
    p = new("get")
    p.add_argument("id")
    p = new("list")
    p.add_argument("--kind", choices=["decision", "task", "inbox"], default=None)
    p.add_argument("--status", default=None)
    p = new("search")
    p.add_argument("query")
    p.add_argument("--kind", choices=["decision", "task", "inbox"], default=None)
    p.add_argument("--limit", type=int, default=5)
    p = new("inbox-add")
    p.add_argument("--body", default=None, help="body text (default: stdin)")
    p.add_argument("--kind", choices=list(INBOX_KINDS), default="note")
    p.add_argument("--agent", required=True)
    p.add_argument("--platform", default=None)
    p.add_argument("--session-id", dest="session_id", default=None)
    p.add_argument("--target", default=None)
    p.add_argument("--title", default=None)
    new("inbox-list")
    p = new("promote")
    p.add_argument("ref")
    p.add_argument("--kind", choices=list(KINDS), default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    p = new("reject")
    p.add_argument("ref")
    p.add_argument("--reason", required=True)
    p = new("log")
    p.add_argument("text")
    p.add_argument("--agent", required=True)
    p.add_argument("--platform", default=None)
    p.add_argument("--session-id", dest="session_id", default=None)
    new("sync-ledger")
    new("rebuild-index")
    p = new("link-central")
    p.add_argument("central_dir")
    p.add_argument("--name", default=None)
    p = new("register-obsidian")
    p.add_argument("dir")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--config-dir", default=None,
                   help="Obsidian settings folder that holds obsidian.json (default: per OS)")
    p.set_defaults(func=_cmd_register_obsidian)
    new("memory")
    p = new("update")
    p.add_argument("id")
    p.add_argument("--status", default=None,
                   help="new status; done is refused for subagent tasks (use task_card.py finish)")
    p.add_argument("--body", default=None)
    p.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="set a field; status=done is refused for subagent tasks (use task_card.py finish)")
    p.set_defaults(func=_cmd_update)
    p = new("supersede")
    p.add_argument("old_id")
    p.add_argument("--title", required=True)
    p.add_argument("--body", default=None)
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    _add_link_options(p)
    p.set_defaults(func=_cmd_supersede)
    p = new("link")
    p.add_argument("id")
    _add_link_options(p)
    p.add_argument("--remove", action="append", metavar="ID", default=None,
                   help="drop a link to this decision (repeatable)")
    p.set_defaults(func=_cmd_link_decision)
    p = new("affected")
    p.add_argument("id")
    p.set_defaults(func=_cmd_affected)

    handlers = {
        "init": _cmd_init, "get": _cmd_get, "list": _cmd_list, "search": _cmd_search,
        "inbox-add": _cmd_inbox_add, "inbox-list": _cmd_inbox_list,
        "promote": _cmd_promote, "reject": _cmd_reject, "log": _cmd_log,
        "sync-ledger": _cmd_sync, "rebuild-index": _cmd_rebuild,
        "link-central": _cmd_link, "memory": _cmd_memory,
    }
    for name, handler in handlers.items():
        sub.choices[name].set_defaults(func=handler)
    return parser


def main(argv=None) -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    root = Path(args.root) if args.root else Path.cwd()
    try:
        args.func(args, root)
    except VaultError as exc:
        print(f"vault error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
