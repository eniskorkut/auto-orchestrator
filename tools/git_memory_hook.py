#!/usr/bin/env python3
"""Opt-in Git post-commit memory capture.

The hook is explicitly installed by the user, preserves any existing hook body
byte for byte, and only calls the local universal Teamwork CLI. It never
interpolates user or repository text into a shell command. The managed block
runs in a subshell and never fails a commit, so a missing Python or a failing
capture cannot stop the user's own lines after it.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

BEGIN = "# auto-orchestrator:memory-capture:begin"
END = "# auto-orchestrator:memory-capture:end"
SHEBANG = "#!/bin/sh\n"
# Same candidate list and version check as tools/graph_hook.py. graph_hook is
# not imported: install_global.py ships this module without graph_hook.py, so
# the small amount of shared logic is duplicated on purpose.
FALLBACK_PYTHONS = ("python3.11", "python3", "python", "py")
POSIX_SHELLS = ("sh", "bash", "dash", "ksh", "zsh")
EMPTY_SHELL = ("", "#!/bin/sh", "#!/usr/bin/env sh")
MANAGED = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"(?:\r?\n)?",
                     re.DOTALL)


def block_body() -> str:
    """The managed block (LF only, ends with a newline). The interpreter that
    runs install-hook is tried first, as an absolute path quoted for POSIX sh."""
    python = (sys.executable or "").replace("\\", "/")
    candidates = ([shlex.quote(python)] if python else []) + list(FALLBACK_PYTHONS)
    lines = [
        BEGIN,
        "(",
        "  ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0",
        "  cd \"$ROOT\" || exit 0",
        "  [ -f \"$ROOT/tools/universal_teamwork.py\" ] || exit 0",
        "  PY=",
        "  for c in " + " ".join(candidates) + "; do",
        "    if \"$c\" -c \"import sys; sys.exit(sys.version_info < (3, 11))\" </dev/null >/dev/null 2>&1; then",
        "      PY=$c",
        "      break",
        "    fi",
        "  done",
        "  [ -n \"$PY\" ] || exit 0",
        "  \"$PY\" \"$ROOT/tools/universal_teamwork.py\" --root \"$ROOT\" \\",
        "    --platform \"${AO_PLATFORM:-unknown}\" memory capture </dev/null >/dev/null 2>&1 || true",
        ") || true",
        END,
    ]
    return "\n".join(lines) + "\n"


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


def hook_path(root) -> Path:
    return hooks_dir(root) / "post-commit"


def _read(path: Path) -> str | None:
    """Return the file text with user bytes preserved, or None when missing."""
    if path.is_symlink():
        raise HookError("post-commit hook must not be a symlink")
    if not path.exists():
        return None
    if not path.is_file():
        raise HookError("post-commit hook is not a regular file")
    return path.read_bytes().decode("utf-8", errors="surrogateescape")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (path.stat().st_mode | 0o111) if path.exists() else 0o755
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        # Bytes are written as given, so the block stays LF on Windows too.
        temporary.write_bytes(text.encode("utf-8", errors="surrogateescape"))
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _has_shebang(text: str) -> bool:
    return text.split("\n", 1)[0].startswith("#!")


def _with_shebang(text: str) -> str:
    """Git for Windows cannot start a hook without a shebang line."""
    return text if _has_shebang(text) else SHEBANG + text


def _check_interpreter(text: str) -> None:
    """Refuse an existing hook whose shebang is not a POSIX shell."""
    if not text.strip():
        return
    first = text.split("\n", 1)[0].rstrip("\r \t")
    if not first.startswith("#!"):
        return  # no shebang: it is added in front, the file stays as sh
    rest = first[2:].strip()
    if not rest:
        raise HookError("post-commit hook has an empty interpreter line")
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
            f"post-commit hook uses interpreter {interpreter or '(none)'!r}, "
            "not a POSIX shell; the memory block would break it")


def status(root) -> dict:
    path = hook_path(root)
    if path.is_symlink():
        raise HookError("post-commit hook must not be a symlink")
    if not path.is_file():
        return {"path": str(path), "installed": False, "managed": False}
    text = _read(path)
    return {"path": str(path), "installed": True,
            "managed": BEGIN in text and END in text}


def install(root, *, dry_run=False) -> dict:
    path = hook_path(root)
    existing = _read(path)
    if existing is None or not existing.strip():
        state = "installed"
        updated = SHEBANG + block_body()
    else:
        _check_interpreter(existing)
        if BEGIN in existing or END in existing:
            if existing.count(BEGIN) != 1 or existing.count(END) != 1:
                raise HookError("managed hook markers are inconsistent")
            body = block_body()
            updated = _with_shebang(
                MANAGED.sub(lambda match: body, existing, count=1))
            state = "unchanged" if updated == existing else "updated"
        else:
            prefix = existing if existing.endswith("\n") else existing + "\n"
            updated = _with_shebang(prefix + block_body())
            state = "installed"
    if not dry_run and state != "unchanged":
        _write(path, updated)
    return {"path": str(path), "state": state,
            "installed": True, "managed": True}


def uninstall(root, *, dry_run=False) -> dict:
    path = hook_path(root)
    text = _read(path)
    if text is None:
        return {"path": str(path), "state": "missing", "installed": False}
    if BEGIN not in text and END not in text:
        return {"path": str(path), "state": "preserved",
                "installed": True, "managed": False}
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise HookError("managed hook markers are inconsistent")
    updated = MANAGED.sub(lambda match: "", text, count=1)
    # A file left with only a shebang held nothing but our block: remove it.
    empty = updated.strip() in EMPTY_SHELL
    if not dry_run:
        if empty:
            path.unlink()
        else:
            _write(path, updated)
    return {"path": str(path),
            "state": ("would-remove" if dry_run else "removed")
            if empty else ("would-update" if dry_run else "updated"),
            "installed": not empty,
            "managed": False}
