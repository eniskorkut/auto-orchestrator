"""Pure helpers that merge Claude Code hook handlers into a settings JSON text.

No file I/O and no CLI here: the installer reads and writes the file.
Only handlers that call tools/hook_bridge.py with the ``claude`` platform are
ours; every other key, event, group and handler of the user is kept as is.
"""
from __future__ import annotations

import json

SETTINGS_RELATIVE = ".claude/settings.local.json"
EVENTS = ("SessionStart", "SubagentStart", "SubagentStop", "SessionEnd")
_TIMEOUT_SECONDS = 5


class ClaudeHooksError(ValueError):
    """The existing settings cannot be merged safely; the file must not be rewritten."""


def _parse(existing: str | None) -> dict:
    if existing is None or not existing.strip():
        return {}
    try:
        data = json.loads(existing)
    except ValueError as exc:
        raise ClaudeHooksError("Claude settings are not valid JSON") from exc
    if not isinstance(data, dict):
        raise ClaudeHooksError("Claude settings top level must be an object")
    hooks = data.get("hooks")
    if "hooks" in data and not isinstance(hooks, dict):
        raise ClaudeHooksError("Claude settings 'hooks' must be an object")
    for event in EVENTS:
        if isinstance(hooks, dict) and event in hooks and not isinstance(hooks[event], list):
            raise ClaudeHooksError(f"Claude settings hook event {event} must be a list")
    return data


def _is_ours(handler: object) -> bool:
    if not isinstance(handler, dict):
        return False
    args = handler.get("args")
    if not isinstance(args, list) or len(args) < 2:
        return False
    first, second = args[0], args[1]
    if not isinstance(first, str) or second != "claude":
        return False
    return first.replace("\\", "/").endswith("hook_bridge.py")


def _strip_ours(groups: list) -> tuple[list, bool]:
    """Return the groups without our handlers and whether anything was removed."""
    kept: list = []
    removed = False
    for group in groups:
        handlers = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(handlers, list):
            kept.append(group)
            continue
        own = [h for h in handlers if _is_ours(h)]
        if not own:
            kept.append(group)
            continue
        removed = True
        rest = [h for h in handlers if not _is_ours(h)]
        if rest:
            kept.append({**group, "hooks": rest})
        # A group that only held our handlers disappears.
    return kept, removed


def _dump(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def merged(existing: str | None, python: str, bridge: str, root: str) -> str:
    """Return the settings text with one matcher-less group per event for our bridge."""
    data = _parse(existing)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    handler = {
        "type": "command",
        "command": python,
        "args": [bridge, "claude", "--root", root],
        "timeout": _TIMEOUT_SECONDS,
    }
    for event in EVENTS:
        groups, _ = _strip_ours(list(hooks.get(event, [])))
        groups.append({"hooks": [dict(handler)]})
        hooks[event] = groups
    data["hooks"] = hooks
    return _dump(data)


def removed(existing: str) -> str | None:
    """Return the settings text without our handlers, or None when nothing is left."""
    data = _parse(existing)
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        for event in list(hooks.keys()):
            groups = hooks[event]
            if not isinstance(groups, list):
                continue
            kept, changed = _strip_ours(groups)
            if not changed:
                continue
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
        if not hooks and "hooks" in data:
            # Only drop the object when our removal emptied it.
            if _had_our_events(existing):
                del data["hooks"]
    if not data:
        return None
    return _dump(data)


def _had_our_events(existing: str) -> bool:
    """True when the original text contained at least one of our handlers."""
    data = json.loads(existing)
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(handlers, list) and any(_is_ours(h) for h in handlers):
                return True
    return False


def installed(existing: str | None) -> bool:
    """True when every one of the four events has one of our handlers."""
    try:
        data = _parse(existing)
    except ClaudeHooksError:
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for event in EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            return False
        found = False
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(handlers, list) and any(_is_ours(h) for h in handlers):
                found = True
                break
        if not found:
            return False
    return True
