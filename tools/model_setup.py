#!/usr/bin/env python3
"""Choose orchestrator and subagent models per platform (stdlib only).

Interactive (needs a terminal)::

    python tools/model_setup.py [--root PATH] [--scope global|project] [--platform NAME]

Inspect the effective config and the lock state (read-only, no CLI is run)::

    python tools/model_setup.py --show [--root PATH]

Scripted (works without a terminal, e.g. from an IDE agent)::

    python tools/model_setup.py --set codex.subagent=gpt-6-luna:max --set claude.subagent=haiku:medium
    python tools/model_setup.py --unset codex.subagent --check --json

Every value is validated against the platform's own model list before it is
written. Invalid values are refused and nothing is written; unverified values
(CLI missing or not signed in) are saved with a warning. Choices can be changed
at any time: a stale lock entry is re-checked automatically on the next dispatch.
"""
from __future__ import annotations

import argparse
import json
import sys

try:
    from tools import model_registry as registry
except ModuleNotFoundError:
    import model_registry as registry  # type: ignore

ModelConfigError = registry.ModelConfigError
emit = registry.emit

# Sentinel for "the user pressed enter: keep the current value".
_KEEP = object()


def _err(text: str) -> None:
    print(text, file=sys.stderr)


def parse_assignment(text: str) -> tuple:
    """Parse ``platform.role=model[:effort]``; effort is split off only when valid."""
    if "=" not in text:
        raise ModelConfigError(f"--set expects platform.role=model[:effort], got {text!r}")
    key, value = text.split("=", 1)
    platform, role = _parse_key(key)
    value = value.strip()
    effort = None
    if ":" in value:
        head, tail = value.rsplit(":", 1)
        if tail in registry.EFFORTS:
            value, effort = head, tail
    if not value:
        raise ModelConfigError(f"--set {text!r} has no model id")
    return platform, role, value, effort


def _parse_key(text: str) -> tuple:
    if "." not in text:
        raise ModelConfigError(f"expected platform.role, got {text!r}")
    platform, role = (part.strip() for part in text.split(".", 1))
    registry._check_platform(platform)
    registry._check_role(role)
    return platform, role


def resolve_scope(scope, root, home) -> tuple:
    """Return ``(scope, config_path)``; project scope needs a root."""
    if scope is None:
        scope = "project" if root else "global"
    if scope == "project":
        if root is None:
            raise ModelConfigError("--scope project needs --root")
        return scope, registry.project_config_path(root)
    return "global", registry.global_config_path(home)


def _catalog_cache(runner, which):
    cache: dict = {}

    def get(platform):
        if platform not in cache:
            cache[platform] = registry.list_models(platform, runner=runner, which=which)
        return cache[platform]

    return get


def _set_data(data: dict, platform: str, role: str, entry: dict | None) -> None:
    if entry is None:
        roles = data.get(platform, {})
        roles.pop(role, None)
        if not roles:
            data.pop(platform, None)
    else:
        data.setdefault(platform, {})[role] = entry


def plan_noninteractive(path, sets, unsets, *, runner=None, which=None) -> tuple:
    """Validate --set/--unset against ``path`` without writing. Returns ``(data, warnings)``.

    Raises ModelConfigError on the first invalid assignment.
    """
    data = registry.read_scope(path)
    catalog_for = _catalog_cache(runner, which)
    warnings = []
    for item in sets:
        platform, role, model, effort = parse_assignment(item)
        entry = {"model": model, "effort": effort}
        status, reason = registry.classify(entry, catalog_for(platform))
        if status == "invalid":
            raise ModelConfigError(f"{platform}.{role}: {reason}")
        if status == "unverified":
            warnings.append(f"{platform}.{role} saved as unverified: {reason}")
        _set_data(data, platform, role, entry)
    for item in unsets:
        platform, role = _parse_key(item)
        _set_data(data, platform, role, None)
    return data, warnings


def plan_change(path, platform: str, role: str, model, effort, catalog: dict) -> tuple:
    """Plan one choice in one scope file without writing. Returns ``(data, status, reason)``.

    ``model=None`` removes the role from that file. A model classified ``invalid``
    raises ModelConfigError and nothing is planned; the caller writes with
    registry.write_scope.
    """
    registry._check_platform(platform)
    registry._check_role(role)
    data = registry.read_scope(path)
    if model is None:
        _set_data(data, platform, role, None)
        return data, "removed", ""
    entry = {"model": model, "effort": effort}
    status, reason = registry.classify(entry, catalog)
    if status == "invalid":
        raise ModelConfigError(f"{platform}.{role}: {reason}")
    _set_data(data, platform, role, entry)
    return data, status, reason


def apply_noninteractive(path, sets, unsets, *, runner=None, which=None, quiet=False, dry_run=False) -> int:
    """Apply --set/--unset to one scope file. Validates everything before writing."""
    say = _err if quiet else emit
    try:
        data, warnings = plan_noninteractive(path, sets, unsets, runner=runner, which=which)
    except ModelConfigError as exc:
        _err(f"error: {exc}")
        _err("nothing was written")
        return 2
    for warning in warnings:
        say(f"warning: {warning}")
    if dry_run:
        say(f"dry run: would write {path}")
        return 0
    registry.write_scope(path, data)
    say(f"wrote {path}")
    return 0


def _describe(index: int, item: dict) -> str:
    efforts = ", ".join(item["efforts"]) if item["efforts"] else "unknown"
    extra = []
    if item["default_effort"]:
        extra.append(f"default {item['default_effort']}")
    if item["fixed_effort"]:
        extra.append("effort is part of the id" if item["efforts"] else "fixed profile")
    suffix = f" [{'; '.join(extra)}]" if extra else ""
    return f"  {index}. {item['id']} ({item['display']}) efforts: {efforts}{suffix}"


def _print_catalog(platform: str, catalog: dict) -> None:
    emit("")
    emit(f"== {platform}: {catalog['status']} - {catalog['detail']}")
    if catalog["models"]:  # claude without its CLI lists the aliases too (they stay unverified)
        for index, item in enumerate(catalog["models"], start=1):
            emit(_describe(index, item))
    else:
        emit("  no model list available; you can still type a model id (saved as unverified)")


def _pick_model(raw: str, catalog: dict):
    if raw.isdigit():
        models = catalog.get("models") or []
        index = int(raw)
        if 1 <= index <= len(models):
            return models[index - 1]["id"]
        return None
    return raw


def _ask_model(label, catalog, current, input_fn, emit_fn):
    """Return the model id, ``None`` to clear the value, or ``_KEEP``."""
    keep = f"keep {current['model']}" if current else "skip"
    while True:
        raw = input_fn(f"  {label} [number or id; blank={keep}; - = clear]: ").strip()
        if not raw:
            return _KEEP
        if raw == "-":
            return None
        model = _pick_model(raw, catalog)
        if model is None:
            emit_fn("  no model with that number; enter a number from the list or a model id")
            continue
        status, reason = registry.classify({"model": model, "effort": None}, catalog)
        if status == "invalid":
            emit_fn(f"  invalid: {reason}")
            continue
        if status == "unverified":
            emit_fn(f"  note: {reason}")
        return model


def _ask_effort(label, model, catalog, current, input_fn, emit_fn):
    """Return the effort (or None). Fixed-effort ids and profiles never ask."""
    found = registry._find_model(catalog, model)
    if found is not None and found["fixed_effort"]:
        if found["efforts"]:
            emit_fn(f"  {label}: effort is part of the model id {model!r}; nothing to choose")
        else:
            emit_fn(f"  {label}: this profile has a fixed effort; nothing to choose")
        return None
    if found is not None and found["efforts"]:
        allowed = found["efforts"]
    elif found is None:
        allowed = list(registry.EFFORTS)
    else:
        allowed = None
    hint = ", ".join(allowed) if allowed else "any value (not checkable)"
    same_model = current is not None and current["model"] == model
    keep_effort = current["effort"] if same_model else None
    blank = f"keep {keep_effort}" if keep_effort else "none"
    while True:
        raw = input_fn(f"  {label} effort [{hint}; blank={blank}; - = none]: ").strip()
        if not raw:
            effort = keep_effort
        elif raw == "-":
            effort = None
        else:
            effort = raw
        status, reason = registry.classify({"model": model, "effort": effort}, catalog)
        if status == "invalid":
            emit_fn(f"  invalid: {reason}")
            continue
        if status == "unverified":
            emit_fn(f"  note: {reason}")
        return effort


def run_wizard(*, path, root=None, home=None, runner=None, which=None, input_fn=input, platforms=None) -> bool:
    """Ask every platform/role (or only ``platforms``). Returns True when the scope file was written."""
    data = registry.read_scope(path)
    current = registry.load_config(root=root, home=home)
    selected = list(platforms) if platforms else list(registry.PLATFORMS)
    emit("current settings (effective; lock state from the last check):")
    emit(registry.render_status(registry.status_rows(root=root, home=home), show_unset=True))
    changed = False
    for platform in selected:
        catalog = registry.list_models(platform, runner=runner, which=which)
        _print_catalog(platform, catalog)
        for role in registry.ROLES:
            label = f"{platform} {role}"
            cur = current.get(platform, {}).get(role)
            choice = _ask_model(label, catalog, cur, input_fn, emit)
            if choice is _KEEP:
                continue
            if choice is None:
                if role in data.get(platform, {}):
                    _set_data(data, platform, role, None)
                    changed = True
                    emit(f"  cleared {label} in {path}")
                continue
            effort = _ask_effort(label, choice, catalog, cur, input_fn, emit)
            entry = {"model": choice, "effort": effort}
            if data.get(platform, {}).get(role) != entry:
                _set_data(data, platform, role, entry)
                changed = True
    if not changed:
        emit("no changes made")
        return False
    answer = input_fn(f"Save to {path}? [Y/n]: ").strip().lower()
    if answer in ("n", "no"):
        emit("nothing was written")
        return False
    registry.write_scope(path, data)
    emit(f"wrote {path}")
    return True


def _ask_scope(input_fn, emit_fn) -> str:
    while True:
        raw = input_fn("Scope: [1] global (all projects)  [2] this project only [1]: ").strip().lower()
        if raw in ("", "1", "g", "global"):
            return "global"
        if raw in ("2", "p", "project"):
            return "project"
        emit_fn("  enter 1 or 2")


def interactive_setup(*, root=None, home=None, scope=None, platforms=None, runner=None, which=None,
                      input_fn=input) -> bool:
    """Wizard entry point shared by model_setup and the installers.

    Asks for the scope when a project root is known and no scope was given.
    End of input (EOF, e.g. stdin redirected from NUL) is not an error: the wizard
    is skipped, nothing is written and False is returned. Ctrl+C still propagates.
    """
    try:
        if scope is None and root is not None:
            scope = _ask_scope(input_fn, emit)
        scope, path = resolve_scope(scope, root, home)
        return run_wizard(path=path, root=root, home=home, runner=runner, which=which,
                          input_fn=input_fn, platforms=platforms)
    except EOFError:
        emit("model wizard skipped: there is no input. Choose models later with: "
             "python tools/model_setup.py [--root PATH]")
        return False


def _stdin_is_tty() -> bool:
    stream = sys.stdin
    return stream is not None and bool(getattr(stream, "isatty", lambda: False)())


def main(argv=None, *, runner=None, which=None, input_fn=None) -> int:
    parser = argparse.ArgumentParser(description="Choose orchestrator and subagent models per platform.")
    parser.add_argument("--set", action="append", default=[], metavar="PLATFORM.ROLE=MODEL[:EFFORT]")
    parser.add_argument("--unset", action="append", default=[], metavar="PLATFORM.ROLE")
    parser.add_argument("--scope", choices=("global", "project"))
    parser.add_argument("--root", help="project root (project scope and overrides)")
    parser.add_argument("--home", help="home directory for the global config")
    parser.add_argument("--platform", choices=registry.PLATFORMS,
                        help="interactive only: edit this platform's roles")
    parser.add_argument("--show", action="store_true",
                        help="print the effective config and lock status table (read-only)")
    parser.add_argument("--check", action="store_true", help="run model_registry check afterwards")
    parser.add_argument("--json", action="store_true", help="print the check result as JSON")
    args = parser.parse_args(argv)

    try:
        if args.show:
            emit(registry.render_status(registry.status_rows(root=args.root, home=args.home)))
            return 0
        scripted = bool(args.set or args.unset)
        if scripted and args.platform:
            raise ModelConfigError("--platform only applies to the interactive wizard; name the platform in --set")
        if scripted:
            scope, path = resolve_scope(args.scope, args.root, args.home)
            code = apply_noninteractive(path, args.set, args.unset, runner=runner, which=which,
                                        quiet=args.json)
            if code != 0:
                return code
        elif not args.check and not args.json:
            if input_fn is None:
                if not _stdin_is_tty():
                    _err("interactive setup needs a terminal, so nothing was changed.")
                    _err("  inspect:  python tools/model_setup.py --show [--root PATH]")
                    _err("  change:   python tools/model_setup.py --set platform.role=model[:effort] "
                         "[--scope project --root PATH]")
                    _err("  or run the wizard in a terminal.")
                    return 1
                input_fn = input
            interactive_setup(root=args.root, home=args.home, scope=args.scope,
                              platforms=[args.platform] if args.platform else None,
                              runner=runner, which=which, input_fn=input_fn)
    except ModelConfigError as exc:
        _err(f"error: {exc}")
        return 2

    if not scripted or args.check:
        results = registry.check(root=args.root, home=args.home, runner=runner, which=which)
        if args.json:
            emit(json.dumps(results, indent=2, ensure_ascii=True))
        elif results:
            emit("")
            emit(registry.render_check(results, color=registry.use_color()))
        else:
            emit("no models configured")
        return registry.check_exit_code(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
