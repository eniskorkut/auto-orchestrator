#!/usr/bin/env python3
"""Opt-in Git post-commit and post-merge hook that refreshes the code graph.

Implements the hook part of ADR-0001. The hook runs the incremental
``code_graph.py update --if-consented`` in the foreground, skips silently when
Python 3.11+ or the CLI is missing, and never fails a commit or a merge. User
content in the hook files is preserved byte for byte; only the managed block is
replaced.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

BEGIN = "# auto-orchestrator:code-graph:begin"
END = "# auto-orchestrator:code-graph:end"
NAMES = ("post-commit", "post-merge")
POSIX_SHELLS = ("sh", "bash", "dash", "ksh", "zsh")
FALLBACK_PYTHONS = ("python3.11", "python3", "python", "py")


def block_body() -> str:
    """The managed block. The interpreter that runs install-hook is tried first (absolute path,
    quoted for POSIX sh), so a GUI git client with a bare system Python still finds tree-sitter."""
    python = (sys.executable or "").replace("\\", "/")
    candidates = ([shlex.quote(python)] if python else []) + list(FALLBACK_PYTHONS)
    return "\n".join([
        BEGIN,
        "(",
        "  ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0",
        "  cd \"$ROOT\" || exit 0",
        "  [ -f tools/code_graph.py ] || exit 0",
        "  PY=",
        "  for c in " + " ".join(candidates) + "; do",
        "    if \"$c\" -c \"import sys; sys.exit(sys.version_info < (3, 11))\" >/dev/null 2>&1; then",
        "      PY=$c",
        "      break",
        "    fi",
        "  done",
        "  [ -n \"$PY\" ] || exit 0",
        "  \"$PY\" tools/code_graph.py --root . update --if-consented </dev/null >/dev/null 2>&1 || true",
        ") || true",
        END,
    ])


SHEBANG = "#!/bin/sh\n"
EMPTY_SHELL = ("", "#!/bin/sh", "#!/usr/bin/env sh")
TOP_LEVEL_EXIT = re.compile(r"^exit(\s+\d+)?$")


class HookError(ValueError):
    pass


def hooks_dir(root) -> Path:
    root = Path(root).resolve()
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-path", "hooks"],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HookError("Git repository is unavailable") from exc
    if result.returncode != 0:
        raise HookError("not a Git repository")
    value = result.stdout.strip()
    if not value:
        raise HookError("Git hooks directory is unavailable")
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _read(path: Path) -> str | None:
    """Return the file text with user bytes preserved, or None when missing."""
    if path.is_symlink():
        raise HookError(f"{path.name} hook must not be a symlink")
    if not path.exists():
        return None
    if not path.is_file():
        raise HookError(f"{path.name} hook is not a regular file")
    return path.read_bytes().decode("utf-8", errors="surrogateescape")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        # newline="\n" keeps LF on Windows; Git for Windows runs the hook with sh.
        with open(temporary, "w", encoding="utf-8", errors="surrogateescape",
                  newline="\n") as handle:
            handle.write(text)
        os.chmod(temporary, 0o755)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _check_markers(text: str, name: str) -> None:
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise HookError(f"{name} managed hook markers are inconsistent")


def _check_interpreter(text: str, name: str) -> None:
    """Refuse an existing non-empty hook whose shebang is not a POSIX shell."""
    if not text.strip():
        return
    first = text.split("\n", 1)[0].rstrip("\r \t")
    if not first.startswith("#!"):
        return  # no shebang: treated as sh, as before
    rest = first[2:].strip()
    if not rest:
        raise HookError(f"{name} hook has an empty interpreter line")
    env = re.match(r"^(?:.*[\\/])?env\s+(?:-\S+\s+)*(\S+)", rest)
    if env:
        command = env.group(1)
    else:
        # The path may contain spaces (C:/Program Files/...); options follow " -".
        command = re.match(r"^(.*?)(?:\s+-\S.*)?$", rest).group(1)
    interpreter = re.split(r"[\\/]", command)[-1].lower()
    if interpreter.endswith(".exe"):
        interpreter = interpreter[:-4]
    if interpreter not in POSIX_SHELLS:
        raise HookError(
            f"{name} hook uses interpreter {interpreter or '(none)'!r}, "
            "not a POSIX shell; the graph block would break it")


def _warning(text: str | None) -> str | None:
    """Warn when user code before our block ends with a top-level exit."""
    if not text:
        return None
    prefix = text.split(BEGIN, 1)[0]
    lines = [line.strip() for line in prefix.splitlines() if line.strip()]
    if lines and TOP_LEVEL_EXIT.match(lines[-1]):
        return ("the hook exits before the code-graph block, so the block "
                "will not run")
    return None


def _with_shebang(text: str) -> str:
    """Git for Windows cannot start a hook without a shebang, so add one in front."""
    first = text.split("\n", 1)[0]
    return text if first.startswith("#!") else SHEBANG + text


def _install_text(existing: str | None, name: str) -> tuple[str, str]:
    if existing is None or not existing.strip():
        return "installed", SHEBANG + block_body() + "\n"
    _check_interpreter(existing, name)
    if BEGIN in existing or END in existing:
        _check_markers(existing, name)
        body = block_body()
        updated = _with_shebang(re.sub(re.escape(BEGIN) + r".*?" + re.escape(END),
                                       lambda match: body, existing, flags=re.DOTALL))
        return ("unchanged" if updated == existing else "updated"), updated
    prefix = existing
    if not prefix.endswith("\n"):
        prefix += "\n"
    return "installed", _with_shebang(prefix + block_body() + "\n")


def _uninstall_text(text: str, name: str) -> tuple[str, str | None]:
    if BEGIN not in text and END not in text:
        return "preserved", None
    _check_markers(text, name)
    updated = re.sub(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?",
                     lambda match: "", text, flags=re.DOTALL)
    if updated.strip() in EMPTY_SHELL:
        return "removed", None
    return "updated", updated


def install(root, dry_run=False) -> dict:
    directory = hooks_dir(root)
    plans = []
    for name in NAMES:
        path = directory / name
        existing = _read(path)
        state, updated = _install_text(existing, name)
        plans.append((path, state, updated, existing))
    results = []
    for name, (path, state, updated, existing) in zip(NAMES, plans):
        if state != "unchanged" and not dry_run:
            _write(path, updated)
        shown = f"would-{state}" if dry_run and state != "unchanged" else state
        result = {"name": name, "path": str(path), "state": shown}
        warning = _warning(updated if state != "unchanged" else existing)
        if warning:
            result["warning"] = warning
        results.append(result)
    return {"hooks": results}


def uninstall(root, dry_run=False) -> dict:
    directory = hooks_dir(root)
    plans = []
    for name in NAMES:
        path = directory / name
        text = _read(path)
        if text is None:
            plans.append((path, "missing", None))
            continue
        state, updated = _uninstall_text(text, name)
        plans.append((path, state, updated))
    results = []
    for name, (path, state, updated) in zip(NAMES, plans):
        if state in ("removed", "updated") and not dry_run:
            if updated is None:
                path.unlink()
            else:
                _write(path, updated)
        if dry_run and state in ("removed", "updated"):
            state = f"would-{state}"
        results.append({"name": name, "path": str(path), "state": state})
    return {"hooks": results}


def status(root) -> dict:
    directory = hooks_dir(root)
    results = []
    for name in NAMES:
        path = directory / name
        text = _read(path)
        if text is None:
            state = "missing"
        elif BEGIN in text or END in text:
            _check_markers(text, name)
            state = "installed"
        else:
            state = "unmanaged"
        results.append({"name": name, "path": str(path), "state": state})
    return {"hooks": results}
