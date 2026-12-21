#!/usr/bin/env python3
"""Hybrid agent dispatcher: ACP first when a launch command exists, CLI otherwise.

``run_task`` resolves the model for (platform, role) through
``tools.model_registry.resolve`` and then runs the task over one of:

* ACP (``tools.acp_client.ACPClient``): initialize -> session/new -> set the
  model config option -> set the effort option (if any) -> for ``claude`` set the
  manual permission mode -> session/prompt.
  Model not applied means no prompt is sent. An effort option the agent does not
  offer is reported in ``result["warnings"]``, not treated as an error.
  For ``opencode`` the ACP child gets an isolated config (see
  :func:`isolated_opencode_env`): only provider/model keys from the user's
  opencode config are kept, so global MCP servers and plugins cannot block session/new.
* CLI: a one-shot subprocess built by :func:`cli_command`. The prompt is passed
  as an argv element, never through a shell. On Windows a ``.cmd``/``.bat``
  launcher is refused for CLI runs because it would route the prompt through cmd.exe.

Both paths accept a ``cancel_event`` (ACP: ``session/cancel`` is sent; CLI: the
process, or on POSIX its process group, gets SIGTERM and SIGKILL after
:data:`CLI_KILL_GRACE_SECONDS`) and an ``env`` mapping merged over the child's
environment. A cancelled run returns ``stop_reason == "cancelled"``.

``permission_mode`` (``read``, ``edit`` default, ``full``; see
:func:`tools.acp_client.make_permission_policy`) gates the ACP permission requests. It is
a request-level gate only: agents that never ask permission are not restricted by it. Codex is
limited by its own sandbox on both transports: over ACP (the default when ``npx`` exists; the
adapter is fetched from npm on first use) the adapter is started in ``read-only`` or
``workspace-write`` mode, and a session that does not report that mode is refused before the prompt.
``edit`` writes inside the project and a private temp dir; anything outside, and network access,
asks on the approval screen. On the CLI transport the same limits apply without questions
(``read``: read-only; ``edit``: workspace-write plus the temp dir; ``full``: the user's own Codex
settings, with a warning). Other CLIs do not enforce the mode (a warning says so). Requests the mode
cannot decide alone go to the optional ``approver`` (ACP only); without one they are denied. Every
denial is listed in ``result["permission_denials"]``; a denial with no text makes the run an error.
Claude over ACP starts in its ``auto`` mode, where it approves its own tool calls and never asks the
client, so the run switches it to manual (``default``) after the model and effort are set and before
the prompt. A switch that is refused or not reported stops the run before the prompt. Even in manual
mode Claude Code runs read-only commands without asking and honours allow rules from the user's or the
project's Claude settings (``permissions.allow``): this is a request gate, not a sandbox. The Claude
CLI transport refuses edits and commands because nobody can answer, so it is of little use for coding tasks.

Errors from the agent process (launch failure, timeout, protocol error, nonzero
exit) are returned in ``result["error"]``. Configuration errors (unknown platform,
unavailable forced transport, registry refusal) raise.

CLI: ``python tools/agent_runner.py --platform opencode --role subagent --root . [--transport auto] [--permissions edit] [--dry-run] "prompt"``
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import inspect
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):  # run as `python tools/agent_runner.py`: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.acp_client import (  # noqa: E402
    DEFAULT_PERMISSION_MODE,
    PERMISSION_MODES,
    SESSION_NEW_TIMEOUT,
    ACPClient,
    ACPError,
    acp_command,
    make_permission_policy,
    resolve_argv,
)

TRANSPORTS = ("auto", "acp", "cli")
CLI_PLATFORMS = ("claude", "codex", "opencode", "antigravity", "cursor")
ERROR_TAIL_CHARS = 2000
# Only these top-level keys of the user's opencode config reach the isolated ACP child.
OPENCODE_KEEP_KEYS = ("$schema", "provider", "model", "small_model", "disabled_providers", "enabled_providers")
OPENCODE_ISOLATED_ROOT = Path(".auto-orchestrator") / "opencode-acp"
# Written into every isolated opencode config (never copied from the user's config). With "ask",
# opencode sends session/request_permission for edits, shell commands and external directories,
# so the ACP permission gate sees them.
OPENCODE_PERMISSION = {"edit": "ask", "bash": "ask", "external_directory": "ask"}
CLI_KILL_GRACE_SECONDS = 5.0  # SIGTERM to SIGKILL for a cancelled or timed-out CLI process
CANCEL_POLL_SECONDS = 0.1
CANCELLED = "cancelled"
# stop_reason when the adapter ended a turn after a permission denial although nobody cancelled.
DENIED = "denied"
# Codex sandbox per permission mode for the Codex ACP adapter (its INITIAL_AGENT_MODE values).
CODEX_ACP_MODE = {"read": "read-only", "edit": "workspace-write"}
# Claude ACP adapter mode for every permission mode. Its default "auto" approves its own tool calls
# and never sends session/request_permission, which bypasses the permission policy; "default" (Manual) sends them.
CLAUDE_ACP_MODE = "default"
CLAUDE_MODE_CONFIG_ID = "mode"
CODEX_CONFIG_ENV = "CODEX_CONFIG"
CODEX_SCRATCH_PREFIX = "ao-codex-"


# ----- opencode isolation -----------------------------------------------------
def _strip_jsonc(text: str) -> str:
    """Remove ``//`` and ``/* */`` comments that sit outside string literals."""
    out: list[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            end = text.find("\n", i)
            i = n if end == -1 else end  # keep the newline itself
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                raise ValueError("unterminated /* comment in opencode config")
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """Drop a comma that is directly followed (ignoring whitespace) by ``}`` or ``]``."""
    out: list[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
        elif ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_jsonc(text: str) -> Any:
    """Parse JSON with comments and trailing commas (opencode accepts both)."""
    return json.loads(_strip_trailing_commas(_strip_jsonc(text.lstrip("﻿"))))


def find_user_opencode_config(home: str | os.PathLike | None = None) -> Path | None:
    """First existing user opencode config, or ``None``.

    Searches ``$XDG_CONFIG_HOME/opencode`` (or ``<home>/.config/opencode``), and on
    Windows also ``%APPDATA%\\opencode``. Each directory is tried as
    ``opencode.jsonc`` then ``opencode.json``.
    """
    base = Path(home) if home is not None else Path.home()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    dirs = [Path(xdg) / "opencode" if xdg else base / ".config" / "opencode"]
    if os.name == "nt" and os.environ.get("APPDATA"):
        dirs.append(Path(os.environ["APPDATA"]) / "opencode")
    for directory in dirs:
        for name in ("opencode.jsonc", "opencode.json"):
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return None


def _atomic_write_json(path: Path, data: dict) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".opencode-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def isolated_opencode_env(home=None, *, source_config=None) -> dict:
    """Write a minimal opencode config under ``home`` and return an env pointing at it.

    The source is ``source_config`` when given, otherwise the user's real config
    (read-only; never modified). Only :data:`OPENCODE_KEEP_KEYS` are copied. The
    result is written to ``<home>/.auto-orchestrator/opencode-acp/opencode/opencode.json``
    and the returned env is a copy of ``os.environ`` with ``XDG_CONFIG_HOME`` set to
    ``<home>/.auto-orchestrator/opencode-acp``. Auth stays in XDG_DATA_HOME, unchanged.
    Raises ``ValueError`` if the source does not parse as a JSON object.
    The written config always carries :data:`OPENCODE_PERMISSION` (edit, bash and external
    directory set to ``ask``) so the ACP permission gate is consulted; the user's own
    ``permission`` block is never copied.
    """
    target_home = Path(home) if home is not None else Path.home()
    if source_config is not None:
        source: Path | None = Path(source_config)
    else:
        source = find_user_opencode_config()
    kept: dict[str, Any] = {}
    if source is not None:
        try:
            data = parse_jsonc(source.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"cannot parse opencode config {source}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"opencode config {source} is not a JSON object")
        kept = {key: data[key] for key in OPENCODE_KEEP_KEYS if key in data}
    kept["permission"] = dict(OPENCODE_PERMISSION)
    root = target_home / OPENCODE_ISOLATED_ROOT
    (root / "opencode").mkdir(parents=True, exist_ok=True)
    _atomic_write_json(root / "opencode" / "opencode.json", kept)
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(root)
    return env



def _codex_sandbox_args(permission_mode: str) -> list[str]:
    """Codex sandbox flags for ``permission_mode``; ``full`` adds none (the user's own Codex settings apply)."""
    if permission_mode == "read":
        return ["--sandbox", "read-only", "-c", "approval_policy=never"]
    if permission_mode == "edit":
        return ["--sandbox", "workspace-write", "-c", "approval_policy=never",
                "-c", "sandbox_workspace_write.exclude_slash_tmp=true"]
    if permission_mode == "full":
        return []
    raise ValueError(f"permission_mode must be one of {', '.join(PERMISSION_MODES)}; got {permission_mode!r}")


def cli_command(platform: str, model: str, effort: str | None, prompt: str,
                permission_mode: str = DEFAULT_PERMISSION_MODE) -> list[str]:
    """Exact one-shot CLI argv for ``platform``. Raises ValueError for unknown platforms.

    ``permission_mode`` only affects codex (its sandbox flags, see :func:`_codex_sandbox_args`);
    the other platforms ignore it.
    """
    if platform == "claude":
        argv = ["claude", "-p", prompt, "--output-format", "json", "--model", model]
        if effort:
            argv += ["--effort", effort]
        return argv
    if platform == "codex":
        argv = ["codex", "exec", "--json", "-m", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        return argv + _codex_sandbox_args(permission_mode) + [prompt]
    if platform == "opencode":
        return ["opencode", "run", "--format", "json", "--model", model, prompt]
    if platform == "antigravity":
        argv = ["agy", "-p", prompt, "--output-format", "json", "--model", model]
        if effort:
            argv += ["--effort", effort]
        return argv
    if platform == "cursor":
        return ["agent", "-p", prompt, "--output-format", "json", "--model", model, "--force"]
    raise ValueError(f"no CLI command for platform {platform!r}; known: {', '.join(CLI_PLATFORMS)}")


def _default_registry():
    from tools import model_registry  # lazy: the registry module may be created separately

    return model_registry


def _unpack_resolution(resolved: Any) -> tuple[str, str | None]:
    if isinstance(resolved, Mapping):
        model, effort = resolved.get("model"), resolved.get("effort")
    else:
        model, effort = getattr(resolved, "model", None), getattr(resolved, "effort", None)
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"model registry returned no model: {resolved!r}")
    if not isinstance(effort, str) or not effort.strip():
        effort = None
    return model, effort


def _resolve_model(platform, role, *, root, registry, model=None, effort=None):
    """Return ``(model, effort, source)``.

    No override: the configured dispatch gate (``registry.resolve``, which
    re-checks a stale or unverified lock entry itself). With ``model`` or
    ``effort`` the one-off pair is validated against the live CLI list and
    nothing is written. An effort-only override keeps the configured model.
    """
    if model is None and effort is None:
        resolved = registry.resolve(platform, role, root=root)
        source = "config"
    elif model is None:
        base = registry.resolve(platform, role, root=root)
        resolved = registry.resolve_override(platform, base["model"], effort)
        source = "override"
    else:
        resolved = registry.resolve_override(platform, model, effort)
        source = "override"
    resolved_model, resolved_effort = _unpack_resolution(resolved)
    return resolved_model, resolved_effort, source


def resolve_plan(
    platform: str,
    role: str,
    prompt: str,
    *,
    root,
    transport: str = "auto",
    registry=None,
    model: str | None = None,
    effort: str | None = None,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
) -> dict:
    """Resolve model, transport and launch argv without running anything."""
    if transport not in TRANSPORTS:
        raise ValueError(f"transport must be one of {', '.join(TRANSPORTS)}")
    _validate_permission_mode(permission_mode)
    registry = registry if registry is not None else _default_registry()
    model, effort, model_source = _resolve_model(
        platform, role, root=root, registry=registry, model=model, effort=effort)
    acp_argv = acp_command(platform)
    if transport == "auto":
        chosen = "acp" if acp_argv is not None else "cli"
    elif transport == "acp":
        if acp_argv is None:
            raise ACPError(f"no ACP command available for platform {platform!r}")
        chosen = "acp"
    else:
        chosen = "cli"
    argv = acp_argv if chosen == "acp" else cli_command(platform, model, effort, prompt, permission_mode)
    return {
        "platform": platform,
        "role": role,
        "model": model,
        "effort": effort,
        "model_source": model_source,
        "transport": chosen,
        "argv": argv,
    }


def run_task(
    platform: str,
    role: str,
    prompt: str,
    *,
    root,
    cwd: str | None = None,
    transport: str = "auto",
    on_update: Callable[[dict], None] | None = None,
    timeout: float | None = None,
    registry=None,
    cli_runner: Callable[..., Any] | None = None,
    isolate: bool = True,
    isolate_home=None,
    isolate_source=None,
    session_timeout: float | None = SESSION_NEW_TIMEOUT,
    model: str | None = None,
    effort: str | None = None,
    cancel_event: threading.Event | None = None,
    env: Mapping[str, str] | None = None,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
    approver: Callable[[dict], bool] | None = None,
) -> dict:
    """Run one task and return a result dict.

    Keys: platform, role, model, effort, transport, session_id, stop_reason,
    text, usage, exit_code, error, warnings. ``timeout`` bounds the prompt (ACP) or the
    whole process (CLI); ``session_timeout`` bounds ACP session/new. ``model``/``effort``
    are an optional one-off override (validated against the CLI list, never saved); the
    result's ``model_source`` is ``"override"`` or ``"config"``. ``cli_runner``
    is injectable for tests and receives ``(argv, cwd=, timeout=)`` (plus ``env=`` and
    ``cancel_event=`` when its signature accepts them) and returns a CompletedProcess-like
    object. ``isolate`` (default on) gives the opencode ACP
    child an isolated config via :func:`isolated_opencode_env`, written under
    ``isolate_home`` and read from ``isolate_source`` (defaults: real home and user config).
    ``cancel_event``, when set, stops the run: ACP sends ``session/cancel``, CLI terminates
    the process; the result then has ``stop_reason == "cancelled"`` and no error.
    ``env`` is merged over the child's environment (``os.environ``, or the isolated opencode
    environment) for both transports.

    ``permission_mode`` is ``read``, ``edit`` (default) or ``full``. ACP applies it to every
    permission request (``read`` also disables fs writes). Codex is sandboxed on both transports
    (see :func:`_child_env`): ``read`` is read-only and ``edit`` is workspace-write with a private
    temp dir passed through TMPDIR/TMP/TEMP/TMPPREFIX; ``full`` keeps the user's own Codex settings.
    Over ACP the adapter must report the requested mode after session/new, or the run stops with an
    error before the prompt. Over ACP a Claude session is switched to manual (``default``) mode after the
    model and effort are set and before the prompt, in every permission mode, so the permission policy sees
    its requests; a switch that is refused or not reported stops the run before the prompt.
    CLI codex in ``full`` mode, and every other CLI in a non-default mode,
    adds a warning and the CLI's own settings apply. Denials are listed in ``permission_denials``;
    see :func:`_judge_turn` for how they change ``error``. A turn the adapter ends as "cancelled"
    after a denial, with no cancel requested and no text, gets ``stop_reason == "denied"`` and the
    denial error, so it is not reported as a cancel.

    ``approver`` (keyword only, ACP transport only; the CLI transport ignores it) is called as
    ``approver(request)`` for each permission request the mode cannot decide alone. Only a
    literal ``True`` allows; no approver means denial. When the run ends, a still-pending
    approver call is released as a denial, so it never blocks the run's threads.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    _validate_env(env)
    _validate_permission_mode(permission_mode)
    plan = resolve_plan(platform, role, prompt, root=root, transport=transport, registry=registry,
                        model=model, effort=effort, permission_mode=permission_mode)
    work_dir = os.path.abspath(cwd or str(root))
    result: dict[str, Any] = {
        "platform": platform,
        "role": role,
        "model": plan["model"],
        "effort": plan["effort"],
        "model_source": plan["model_source"],
        "transport": plan["transport"],
        "session_id": None,
        "stop_reason": None,
        "text": "",
        "usage": None,
        "exit_code": None,
        "error": None,
        "warnings": [],
        "permission_denials": [],
    }
    if plan["transport"] == "acp":
        base_env = None
        if isolate and platform == "opencode":
            base_env = isolated_opencode_env(home=isolate_home, source_config=isolate_source)
        sandbox_mode = CODEX_ACP_MODE.get(permission_mode) if platform == "codex" else None
        manual_mode = CLAUDE_ACP_MODE if platform == "claude" else None
        try:
            with _child_env(platform, permission_mode, _merge_env(base_env, env), acp=True) as child_env:
                return _run_acp(
                    plan["argv"],
                    result,
                    prompt,
                    work_dir,
                    on_update=on_update,
                    timeout=timeout,
                    env=child_env,
                    session_timeout=session_timeout,
                    cancel_event=cancel_event,
                    permission_mode=permission_mode,
                    approver=approver,
                    sandbox_mode=sandbox_mode,
                    manual_mode=manual_mode,
                )
        except _SandboxEnvError as exc:  # raised before the agent process starts
            result["error"] = str(exc)
            return result
    codex_sandboxed = platform == "codex" and permission_mode in ("read", "edit")
    if permission_mode != DEFAULT_PERMISSION_MODE and not codex_sandboxed:
        result["warnings"].append(
            "permission_mode is not enforced on the CLI transport; the CLI's own permission and sandbox settings apply"
        )
    return _run_cli(platform, plan["model"], plan["effort"], prompt, result, work_dir, timeout=timeout,
                    runner=cli_runner, env=_merge_env(None, env), cancel_event=cancel_event,
                    permission_mode=permission_mode)


def _validate_permission_mode(mode: str) -> None:
    if mode not in PERMISSION_MODES:
        raise ValueError(f"permission_mode must be one of {', '.join(PERMISSION_MODES)}; got {mode!r}")


def _permission_denials(log: list[dict]) -> list[dict]:
    """Requests the policy rejected or could not answer (cancelled), as ``{"kind", "title"}``."""
    denials = []
    for entry in list(log):
        rejected = str(entry.get("optionKind") or "").startswith("reject")
        if entry.get("outcome") == "cancelled" or rejected:
            denials.append({"kind": entry.get("toolKind"), "title": entry.get("title", "")})
    return denials


def _judge_turn(result: dict, denials: list[dict]) -> None:
    """Turn denials and empty output into warnings and errors (no silent success).

    * Any denial: a warning naming it.
    * Denial and no text (not cancelled, no error yet): ``error`` and ``exit_code`` 1.
    * ``end_turn`` with no text and no denial: the warning ``agent returned no text``.
    """
    if denials:
        described = ", ".join(f"{d['kind'] or 'unknown kind'} ({d['title'] or 'untitled'})" for d in denials)
        result["warnings"].append(f"permission denied for: {described}")
        if not result["text"].strip() and result["error"] is None and result["stop_reason"] != CANCELLED:
            result["error"] = f"agent was denied permission for: {described}"
            result["exit_code"] = 1
    elif result["error"] is None and result["stop_reason"] == "end_turn" and not result["text"].strip():
        result["warnings"].append("agent returned no text")


def _guard_approver(approver: Callable[[dict], bool], done: threading.Event) -> Callable[[dict], bool]:
    """Wrap ``approver`` so that ``done`` (set when the run ends) releases a pending call as a denial.

    The ACP permission policy runs on a non-daemon pool thread. If the approver blocks, the
    thread would keep the process alive, so the approver runs on a daemon helper thread and
    the wrapper returns False as soon as ``done`` is set.
    """
    def guarded(request: dict) -> bool:
        if done.is_set():
            return False
        outcome: dict[str, Any] = {}

        def ask() -> None:
            try:
                outcome["value"] = approver(request)
            except Exception:
                outcome["value"] = False

        helper = threading.Thread(target=ask, name="acp-approver", daemon=True)
        helper.start()
        while helper.is_alive():
            if done.is_set():
                return False
            helper.join(CANCEL_POLL_SECONDS)
        return outcome.get("value") is True

    return guarded


def _mode_problem(session: dict, expected: str, message: str, hint: str = "") -> str | None:
    """None when the session reports ``expected`` as its mode; otherwise the error that stops the run.

    ``session`` is a session/new or set_config_option answer. Reads ``modes.currentModeId`` and every
    ``configOptions`` entry whose id or category is ``mode``. Nothing reported, or any reported value
    different, fails closed: old adapter versions and managed requirements can silently fall back to
    the adapter's default mode. The error is ``message``, what was reported, then ``hint``.
    """
    reported: list[Any] = []
    modes = session.get("modes")
    if isinstance(modes, dict) and "currentModeId" in modes:
        reported.append(modes["currentModeId"])
    for option in session.get("configOptions") or []:
        if (isinstance(option, dict) and (option.get("id") == "mode" or option.get("category") == "mode")
                and "currentValue" in option):
            reported.append(option["currentValue"])
    if reported and all(value == expected for value in reported):
        return None
    shown = ", ".join(repr(value) for value in reported) or "no mode"
    return f"{message} (session reports {shown}); prompt not sent{hint}"


def _sandbox_mode_problem(session: dict, expected: str) -> str | None:
    """Codex: the sandbox ``expected`` must be reported after session/new (see :func:`_mode_problem`)."""
    return _mode_problem(session, expected, f"Codex ACP adapter did not apply the sandbox mode {expected!r}",
                         hint=". Update the adapter or use --transport cli")


def _manual_mode_problem(client: ACPClient, session_id: str, mode: str) -> str | None:
    """Claude: switch the session to ``mode`` (manual permissions) and check the answer reports it.

    A refused set_config, or an answer that does not report ``mode``, stops the run before the prompt.
    """
    message = "Claude ACP adapter did not switch to manual permission mode"
    try:
        response = client.set_config(session_id, CLAUDE_MODE_CONFIG_ID, mode)
    except ACPError as exc:
        return f"{message} ({exc}); prompt not sent"
    return _mode_problem(response, mode, message)


def _run_acp(argv, result, prompt, work_dir, *, on_update, timeout, env=None,
             session_timeout=SESSION_NEW_TIMEOUT, cancel_event=None,
             permission_mode: str = DEFAULT_PERMISSION_MODE,
             approver: Callable[[dict], bool] | None = None,
             sandbox_mode: str | None = None, manual_mode: str | None = None) -> dict:
    run_done = threading.Event()
    policy_approver = _guard_approver(approver, run_done) if approver is not None else None
    try:
        client = ACPClient(argv, cwd=work_dir, env=env, on_update=on_update,
                           permission_policy=make_permission_policy(permission_mode, work_dir,
                                                                    approver=policy_approver),
                           allow_writes=permission_mode != "read")
    except ACPError as exc:
        result["error"] = str(exc)
        run_done.set()
        return result
    try:
        with client:
            client.initialize()
            session = client.new_session(cwd=work_dir, timeout=session_timeout)
            session_id = session["sessionId"]
            result["session_id"] = session_id
            if sandbox_mode is not None:
                problem = _sandbox_mode_problem(session, sandbox_mode)
                if problem is not None:
                    result["error"] = problem
                    return result
            if not client.set_model(session_id, result["model"]):
                result["error"] = (
                    f"agent exposes no model option; model {result['model']!r} was not applied, prompt not sent"
                )
                return result
            applied = client.applied_models.get(session_id)
            if applied is not None and applied != result["model"]:
                result["warnings"].append(
                    f"model {result['model']!r} is not offered as such; applied {applied!r} instead"
                )
            if result["effort"] is not None and not client.set_effort(session_id, result["effort"]):
                result["warnings"].append(
                    f"agent exposes no effort option; effort {result['effort']!r} was not applied"
                )
            if _is_set(cancel_event):
                result["stop_reason"] = CANCELLED
                return result
            if manual_mode is not None:
                problem = _manual_mode_problem(client, session_id, manual_mode)
                if problem is not None:
                    result["error"] = problem
                    return result
            watch = _CancelWatch(cancel_event, lambda: client.cancel(session_id))
            try:
                outcome = client.prompt(session_id, prompt, timeout=timeout)
            finally:
                watch.stop()
            # A cancel that raced the prompt start may not have been honoured by the agent.
            result["stop_reason"] = CANCELLED if _is_set(cancel_event) else outcome["stopReason"]
            result["text"] = outcome["text"]
            result["usage"] = outcome["usage"]
    except ACPError as exc:
        result["error"] = str(exc)
    finally:
        result["exit_code"] = client.returncode
        # A non-zero code after our own terminate/kill on close is not an agent failure.
        if (result["error"] is None and result["exit_code"] not in (None, 0)
                and not getattr(client, "forced_stop", False)):
            result["error"] = f"ACP agent exited with code {result['exit_code']}"
        denials = _permission_denials(client.permission_log)
        if result["stop_reason"] == CANCELLED and not _is_set(cancel_event) and denials and not result["text"].strip():
            # The Codex adapter ends the turn as "cancelled" after a denial; nobody cancelled.
            result["stop_reason"] = DENIED
        result["permission_denials"] = denials
        _judge_turn(result, denials)
        run_done.set()  # releases an approver still pending on the client's worker thread
    return result


class _SandboxEnvError(ValueError):
    """The codex sandbox env cannot be built (CODEX_CONFIG is not a usable JSON object). Nothing is started."""


def _codex_config_json(env: Mapping[str, str] | None) -> str:
    """CODEX_CONFIG for the ACP adapter: the caller's value (else os.environ) with exclude_slash_tmp merged in.

    Only ``sandbox_workspace_write.exclude_slash_tmp`` is set; other keys are kept. A missing or
    blank value counts as ``{}``. Raises :class:`_SandboxEnvError` for anything that is not a JSON object.
    """
    raw = (env if env is not None else os.environ).get(CODEX_CONFIG_ENV)
    if raw is None or not raw.strip():
        config: Any = {}
    else:
        try:
            config = json.loads(raw)
        except ValueError as exc:
            raise _SandboxEnvError(f"{CODEX_CONFIG_ENV} is not valid JSON; codex was not started: {exc}") from exc
    if not isinstance(config, dict):
        raise _SandboxEnvError(f"{CODEX_CONFIG_ENV} must be a JSON object; codex was not started")
    sandbox = config.get("sandbox_workspace_write", {})
    if not isinstance(sandbox, dict):
        raise _SandboxEnvError(f"{CODEX_CONFIG_ENV} sandbox_workspace_write must be a JSON object; codex was not started")
    config["sandbox_workspace_write"] = {**sandbox, "exclude_slash_tmp": True}
    return json.dumps(config)


def _overlay(env: Mapping[str, str] | None, overrides: Mapping[str, str]) -> dict:
    """``env`` (or a copy of os.environ when None) with ``overrides`` on top."""
    merged = dict(os.environ) if env is None else dict(env)
    merged.update(overrides)
    return merged


@contextlib.contextmanager
def _child_env(platform: str, permission_mode: str, env: Mapping[str, str] | None, *, acp: bool):
    """Yield the child env for one codex-or-other agent process (CLI or ACP). Shared by both transports.

    codex in ``edit`` mode (CLI and ACP) excludes /tmp from its sandbox, so the process gets a
    private temp dir. It is removed when the ``with`` block exits, on every path, and it outlives
    the agent process because the caller keeps the block open around the run. Its realpath goes
    into TMPDIR, TMP, TEMP and TMPPREFIX (zsh here-docs). For ACP codex the adapter is also set to
    the mode's sandbox: ``INITIAL_AGENT_MODE`` (read-only or workspace-write) and, for edit,
    ``CODEX_CONFIG``. These names override os.environ and ``env``. CLI codex read and CLI codex full,
    codex full over ACP and every other platform yield ``env`` unchanged.
    Raises :class:`_SandboxEnvError` before anything is started when CODEX_CONFIG is unusable.
    """
    if platform != "codex" or permission_mode == "full" or (not acp and permission_mode == "read"):
        yield env
        return
    overrides: dict[str, str] = {}
    if acp:
        overrides["INITIAL_AGENT_MODE"] = CODEX_ACP_MODE[permission_mode]
        if permission_mode == "edit":
            overrides[CODEX_CONFIG_ENV] = _codex_config_json(env)
    if permission_mode != "edit":
        yield _overlay(env, overrides)
        return
    with tempfile.TemporaryDirectory(prefix=CODEX_SCRATCH_PREFIX, ignore_cleanup_errors=True) as tmp:
        scratch = os.path.realpath(tmp)
        overrides.update({"TMPDIR": scratch, "TMP": scratch, "TEMP": scratch,
                          "TMPPREFIX": os.path.join(scratch, "zsh")})
        yield _overlay(env, overrides)


def _run_cli(platform, model, effort, prompt, result, work_dir, *, timeout, runner,
             env=None, cancel_event=None, permission_mode: str = DEFAULT_PERMISSION_MODE) -> dict:
    argv = cli_command(platform, model, effort, prompt, permission_mode)
    resolved = resolve_argv(argv)
    if resolved[:2] == ["cmd.exe", "/c"]:
        result["error"] = "refusing CLI run: launcher is a .cmd/.bat wrapper and would pass the prompt through cmd.exe"
        return result
    if _is_set(cancel_event):
        result["stop_reason"] = CANCELLED
        return result
    run = runner or _default_cli_runner
    with _child_env(platform, permission_mode, env, acp=False) as child_env:
        try:
            completed = _call_runner(run, resolved, cwd=work_dir, timeout=timeout, env=child_env,
                                     cancel_event=cancel_event)
        except FileNotFoundError:
            result["error"] = f"CLI binary not found: {argv[0]}"
            return result
        except subprocess.TimeoutExpired:
            result["error"] = f"CLI run timed out after {timeout}s"
            return result
        except OSError as exc:
            result["error"] = f"CLI run failed to start: {exc}"
            return result
    stdout = completed.stdout or ""
    parsed = _parse_cli_output(platform, stdout)
    result.update(
        session_id=parsed["session_id"],
        stop_reason=parsed["stop_reason"],
        text=parsed["text"],
        usage=parsed["usage"],
        exit_code=completed.returncode,
    )
    if _is_set(cancel_event):  # the exit code of a terminated process is not an error
        result["stop_reason"] = CANCELLED
        return result
    if completed.returncode != 0:
        tail = (completed.stderr or "").strip()[-ERROR_TAIL_CHARS:]
        result["error"] = tail or f"CLI exited with code {completed.returncode}"
    return result


def _validate_env(env: Mapping[str, str] | None) -> None:
    if env is None:
        return
    if not isinstance(env, Mapping) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in env.items()
    ):
        raise ValueError("env must map string names to string values")


def _merge_env(base: dict | None, extra: Mapping[str, str] | None) -> dict | None:
    """``base`` (or a copy of ``os.environ``) with ``extra`` on top; None when neither is set."""
    if extra is None:
        return base
    merged = dict(os.environ) if base is None else dict(base)
    merged.update(extra)
    return merged


def _is_set(event: threading.Event | None) -> bool:
    return event is not None and event.is_set()


class _CancelWatch:
    """Calls ``action`` once, from a helper thread, when ``event`` is set; :meth:`stop` ends the watch."""

    def __init__(self, event: threading.Event | None, action: Callable[[], Any]):
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        if event is not None:
            self._thread = threading.Thread(target=self._run, args=(event, action),
                                            name="agent-cancel-watch", daemon=True)
            self._thread.start()

    def _run(self, event: threading.Event, action: Callable[[], Any]) -> None:
        while not self._done.is_set():
            if event.wait(CANCEL_POLL_SECONDS):
                try:
                    action()
                except Exception:  # the agent may already be gone; the run still ends normally
                    pass
                return

    def stop(self) -> None:
        self._done.set()


def _signal_tree(proc: subprocess.Popen, *, kill: bool) -> None:
    """POSIX: signal the process group (the child was started with start_new_session). Windows: the process."""
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL if kill else signal.SIGTERM)
            return
        except OSError:
            pass
    try:
        proc.kill() if kill else proc.terminate()
    except OSError:
        pass


def _stop_process(proc: subprocess.Popen) -> None:
    """Terminate, wait :data:`CLI_KILL_GRACE_SECONDS`, then kill. Returns once the process has exited."""
    _signal_tree(proc, kill=False)
    try:
        proc.wait(timeout=CLI_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        _signal_tree(proc, kill=True)
        proc.wait()


def _default_cli_runner(argv, *, cwd, timeout, env=None, cancel_event=None, popen_factory=None):
    """Run ``argv`` (never through a shell) and return a CompletedProcess.

    The child gets its own session (POSIX) or process group (Windows) so a cancel or timeout
    stops the whole tree. ``popen_factory`` defaults to ``subprocess.Popen`` and exists for tests.
    """
    factory = popen_factory or subprocess.Popen
    if os.name == "nt":
        group_kwargs: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    else:
        group_kwargs = {"start_new_session": True}
    with factory(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        **group_kwargs,
    ) as proc:  # __exit__ closes the pipes on every path, including timeout
        watch = _CancelWatch(cancel_event, lambda: _stop_process(proc))
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_process(proc)
            raise
        finally:
            watch.stop()
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def _call_runner(run: Callable[..., Any], argv, *, cwd, timeout, env, cancel_event):
    """Call an injected runner with only the extra keywords it accepts (old runners take cwd/timeout only)."""
    extra = {"env": env, "cancel_event": cancel_event}
    try:
        params = inspect.signature(run).parameters
    except (TypeError, ValueError):
        params = {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        accepted = extra
    else:
        accepted = {name: value for name, value in extra.items() if name in params}
    return run(argv, cwd=cwd, timeout=timeout, **accepted)


def _parse_cli_output(platform: str, stdout: str) -> dict:
    """Best-effort extraction. Unparsed output is returned verbatim as text."""
    out: dict[str, Any] = {"text": stdout.strip(), "usage": None, "session_id": None, "stop_reason": None}
    if platform in ("claude", "antigravity", "cursor"):
        try:
            obj = json.loads(stdout)
        except ValueError:
            return out
        if isinstance(obj, dict):
            if isinstance(obj.get("result"), str):
                out["text"] = obj["result"]
            out["session_id"] = obj.get("session_id")
            out["usage"] = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            out["stop_reason"] = obj.get("stop_reason") or obj.get("subtype")
        return out
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    if platform == "opencode":  # shape matches tools/managed_exec.py (verified)
        texts = []
        for event in events:
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            if event.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
            if event.get("type") == "step_finish" and isinstance(part.get("tokens"), dict):
                out["usage"] = part["tokens"]
            if out["session_id"] is None and isinstance(event.get("sessionID"), str):
                out["session_id"] = event["sessionID"]
        if texts:
            out["text"] = "".join(texts)
    elif platform == "codex":  # item.completed/agent_message shape is unverified
        texts = []
        for event in events:
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            if event.get("type") == "item.completed" and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                texts.append(item["text"])
        if texts:
            out["text"] = "\n".join(texts)
    return out


def describe_plan(platform, role, prompt, *, root, transport="auto", registry=None,
                  model=None, effort=None, permission_mode=DEFAULT_PERMISSION_MODE) -> dict:
    return resolve_plan(platform, role, prompt, root=root, transport=transport, registry=registry,
                        model=model, effort=effort, permission_mode=permission_mode)


def main(argv=None, *, registry=None, stdout=None, cli_runner=None) -> int:
    parser = argparse.ArgumentParser(description="Run one task on an agent platform (ACP or CLI).")
    parser.add_argument("--platform", required=True)
    parser.add_argument("--role", default="subagent")
    parser.add_argument("--root", default=".")
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--transport", choices=TRANSPORTS, default="auto")
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument(
        "--no-isolate",
        dest="isolate",
        action="store_false",
        help="run the opencode ACP child with the user's full opencode config (MCP servers, plugins)",
    )
    parser.add_argument("--model", default=None,
                        help="one-off model override for this run (validated, never saved)")
    parser.add_argument("--effort", default=None,
                        help="one-off effort override for this run (validated, never saved)")
    parser.add_argument("--permissions", choices=PERMISSION_MODES, default=DEFAULT_PERMISSION_MODE,
                        help="read, edit (default) or full. Codex (ACP or CLI) runs in a read-only or "
                             "workspace-write sandbox, full uses its own settings; ACP also gates each permission "
                             "request (Claude ACP is switched to manual mode for this). Other CLIs do not enforce it")
    parser.add_argument("--dry-run", action="store_true", help="print resolved model, transport and argv only")
    parser.add_argument("prompt")
    args = parser.parse_args(argv)
    out = stdout or sys.stdout
    try:
        if args.dry_run:
            plan = describe_plan(args.platform, args.role, args.prompt, root=args.root, transport=args.transport,
                                 registry=registry, model=args.model, effort=args.effort,
                                 permission_mode=args.permissions)
            print(json.dumps(plan, indent=2, ensure_ascii=False), file=out)
            return 0
        result = run_task(
            args.platform,
            args.role,
            args.prompt,
            root=args.root,
            cwd=args.cwd,
            transport=args.transport,
            timeout=args.timeout,
            registry=registry,
            cli_runner=cli_runner,
            isolate=args.isolate,
            model=args.model,
            effort=args.effort,
            permission_mode=args.permissions,
        )
    except Exception as exc:  # CLI boundary: report and exit nonzero
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False), file=out)
    return 0 if result["error"] is None else 1


if __name__ == "__main__":
    sys.exit(main())
