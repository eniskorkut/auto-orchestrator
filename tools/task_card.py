#!/usr/bin/env python3
"""Compact subagent task cards on top of the per-project vault.

The orchestrator hands each subagent a task card: a small Markdown block of at
most ``CARD_LIMIT`` UTF-8 bytes. Instead of a memory dump, the card points the
subagent at ``tools/vault.py search`` for more context and at the vault inbox
for findings. The orchestrator reviews the inbox and promotes what is kept.

Stdlib only. Errors from the vault and the model registry propagate as
``vault.VaultError`` and ``model_registry.ModelConfigError``; problems specific
to task cards raise ``TaskCardError``.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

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
_PLACEHOLDER_TEXT = frozenset({"", "_pending_", "_TBD_", "_not recorded_", "_none_"})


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


def _task_body(goal: str, constraints: list[str], acceptance: list[str],
               files: list[str]) -> str:
    return "\n\n".join([
        "## Goal\n\n" + goal.strip(),
        "## Constraints\n\n" + _bullets_md(constraints),
        "## Acceptance\n\n" + _bullets_md(acceptance),
        "## Files\n\n" + _bullets_md(files),
        "## Notes\n\n_none_",
    ])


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
    """Decisions relevant to the task, accepted ones first.

    ``vault.search`` ANDs every token, so the full title+goal query rarely hits.
    Each keyword is searched on its own as well and hits are ranked by how many
    queries matched them. Proposed decisions are used only when no accepted one
    matches.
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
    chosen = accepted or [h for h in ranked if h["status"] == "proposed"]
    return [_decision_record(vault.get_note(root, h["id"])) for h in chosen[:SEARCH_LIMIT]]


def _task_note(root, task_id: str) -> dict:
    note = vault.get_note(root, task_id)
    if note["meta"].get("type") != "task":
        raise TaskCardError(f"{task_id} is not a task")
    return note


# ---------------------------------------------------------------------------
# Card rendering
# ---------------------------------------------------------------------------

def _view(task_id, title, platform, role, model, effort, goal, constraints,
          acceptance, files, decisions) -> dict:
    return {
        "id": task_id, "title": _flat(title), "platform": str(platform or "-"),
        "role": role or "subagent", "model": model, "effort": effort,
        "goal": _flat(goal), "constraints": constraints, "acceptance": acceptance,
        "files": files, "decisions": decisions,
    }


def _decision_lines(decisions: list[dict], max_decisions, summary_limit: int) -> list[str]:
    if not decisions:
        return ["- none recorded"]
    shown = decisions if max_decisions is None else decisions[:max_decisions]
    out = []
    for d in shown:
        tag = "" if d["status"] == "accepted" else " (proposed)"
        title = _cut(d["title"], DECISION_TITLE_MAX_CHARS)
        out.append(f"- {d['id']} {title}{tag}: {_cut(d['summary'], summary_limit)}")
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


def _render(view: dict) -> str:
    platform = view["platform"]
    protocol = [
        "## Memory protocol",
        '- More context: python tools/vault.py search "<query>" --json',
        "- Record findings/decisions ONLY via: python tools/vault.py inbox-add"
        f' --agent <you> --platform {platform} --title "..." (body on stdin)',
        "- Never edit .vault/decisions or .vault/tasks directly.",
    ]
    header = [
        f"# {view['id']} {view['title']}",
        f"platform: {platform} · role: {view['role']} · model: {view['model'] or '-'}"
        f" · effort: {view['effort'] or '-'}",
    ]
    for summary_limit, max_decisions, files_limit, goal_limit in _STAGES:
        lines = header + ["## Goal", _cut(view["goal"], goal_limit), "## Constraints"]
        lines += [f"- {item}" for item in view["constraints"]] or ["- (none)"]
        if view["acceptance"]:
            lines.append("## Acceptance")
            lines += [f"- {item}" for item in view["acceptance"]]
        lines.append("## Relevant decisions (do not contradict)")
        lines += _decision_lines(view["decisions"], max_decisions, summary_limit)
        lines.append("## Files")
        lines += _file_lines(view["files"], files_limit)
        lines += protocol
        text = "\n".join(lines) + "\n"
        if len(text.encode("utf-8")) <= CARD_LIMIT:
            return text
    raise TaskCardError(
        f"task card exceeds {CARD_LIMIT} bytes even after degradation; shorten constraints or acceptance"
    )


def build_card(root, task_id) -> str:
    """Deterministic compact card for a task, rebuilt from the vault on every call."""
    note = _task_note(root, task_id)
    meta = note["meta"]
    sections = _sections(note["body"])
    decisions = []
    for link in meta.get("decisions") or []:
        match = _ADR_ID.search(str(link))
        if not match:
            continue
        try:
            decisions.append(_decision_record(vault.get_note(root, match.group(0))))
        except vault.VaultError:
            continue
    view = _view(
        meta["id"], meta.get("title"), meta.get("platform"), meta.get("role"),
        meta.get("model"), meta.get("effort"),
        "\n".join(sections.get("Goal", [])).strip(),
        _items(sections.get("Constraints", [])),
        _items(sections.get("Acceptance", [])),
        _items(sections.get("Files", [])),
        decisions,
    )
    return _render(view)


# ---------------------------------------------------------------------------
# Task lifecycle
# ---------------------------------------------------------------------------

def create_task(root, title, goal, *, platform, role="subagent", files=None,
                constraints=None, acceptance=None, branch=None, resolve_model=True,
                registry=None) -> dict:
    title_s = _require_text(title, "title")
    goal_s = _require_text(goal, "goal")
    platform = _check_platform(platform)
    role = _check_role(role)
    file_items = _str_list(files, "files")
    constraint_items = _str_list(constraints, "constraints")
    acceptance_items = _str_list(acceptance, "acceptance")

    model = effort = None
    if resolve_model:
        reg = registry if registry is not None else model_registry
        resolved = reg.resolve(platform, role, root=root)
        model, effort = resolved["model"], resolved["effort"]

    vault.init_vault(root)
    decisions = _relevant_decisions(root, title_s, goal_s)
    # Size-check with the real layout before anything is written.
    _render(_view(PLACEHOLDER_ID, title_s, platform, role, model, effort, goal_s,
                  constraint_items, acceptance_items, file_items, decisions))

    body = _task_body(goal_s, constraint_items, acceptance_items, file_items)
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


def finish_task(root, task_id, *, status="done", summary=None) -> None:
    if status not in ("done", "blocked"):
        raise TaskCardError("status must be done or blocked")
    note = _task_note(root, task_id)
    meta = note["meta"]
    fields = {"status": status}
    if summary is not None and _flat(summary):
        text = summary.strip()
        fields["body"] = _replace_notes(note["body"], f"**{status}:** {text}")
    vault.update_note(root, task_id, **fields)
    vault.append_log(root, f"{task_id} {status}" + (": " + _flat(summary) if summary else ""),
                     agent=ORCHESTRATOR, platform=meta.get("platform"))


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
        resolve_model=not args.no_model,
    )
    _emit(args, result, result["card"])


def _cmd_card(args, root):
    card = build_card(root, args.id)
    _emit(args, {"task_id": args.id, "card": card, "bytes": len(card.encode("utf-8"))}, card)


def _cmd_start(args, root):
    start_task(root, args.id, session_id=args.session_id)
    _emit(args, {"task_id": args.id, "status": "doing"}, f"{args.id} doing")


def _cmd_finish(args, root):
    finish_task(root, args.id, status=args.status, summary=args.summary)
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

    p = sub.add_parser("finish", parents=[shared], help="mark a task done or blocked")
    p.add_argument("id")
    p.add_argument("--status", default="done", choices=("done", "blocked"))
    p.add_argument("--summary", default=None)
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
