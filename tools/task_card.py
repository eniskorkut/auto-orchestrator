#!/usr/bin/env python3
"""Compact subagent task cards on top of the per-project vault.

The orchestrator hands each subagent a task card: a small Markdown block of at
most ``CARD_LIMIT`` UTF-8 bytes. Instead of a memory dump, the card points the
subagent at ``tools/vault.py search`` for more context and at the vault inbox
for findings. The orchestrator reviews the inbox and promotes what is kept.

A task can also carry ``docs`` (vault ids or project-relative ``.md`` paths the
worker reads first), ``tests`` (what the worker writes and runs) and ``e2e`` (the
end-to-end scenario the worker runs as a user would, or ``none: <reason>``). They
are stored as ``## Docs``, ``## Tests`` and ``## E2E`` in the task note, so the
card can be rebuilt from the vault. A subagent card always ends with
``## Worker rules``, which ask the worker to end its reply with an E2E status line.

Stdlib only. Errors from the vault and the model registry propagate as
``vault.VaultError`` and ``model_registry.ModelConfigError``; problems specific
to task cards raise ``TaskCardError``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

try:
    from tools import model_registry, vault
except ImportError:  # run as ``python tools/task_card.py``: tools/ is sys.path[0]
    import model_registry
    import vault

CARD_LIMIT = 2048
GOAL_MAX_CHARS = 1200
SUMMARY_MAX_CHARS = 120
DECISION_TITLE_MAX_CHARS = 80
PREVIEW_CHARS = 160
SEARCH_LIMIT = 5
ORCHESTRATOR = "orchestrator"
PLACEHOLDER_ID = "T-0000"  # same width as a real id; used to size-check before writing
ELLIPSIS = "…"
SUBAGENT_ROLE = "subagent"  # only these tasks need an E2E pass before they can be done
E2E_PASSING = ("passed", "not_required")  # the card is done only with one of these
E2E_DETAIL_LIMIT = 200
_E2E_MARKUP = re.compile(r"[*_`]")  # bold, italics and code marks around the E2E line
_E2E_LEADING = re.compile(r"^[\s>#-]+")  # quote, heading and bullet marks before it
_E2E_LINE = re.compile(r"E2E\s*:\s*(?P<state>passed|failed|not\s+run)\b(?P<rest>.*)", re.IGNORECASE)
_E2E_TEXT = re.compile(r"(?:E2E\s*:\s*)?(?P<state>passed|failed|not\s+run)\b(?P<rest>.*)", re.IGNORECASE)
_DETAIL_SEPARATORS = "-\u2013\u2014:."  # hyphen, en dash, em dash, colon, full stop
_E2E_NOTE = re.compile(r"\*\*E2E:\*\*")  # the E2E line kept in the note's Notes section

# Degradation schedule, applied in order until the card fits:
# (summary limit, decisions shown or None for all, files shown or None, goal limit)
_STAGES = (
    (SUMMARY_MAX_CHARS, None, None, GOAL_MAX_CHARS),
    (60, None, None, GOAL_MAX_CHARS),
    (30, None, None, GOAL_MAX_CHARS),
    (30, 3, None, GOAL_MAX_CHARS),
    (30, 3, 20, GOAL_MAX_CHARS),
    (30, 3, 5, GOAL_MAX_CHARS),
    (30, 3, 0, GOAL_MAX_CHARS),
    (30, 3, 0, 300),
    (30, 3, 0, 100),
    (30, 3, 0, 0),
)

_MAX_KEYWORDS = 10
_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "that", "this", "into",
                        "all", "are", "not", "use", "make", "add", "new"})
_TASK_ID = re.compile(r"T-\d{4,}")
_ADR_ID = re.compile(r"ADR-\d{4,}")
_VAULT_REF = re.compile(r"(?:ADR|T)-\d{4,}")  # a doc entry that names a vault note by id
_DRIVE = re.compile(r"[A-Za-z]:")
_NONE_FORM = re.compile(r"none(?P<colon>\s*:)?(?P<reason>.*)", re.IGNORECASE)
_PLACEHOLDER_TEXT = frozenset({"", "_pending_", "_TBD_", "_not recorded_", "_none_"})
VAULT_SCRIPT = Path(__file__).resolve().parent / "vault.py"  # used when the project has no tools/vault.py
WORKER_RULES = (
    "- Do only this task. Do not start other agents or delegate further.",
    "- Write and run the task's tests and the E2E test yourself. A check you did not run is not passed.",
    "- If the docs are unclear or contradict the task, list each assumption in your reply, one line "
    "starting Assumption:. If a wrong guess would be costly, stop and report instead.",
    "- If blocked, stop and say why.",
    "- End your reply with one line, exactly one of: E2E: passed | E2E: failed - <reason> | "
    "E2E: not run - <reason>",
)


class TaskCardError(ValueError):
    """Invalid task input, a card that cannot fit CARD_LIMIT, or a wrong task state."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _flat(value) -> str:
    return " ".join(str(value or "").split())


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ELLIPSIS
    return text[: limit - 1].rstrip() + ELLIPSIS


def one_line(text, limit: int) -> str:
    """Text with its whitespace collapsed, cut to ``limit`` characters with ``...``."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit - 3] + "..."


def _require_text(value, field: str) -> str:
    if not isinstance(value, str) or not _flat(value):
        raise TaskCardError(f"{field} is required")
    return _flat(value)


def _str_list(value, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise TaskCardError(f"{field} must be a list of strings")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise TaskCardError(f"{field} must be a list of strings")
        flat = _flat(item)
        if flat:
            out.append(flat)
    return out


def _check_platform(platform) -> str:
    if platform not in model_registry.PLATFORMS:
        raise TaskCardError(f"platform must be one of {', '.join(model_registry.PLATFORMS)}")
    return platform


def _check_role(role) -> str:
    if role not in model_registry.ROLES:
        raise TaskCardError(f"role must be one of {', '.join(model_registry.ROLES)}")
    return role


def _sections(body: str) -> dict[str, list[str]]:
    """Map each ``## Heading`` to the raw lines beneath it."""
    out: dict[str, list[str]] = {}
    current = None
    for line in body.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            out.setdefault(current, [])
        elif current is not None:
            out[current].append(line)
    return out


def _items(lines: list[str]) -> list[str]:
    out = []
    for line in lines:
        if line.startswith("- "):
            flat = _flat(line[2:])
            if flat and flat != "_none_":
                out.append(flat)
    return out


def _bullets_md(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "_none_"


def _raw_list(value, field: str) -> list[str]:
    """Like ``_str_list`` but keeps the inner spacing of each entry (file paths)."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise TaskCardError(f"{field} must be a list of strings")
    out: list[str] = []
    for item in value:
        text = item.strip()
        if text and text not in out:
            out.append(text)
    return out


def _doc_ref(root: Path, raw: str, *, windows: bool) -> str:
    """Check one ``docs`` entry; return its vault id, or its project-relative posix path.

    A vault id must name an existing note. A decision (``type: decision``) is accepted as a
    source of truth only when its status is ``accepted``: a ``proposed`` decision is still open
    (ask the user first), and any other status (rejected, deprecated, superseded) is refused with
    a pointer to the replacement. Task notes (``T-....``) are allowed whatever their status.
    Raises ``TaskCardError`` and writes nothing when the entry is refused.
    """
    if _VAULT_REF.fullmatch(raw):
        try:
            note = vault.get_note(root, raw)
        except vault.VaultError:
            raise TaskCardError(f"doc {raw} is not a note in the vault") from None
        meta = note["meta"]
        if meta.get("type") == "decision":
            status = str(meta.get("status") or "unset")
            if status == "proposed":
                raise TaskCardError(
                    f"decision {raw} is still open (status proposed): "
                    "ask the user, then accept it before delegating")
            if status != "accepted":
                raise TaskCardError(
                    f"decision {raw} is {status}, not accepted: reference the decision that replaced it")
        return raw
    text = raw.replace("\\", "/") if windows else raw
    if raw.startswith(("/", "\\")) or _DRIVE.match(raw) or text.startswith("/"):
        raise TaskCardError(f"doc must be project-relative, not absolute: {raw}")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise TaskCardError(f"doc escapes the project root: {raw}")
    if not parts or not parts[-1].lower().endswith(".md"):
        raise TaskCardError(f"doc must be a .md file inside the project: {raw}")
    if parts[0] == vault.VAULT_DIRNAME:
        raise TaskCardError(f"vault notes are referenced by id, e.g. ADR-0001: {raw}")
    rel = "/".join(parts)
    base = root.resolve()
    resolved = (base / rel).resolve()
    try:
        resolved.relative_to(base)
    except ValueError:
        raise TaskCardError(f"doc resolves outside the project root (symlink?): {raw}") from None
    if not resolved.is_file():
        raise TaskCardError(f"doc not found: {rel}")
    return rel


def doc_refs(root, docs) -> list[str]:
    """Validate ``docs`` (vault ids or project-relative ``.md`` paths). Writes nothing."""
    base = Path(root)
    refs: list[str] = []
    for raw in _raw_list(docs, "docs"):
        ref = _doc_ref(base, raw, windows=os.name == "nt")
        if ref not in refs:
            refs.append(ref)
    return refs


def e2e_reason(e2e) -> str | None:
    """The reason of an ``none: <reason>`` E2E value, else None.

    A bare ``none`` (or ``none:`` with nothing after it) is an error: the reason is required.
    """
    match = _NONE_FORM.fullmatch(_flat(e2e))
    if match is None:
        return None
    reason = match.group("reason").strip()
    if match.group("colon") is None and reason:
        return None  # "none of the buttons ..." is a scenario, not the no-E2E form
    if not reason:
        raise TaskCardError("e2e 'none' needs a reason: pass none: <reason>")
    return reason


def _e2e_text(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TaskCardError("e2e must be a string")
    return _flat(value) or None


# ---------------------------------------------------------------------------
# E2E verdicts. The gateway and finish_task both use these (one implementation).
# ---------------------------------------------------------------------------

def parse_e2e_line(text: Any) -> tuple[str, str] | None:
    """The last ``E2E: passed | failed | not run`` line of a reply as (status, detail), else None.

    Tolerates case, surrounding spaces, bold/italic/code marks, quote or bullet marks and
    hyphen, en dash or em dash before the detail.
    """
    for raw in reversed(str(text or "").splitlines()):
        clean = _E2E_LEADING.sub("", _E2E_MARKUP.sub("", raw).strip())
        match = _E2E_LINE.match(clean)
        if match is None:
            continue
        status = "_".join(match.group("state").lower().split())
        detail = match.group("rest").strip().lstrip(_DETAIL_SEPARATORS).strip()
        if not detail and status != "passed":
            detail = "no reason given"
        return status, one_line(detail, E2E_DETAIL_LIMIT)
    return None


def parse_e2e_text(text: Any) -> dict:
    """An E2E status given as text: ``passed``, ``failed - <reason>`` or ``not run - <reason>``.

    The ``E2E:`` prefix is optional. A failed or not run status needs its reason.
    Raises ``TaskCardError`` for any other text.
    """
    flat = _flat(text)
    match = _E2E_TEXT.fullmatch(flat) if flat else None
    if match is None:
        raise TaskCardError("e2e must be passed, failed - <reason> or not run - <reason> "
                            f"(the E2E: prefix is optional), got: {str(text)!r}")
    status = "_".join(match.group("state").lower().split())
    detail = match.group("rest").strip().lstrip(_DETAIL_SEPARATORS).strip()
    if status != "passed" and not detail:
        label = status.replace("_", " ")
        raise TaskCardError(f"e2e {label} needs a reason: {label} - <reason>")
    return {"status": status, "detail": one_line(detail, E2E_DETAIL_LIMIT)}


def _resolve_verdict(status: str, detail: str, scenario: str | None) -> dict:
    """A not run result of a ``none: <reason>`` scenario is not_required; anything else stands."""
    reason = e2e_reason(scenario)
    if reason is not None and status == "not_run":
        return {"status": "not_required", "detail": one_line(reason, E2E_DETAIL_LIMIT)}
    return {"status": status, "detail": detail}


def e2e_verdict(text: Any, scenario: str | None) -> dict:
    """E2E status of one subagent run: ``{"status", "detail"}``.

    ``scenario`` is the task's ``e2e`` input. A ``none: <reason>`` scenario is ``not_required``
    unless the worker reports a pass or a failure.
    """
    reason = e2e_reason(scenario)
    found = parse_e2e_line(text)
    if found is None:
        if reason is not None:
            return {"status": "not_required", "detail": one_line(reason, E2E_DETAIL_LIMIT)}
        return {"status": "not_reported", "detail": "the reply has no E2E line"}
    return _resolve_verdict(found[0], found[1], scenario)


def e2e_problem(verdict: dict) -> str:
    """A verdict that does not pass, as one line that starts with the status: ``E2E not run: ...``."""
    return f"E2E {verdict['status'].replace('_', ' ')}: {verdict['detail']}"


def _e2e_label(verdict: dict) -> str:
    """The status as written in the note: ``passed``, ``not required - <reason>``, ``failed - ...``."""
    status, detail = verdict["status"], verdict["detail"]
    if status == "passed":
        return "passed"
    if status == "not_reported":
        return "not reported"
    label = status.replace("_", " ")
    return f"{label} - {detail}" if detail else label


def _task_body(goal: str, constraints: list[str], acceptance: list[str],
               files: list[str], *, docs: list[str] = (), tests: list[str] = (),
               e2e: str | None = None) -> str:
    parts = [
        "## Goal\n\n" + goal.strip(),
        "## Constraints\n\n" + _bullets_md(constraints),
        "## Acceptance\n\n" + _bullets_md(acceptance),
        "## Files\n\n" + _bullets_md(files),
    ]
    if docs:
        parts.append("## Docs\n\n" + _bullets_md(list(docs)))
    if tests:
        parts.append("## Tests\n\n" + _bullets_md(list(tests)))
    if e2e:
        parts.append("## E2E\n\n" + e2e)
    parts.append("## Notes\n\n_none_")
    return "\n\n".join(parts)


def _replace_notes(body: str, addition: str) -> str:
    """Append ``addition`` to the ``## Notes`` section, keeping earlier notes."""
    lines = body.splitlines()
    idx = next((i for i, line in enumerate(lines) if line.strip() == "## Notes"), None)
    if idx is None:
        head, existing = body.rstrip(), ""
    else:
        head = "\n".join(lines[:idx]).rstrip()
        existing = "\n".join(lines[idx + 1:]).strip()
    if existing == "_none_":
        existing = ""
    notes = "\n\n".join(part for part in (existing, addition) if part)
    return f"{head}\n\n## Notes\n\n{notes}" if head else f"## Notes\n\n{notes}"


def _drop_e2e_notes(body: str) -> str:
    """Remove earlier ``**E2E:**`` lines from the Notes section, so a new finish replaces them."""
    lines = body.splitlines()
    idx = next((i for i, line in enumerate(lines) if line.strip() == "## Notes"), None)
    if idx is None:
        return body
    kept = [line for line in lines[idx + 1:] if not _E2E_NOTE.match(line.strip())]
    return "\n".join(lines[:idx + 1] + kept)


def _decision_summary(body: str) -> str:
    for line in _sections(body).get("Decision", []):
        text = _flat(line)
        if text not in _PLACEHOLDER_TEXT:
            return text
    for line in body.splitlines():
        text = _flat(line)
        if text and not text.startswith("#") and text not in _PLACEHOLDER_TEXT:
            return text
    return ""


def _decision_record(note: dict) -> dict:
    meta = note["meta"]
    summary = _decision_summary(note["body"]) or _flat(meta.get("title"))
    return {
        "id": note["id"],
        "title": _flat(meta.get("title")),
        "status": meta.get("status") or "",
        "summary": _cut(summary, 300),
        "link": f"[[{Path(note['path']).stem}]]",
    }


def _keywords(text: str) -> list[str]:
    seen: list[str] = []
    for token in re.findall(r"\w+", text.casefold()):
        if len(token) >= 3 and token not in _STOPWORDS and token not in seen:
            seen.append(token)
    return seen[:_MAX_KEYWORDS]


def _relevant_decisions(root, title: str, goal: str) -> list[dict]:
    """Accepted decisions relevant to the task, best match first. Never proposed ones.

    ``vault.search`` ANDs every token, so the full title+goal query rarely hits.
    Each keyword is searched on its own as well and hits are ranked by how many
    queries matched them. A decision that is not accepted (proposed, rejected,
    deprecated, superseded) is an open or replaced point, so it is left out of the
    card's "do not contradict" list entirely.
    """
    query = _flat(f"{title} {goal}")
    queries = [query] + _keywords(query)
    score: dict[str, int] = {}
    rows: dict[str, dict] = {}
    for text in queries:
        if not re.search(r"\w", text):
            continue
        for hit in vault.search(root, text, kind="decision", limit=SEARCH_LIMIT):
            score[hit["id"]] = score.get(hit["id"], 0) + 1
            rows.setdefault(hit["id"], hit)
    ranked = sorted(rows.values(), key=lambda h: (-score[h["id"]], h["id"]))
    accepted = [h for h in ranked if h["status"] == "accepted"]
    return [_decision_record(vault.get_note(root, h["id"])) for h in accepted[:SEARCH_LIMIT]]


def _task_note(root, task_id: str) -> dict:
    note = vault.get_note(root, task_id)
    if note["meta"].get("type") != "task":
        raise TaskCardError(f"{task_id} is not a task")
    return note


# ---------------------------------------------------------------------------
# Card rendering
# ---------------------------------------------------------------------------

def _view(task_id, title, platform, role, model, effort, goal, constraints,
          acceptance, files, decisions, *, docs=(), tests=(), e2e=None) -> dict:
    return {
        "id": task_id, "title": _flat(title), "platform": str(platform or "-"),
        "role": role or "subagent", "model": model, "effort": effort,
        "goal": _flat(goal), "constraints": constraints, "acceptance": acceptance,
        "files": files, "decisions": decisions,
        "docs": list(docs), "tests": list(tests), "e2e": e2e,
    }


def vault_command(root, *, windows: bool | None = None) -> str:
    """The command that runs vault.py for an agent working in the project root.

    The relative ``tools/vault.py`` when the project has one, else the absolute path of the
    vault.py next to this file (the agent's cwd is the project root, and vault.py takes its
    root from cwd). ``python3`` on POSIX, ``python`` on Windows; the path is quoted for that shell.
    """
    if windows is None:
        windows = os.name == "nt"
    if (Path(root) / "tools" / "vault.py").is_file():
        script = "tools/vault.py"
    else:
        script = str(VAULT_SCRIPT)
        if windows:
            if re.search(r"[\s&()^%!]", script):
                script = f'"{script}"'
        else:
            script = shlex.quote(script)
    return f"{'python' if windows else 'python3'} {script}"


def _read_first_lines(docs: list[str], vault_cmd: str) -> list[str]:
    return ["## Read first"] + [
        f"- {vault_cmd} get {ref}" if _VAULT_REF.fullmatch(ref) else f"- {ref}"
        for ref in docs
    ]


def _e2e_lines(e2e: str | None, role: str) -> list[str]:
    """E2E section. Never truncated: a scenario, a no-E2E reason, or (subagents) a default."""
    if e2e is None:
        if role == "subagent":
            return ["## E2E test", "Exercise the changed behaviour end to end as a user would."]
        return []
    reason = e2e_reason(e2e)
    if reason is not None:
        return ["## E2E test", f"Not required: {reason}. Do not ask for an E2E run; "
                               f"end your reply with: E2E: not run - {reason}"]
    return ["## E2E test", e2e]


def _decision_lines(decisions: list[dict], max_decisions, summary_limit: int) -> list[str]:
    if not decisions:
        return ["- none recorded"]
    shown = decisions if max_decisions is None else decisions[:max_decisions]
    out = []
    for d in shown:  # every decision here is accepted (see _relevant_decisions and build_card)
        title = _cut(d["title"], DECISION_TITLE_MAX_CHARS)
        out.append(f"- {d['id']} {title}: {_cut(d['summary'], summary_limit)}")
    hidden = len(decisions) - len(shown)
    if hidden > 0:
        out.append(f"- {ELLIPSIS} {hidden} more: search")
    return out


def _file_lines(files: list[str], limit) -> list[str]:
    if not files:
        return ["- (none)"]
    shown = files if limit is None else files[:limit]
    out = [f"- {path}" for path in shown]
    if len(files) > len(shown):
        out.append(f"- {ELLIPSIS} {len(files) - len(shown)} more")
    return out


def _render(view: dict, vault_cmd: str) -> str:
    platform = view["platform"]
    role = view["role"]
    protocol = [
        "## Memory protocol",
        "- Run these from the project root (the agent's cwd).",
        f'- More context: {vault_cmd} search "<query>" --json',
        f"- Record findings/decisions ONLY via: {vault_cmd} inbox-add"
        f' --agent <you> --platform {platform} --title "..." (body on stdin)',
        "- Never edit .vault/decisions or .vault/tasks directly.",
    ]
    if role == "subagent":
        protocol += ["## Worker rules", *WORKER_RULES]
    header = [
        f"# {view['id']} {view['title']}",
        f"platform: {platform} · role: {role} · model: {view['model'] or '-'}"
        f" · effort: {view['effort'] or '-'}",
    ]
    # Read first, Tests and E2E test are never degraded: if they do not fit, the card is refused.
    required = []
    if view["docs"]:
        required += _read_first_lines(view["docs"], vault_cmd)
    if view["tests"]:
        required += ["## Tests"] + [f"- {item}" for item in view["tests"]]
    required += _e2e_lines(view["e2e"], role)
    for summary_limit, max_decisions, files_limit, goal_limit in _STAGES:
        lines = header + ["## Goal", _cut(view["goal"], goal_limit), "## Constraints"]
        lines += [f"- {item}" for item in view["constraints"]] or ["- (none)"]
        if view["acceptance"]:
            lines.append("## Acceptance")
            lines += [f"- {item}" for item in view["acceptance"]]
        lines += required
        lines.append("## Relevant decisions (do not contradict)")
        lines += _decision_lines(view["decisions"], max_decisions, summary_limit)
        lines.append("## Files")
        lines += _file_lines(view["files"], files_limit)
        lines += protocol
        text = "\n".join(lines) + "\n"
        if len(text.encode("utf-8")) <= CARD_LIMIT:
            return text
    raise TaskCardError(
        f"task card exceeds {CARD_LIMIT} bytes even after degradation; "
        "shorten constraints, acceptance, docs, tests or e2e"
    )


def build_card(root, task_id) -> str:
    """Deterministic compact card for a task, rebuilt from the vault on every call.

    A decision linked to the task is listed only while it is accepted: one that was proposed
    when the task was created, and is not accepted now, is left out of the card.
    """
    note = _task_note(root, task_id)
    meta = note["meta"]
    sections = _sections(note["body"])
    decisions = []
    for link in meta.get("decisions") or []:
        match = _ADR_ID.search(str(link))
        if not match:
            continue
        try:
            record = _decision_record(vault.get_note(root, match.group(0)))
        except vault.VaultError:
            continue
        if record["status"] == "accepted":
            decisions.append(record)
    view = _view(
        meta["id"], meta.get("title"), meta.get("platform"), meta.get("role"),
        meta.get("model"), meta.get("effort"),
        "\n".join(sections.get("Goal", [])).strip(),
        _items(sections.get("Constraints", [])),
        _items(sections.get("Acceptance", [])),
        _items(sections.get("Files", [])),
        decisions,
        docs=_items(sections.get("Docs", [])),
        tests=_items(sections.get("Tests", [])),
        e2e="\n".join(sections.get("E2E", [])).strip() or None,
    )
    return _render(view, vault_command(root))


# ---------------------------------------------------------------------------
# Task lifecycle
# ---------------------------------------------------------------------------

def create_task(root, title, goal, *, platform, role="subagent", files=None,
                constraints=None, acceptance=None, branch=None, resolve_model=True,
                registry=None, docs=None, tests=None, e2e=None) -> dict:
    title_s = _require_text(title, "title")
    goal_s = _require_text(goal, "goal")
    platform = _check_platform(platform)
    role = _check_role(role)
    file_items = _str_list(files, "files")
    constraint_items = _str_list(constraints, "constraints")
    acceptance_items = _str_list(acceptance, "acceptance")
    doc_items = doc_refs(root, docs)  # checked before anything is written
    test_items = _str_list(tests, "tests")
    e2e_text = _e2e_text(e2e)
    e2e_reason(e2e_text)  # a bare "none" is refused here

    model = effort = None
    if resolve_model:
        reg = registry if registry is not None else model_registry
        resolved = reg.resolve(platform, role, root=root)
        model, effort = resolved["model"], resolved["effort"]

    vault.init_vault(root)
    decisions = _relevant_decisions(root, title_s, goal_s)
    # Size-check with the real layout before anything is written.
    _render(_view(PLACEHOLDER_ID, title_s, platform, role, model, effort, goal_s,
                  constraint_items, acceptance_items, file_items, decisions,
                  docs=doc_items, tests=test_items, e2e=e2e_text), vault_command(root))

    body = _task_body(goal_s, constraint_items, acceptance_items, file_items,
                      docs=doc_items, tests=test_items, e2e=e2e_text)
    path = vault.write_note(
        root, "task", title_s, body, platform=platform, role=role, model=model,
        effort=effort, branch=branch, decisions=[d["link"] for d in decisions],
    )
    match = _TASK_ID.match(path.name)
    if not match:
        raise TaskCardError(f"unexpected task file name: {path.name}")
    task_id = match.group(0)
    vault.append_log(root, f"{task_id} created: {title_s}", agent=ORCHESTRATOR, platform=platform)
    card = build_card(root, task_id)
    return {
        "task_id": task_id,
        "path": str(path),
        "card": card,
        "bytes": len(card.encode("utf-8")),
        "decisions": [{"id": d["id"], "title": d["title"], "status": d["status"]}
                      for d in decisions],
    }


def start_task(root, task_id, *, session_id=None) -> None:
    meta = _task_note(root, task_id)["meta"]
    if meta.get("status") == "done":
        raise TaskCardError(f"{task_id} is already done")
    fields = {"status": "doing"}
    if session_id:
        fields["session_id"] = session_id
    vault.update_note(root, task_id, **fields)
    vault.append_log(root, f"{task_id} started", agent=ORCHESTRATOR,
                     platform=meta.get("platform"), session_id=session_id)


def _not_done(task_id: str, verdict: dict | None) -> TaskCardError:
    problem = "E2E not reported: no E2E result was given" if verdict is None else e2e_problem(verdict)
    return TaskCardError(
        f"{task_id} is not done: {problem}. Give the Worker's final reply with --report-file "
        "(its last line must be E2E: passed), or close the task with --status blocked")


def finish_task(root, task_id, *, status="done", summary=None, e2e=None, report=None) -> None:
    """Close a task. ``done`` needs a passed E2E result (or none required) for subagent tasks.

    ``report`` is the Worker's final reply (its E2E line is read); ``e2e`` is the E2E status as
    text (``passed``, ``failed - <reason>`` or ``not run - <reason>``). Give at most one. A
    refused ``done`` changes nothing. ``blocked`` is always allowed and records the result.
    """
    if status not in ("done", "blocked"):
        raise TaskCardError("status must be done or blocked")
    if e2e is not None and report is not None:
        raise TaskCardError("give the E2E status (e2e) or the Worker's reply (report), not both")
    note = _task_note(root, task_id)
    meta = note["meta"]
    scenario = "\n".join(_sections(note["body"]).get("E2E", [])).strip() or None
    reason = e2e_reason(scenario)
    subagent = meta.get("role") == SUBAGENT_ROLE
    verdict = None
    if e2e is not None:
        parsed = parse_e2e_text(e2e)
        verdict = _resolve_verdict(parsed["status"], parsed["detail"], scenario)
    elif report is not None:
        verdict = e2e_verdict(report, scenario)
    if status == "done":
        if subagent and verdict is None:
            if reason is None:
                raise _not_done(task_id, None)
            verdict = {"status": "not_required", "detail": one_line(reason, E2E_DETAIL_LIMIT)}
        if verdict is not None:
            if subagent:
                refused = verdict["status"] not in E2E_PASSING
            else:
                refused = verdict["status"] in ("failed", "not_run")
            if refused:
                raise _not_done(task_id, verdict)
    body = note["body"]
    if summary is not None and _flat(summary):
        body = _replace_notes(body, f"**{status}:** {summary.strip()}")
    if verdict is not None:
        body = _replace_notes(_drop_e2e_notes(body), f"**E2E:** {_e2e_label(verdict)}")
    fields = {"status": status}
    if body != note["body"]:
        fields["body"] = body
    vault.update_note(root, task_id, **fields)
    log = f"{task_id} {status}" + (": " + _flat(summary) if summary else "")
    if verdict is not None:
        log += f" [E2E {_e2e_label(verdict)}]"
    vault.append_log(root, log, agent=ORCHESTRATOR, platform=meta.get("platform"))


# ---------------------------------------------------------------------------
# Inbox review
# ---------------------------------------------------------------------------

def review_inbox(root) -> list[dict]:
    rows = []
    for item in vault.inbox_list(root):
        text = Path(item["path"]).read_text(encoding="utf-8")
        _, body = vault.parse_note(text)
        rows.append({
            "name": item["name"],
            "proposed_kind": item.get("proposed_kind"),
            "title": item.get("title"),
            "agent": item.get("agent"),
            "platform": item.get("platform"),
            "target": item.get("target"),
            "preview": _cut(_flat(body), PREVIEW_CHARS),
        })
    return rows


def apply_review(root, decisions) -> dict:
    """Promote or reject inbox items. Each item's failure is collected, not raised."""
    result = {"promoted": 0, "rejected": 0, "created": [], "errors": []}
    for item in decisions or []:
        name = item.get("name") if isinstance(item, dict) else None
        action = item.get("action") if isinstance(item, dict) else None
        try:
            if not name:
                raise TaskCardError("name is required")
            if action == "promote":
                path = vault.promote(root, name, kind=item.get("kind"), title=item.get("title"))
                result["promoted"] += 1
                match = re.match(r"(ADR|T)-\d{4,}", Path(path).name)
                if match:
                    result["created"].append(match.group(0))
            elif action == "reject":
                vault.reject(root, name, item.get("reason"))
                result["rejected"] += 1
            else:
                raise TaskCardError(f"unknown action: {action!r}")
        except (vault.VaultError, TaskCardError, OSError) as exc:
            result["errors"].append({"name": name, "error": str(exc)})
    if result["promoted"]:
        vault.write_memory_index(root)
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _emit(args, payload, text: str) -> None:
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        print(text, end="" if text.endswith("\n") else "\n")


def _cmd_new(args, root):
    result = create_task(
        root, args.title, args.goal, platform=args.platform, role=args.role,
        files=args.file, constraints=args.constraint, acceptance=args.accept,
        resolve_model=not args.no_model, docs=args.doc, tests=args.test, e2e=args.e2e,
    )
    _emit(args, result, result["card"])


def _cmd_card(args, root):
    card = build_card(root, args.id)
    _emit(args, {"task_id": args.id, "card": card, "bytes": len(card.encode("utf-8"))}, card)


def _cmd_start(args, root):
    start_task(root, args.id, session_id=args.session_id)
    _emit(args, {"task_id": args.id, "status": "doing"}, f"{args.id} doing")


def _read_report(path: str | None) -> str | None:
    if path is None:
        return None
    if path == "-":
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskCardError(f"cannot read --report-file {path}: {exc}") from None


def _cmd_finish(args, root):
    finish_task(root, args.id, status=args.status, summary=args.summary, e2e=args.e2e,
                report=_read_report(args.report_file))
    _emit(args, {"task_id": args.id, "status": args.status}, f"{args.id} {args.status}")


def _cmd_review(args, root):
    rows = review_inbox(root)
    lines = [
        f"{r['name']}  [{r['proposed_kind']}] {r['title'] or ''}  "
        f"agent={r['agent']} platform={r['platform'] or '-'}\n    {r['preview']}"
        for r in rows
    ]
    _emit(args, rows, "\n".join(lines) if lines else "inbox is empty")


def _cmd_apply(action):
    def run(args, root):
        item = {"name": args.name, "action": action, "kind": getattr(args, "kind", None),
                "title": getattr(args, "title", None), "reason": getattr(args, "reason", None)}
        result = apply_review(root, [item])
        if result["errors"]:
            raise TaskCardError(result["errors"][0]["error"])
        done_word = "promoted" if action == "promote" else "rejected"
        _emit(args, result, f"{done_word} {args.name}" + (
            f" -> {', '.join(result['created'])}" if result["created"] else ""))
    return run


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="task_card.py", description="Compact subagent task cards")
    parser.add_argument("--root", default=None, help="project root (default: cwd)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    shared = argparse.ArgumentParser(add_help=False)
    # SUPPRESS keeps values given before the command when these are omitted after it.
    shared.add_argument("--root", default=argparse.SUPPRESS, help="project root (default: cwd)")
    shared.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("new", parents=[shared], help="create a task and print its card")
    p.add_argument("--title", required=True)
    p.add_argument("--goal", required=True)
    p.add_argument("--platform", required=True, choices=model_registry.PLATFORMS)
    p.add_argument("--role", default="subagent", choices=model_registry.ROLES)
    p.add_argument("--file", action="append", default=None)
    p.add_argument("--constraint", action="append", default=None)
    p.add_argument("--accept", action="append", default=None)
    p.add_argument("--doc", action="append", default=None,
                   help="vault id (ADR-0001) or project-relative .md path the worker reads first")
    p.add_argument("--test", action="append", default=None,
                   help="a test the worker writes and runs (repeatable)")
    p.add_argument("--e2e", default=None,
                   help="end-to-end scenario the worker runs as a user would, or none: <reason>")
    p.add_argument("--no-model", dest="no_model", action="store_true",
                   help="skip model registry resolution")
    p.set_defaults(func=_cmd_new)

    p = sub.add_parser("card", parents=[shared], help="print a task card")
    p.add_argument("id")
    p.set_defaults(func=_cmd_card)

    p = sub.add_parser("start", parents=[shared], help="mark a task doing")
    p.add_argument("id")
    p.add_argument("--session", dest="session_id", default=None)
    p.set_defaults(func=_cmd_start)

    p = sub.add_parser("finish", parents=[shared], help="mark a task done or blocked (done checks E2E)")
    p.add_argument("id")
    p.add_argument("--status", default="done", choices=("done", "blocked"))
    p.add_argument("--summary", default=None)
    p.add_argument("--e2e", default=None,
                   help="E2E status: passed, failed - <reason> or not run - <reason>")
    p.add_argument("--report-file", dest="report_file", default=None,
                   help="file with the Worker's final reply (utf-8); its E2E line is checked; - reads stdin")
    p.set_defaults(func=_cmd_finish)

    p = sub.add_parser("review", parents=[shared], help="list pending inbox items")
    p.set_defaults(func=_cmd_review)

    p = sub.add_parser("promote", parents=[shared], help="promote an inbox item")
    p.add_argument("name")
    p.add_argument("--kind", default=None, choices=("decision", "task"))
    p.add_argument("--title", default=None)
    p.set_defaults(func=_cmd_apply("promote"))

    p = sub.add_parser("reject", parents=[shared], help="reject an inbox item")
    p.add_argument("name")
    p.add_argument("--reason", required=True)
    p.set_defaults(func=_cmd_apply("reject"))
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
    except (TaskCardError, vault.VaultError, model_registry.ModelConfigError) as exc:
        print(f"task card error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
