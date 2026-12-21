#!/usr/bin/env python3
"""Minimal Agent Client Protocol (ACP, Zed) client over stdio. Stdlib only.

The client spawns an ACP agent subprocess and speaks JSON-RPC 2.0 with
newline-delimited JSON on its stdin/stdout. Public surface:

* :class:`ACPClient` - ``initialize``, ``new_session``, ``load_session``,
  ``set_model``, ``set_effort``, ``set_config``, ``prompt``, ``cancel``, ``close``.
* :func:`acp_command` - launch argv for a platform, or ``None`` when unavailable.
* :func:`resolve_argv` - Windows ``.cmd``/``.bat`` wrapping (no prompt goes
  through it; the prompt always travels over JSON-RPC).
* :func:`default_permission_policy` - read-only kinds are allowed once, every
  other kind is rejected once; anything unresolved is cancelled.
* :func:`make_permission_policy` - ``read`` / ``edit`` / ``full`` gates (see below), with an
  optional ``approver`` that a human can answer for requests the gate cannot decide alone.
  Always picks ``allow_once`` or ``reject_once``, never ``allow_always``.

Agent->client requests are served on a small worker pool so the reader thread
keeps draining stdout even while a large ``fs/read_text_file`` reply is written.
Filesystem access is confined to the ``cwd`` of the session it belongs to.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from collections import deque
from typing import Any, Callable

PROTOCOL_VERSION = 1
DEFAULT_REQUEST_TIMEOUT = 60.0
SESSION_NEW_TIMEOUT = 30.0
CLOSE_GRACE_SECONDS = 5.0
DIAGNOSTIC_LINES = 200
MAX_READ_BYTES = 10 * 1024 * 1024
READ_KINDS = frozenset({"read", "search", "fetch", "think"})
EDIT_KINDS = frozenset({"edit", "move"})
PATH_KINDS = frozenset({"edit", "move", "delete"})
PERMISSION_MODES = ("read", "edit", "full")
DEFAULT_PERMISSION_MODE = "edit"
# Directories inside the session cwd that an agent may never edit (matched case-insensitively,
# at any depth below the cwd, on path components).
PROTECTED_PREFIXES: tuple[tuple[str, ...], ...] = (
    (".git",),
    (".vault", "decisions"),
    (".vault", "tasks"),
    (".auto-orchestrator",),
)
RAW_INPUT_PATH_KEYS = ("path", "Path", "file_path", "filePath")
# Approval requests handed to a human approver are capped so a huge diff or command cannot
# balloon the approval record.
APPROVAL_TEXT_LIMIT = 4000
APPROVAL_DIFF_TEXT_LIMIT = 20000
APPROVAL_DIFF_LIMIT = 20
ALLOW = "allow"
DENY = "deny"
ASK = "ask"

# platform -> ACP launch argv. codex/claude need npx on PATH (never executed here).
AGENT_COMMANDS: dict[str, list[str]] = {
    "opencode": ["opencode", "acp"],
    "codex": ["npx", "-y", "@agentclientprotocol/codex-acp"],
    "claude": ["npx", "-y", "@agentclientprotocol/claude-agent-acp"],
    "antigravity": ["agy", "acp"],
    "cursor": ["agent", "acp"],
}
# Platforms whose ACP entry is trusted only when `<binary> --help` mentions the token.
ACP_HELP_TOKEN: dict[str, str] = {"cursor": "acp"}

PermissionPolicy = Callable[[dict], "str | None"]


class ACPError(RuntimeError):
    """Any ACP failure: launch, protocol, agent error, or refused operation."""

    def __init__(self, message: str, *, code: Any = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class ACPTimeoutError(ACPError):
    """A request got no response within its timeout."""


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_argv(argv, *, os_name: str | None = None, which: Callable | None = None) -> list[str]:
    """Return argv with argv[0] resolved via ``which``.

    On Windows a ``.cmd``/``.bat`` target is run as ``cmd.exe /c <path> ...``.
    Only use this for launch arguments, never for argv that carries a prompt.
    """
    argv = [str(a) for a in argv]
    if not argv:
        raise ValueError("empty argv")
    name = os.name if os_name is None else os_name
    if name != "nt":
        return argv
    found = (which or shutil.which)(argv[0])
    if not found:
        return argv
    if found.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", found, *argv[1:]]
    return [found, *argv[1:]]


def _default_help_probe(binary: str) -> str:
    # `--help` carries no prompt, so a Windows .cmd launcher (Cursor's agent.cmd, npm shims) may
    # go through cmd.exe here; CreateProcess cannot start a .cmd directly and the probe would
    # wrongly report "no acp command".
    try:
        done = subprocess.run(
            resolve_argv([binary, "--help"]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "") + (done.stderr or "")


def _default_subcommand_help_probe(binary: str, subcommand: str) -> str:
    """``<binary> <subcommand> --help``: some CLIs keep ``acp`` out of their top-level help."""
    try:
        done = subprocess.run(
            resolve_argv([binary, subcommand, "--help"]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "") + (done.stderr or "")


def acp_command(
    platform: str,
    *,
    which: Callable | None = None,
    help_probe: Callable[[str], str] | None = None,
    subcommand_probe: Callable[[str, str], str] | None = None,
) -> list[str] | None:
    """Return the ACP launch argv for ``platform`` or ``None`` if unavailable."""
    template = AGENT_COMMANDS.get(platform)
    if not template:
        return None
    resolved = (which or shutil.which)(template[0])
    if resolved is None:
        return None
    token = ACP_HELP_TOKEN.get(platform)
    if token:
        pattern = rf"\b{re.escape(token)}\b"
        text = (help_probe or _default_help_probe)(resolved) or ""
        if not re.search(pattern, text, re.IGNORECASE):
            # Cursor's `agent acp` works but is not listed by `agent --help`; the subcommand's own
            # help names the protocol. An unknown subcommand prints the top-level help instead,
            # which has no such text, so a CLI without ACP is still refused.
            sub = (subcommand_probe or _default_subcommand_help_probe)(resolved, token) or ""
            if not re.search(r"Agent Client Protocol|\bACP\b", sub):
                return None
    return list(template)


def default_permission_policy(params: dict) -> str | None:
    """Pick an optionId: allow_once for read-like kinds, else reject_once."""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    kind = tool_call.get("kind")
    options = [o for o in (params.get("options") or []) if isinstance(o, dict)]
    if kind in READ_KINDS:
        wanted_kinds = ("allow_once",)
    else:
        wanted_kinds = ("reject_once", "reject_always")
    for wanted in wanted_kinds:
        for option in options:
            if option.get("kind") == wanted and isinstance(option.get("optionId"), str):
                return option["optionId"]
    return None


def _is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def make_permission_policy(mode: str, cwd: str, approver: Callable[[dict], bool] | None = None) -> PermissionPolicy:
    """Build the permission policy for one session rooted at ``cwd``.

    Each request is classified as allow, deny or ask (see :func:`_classify`):

    * Read kinds (:data:`READ_KINDS`) are allowed in every mode. ``read`` denies the rest.
    * Any other request naming a path inside a protected directory is denied in every mode
      and is never offered to the approver.
    * ``edit``: ``edit``/``move`` with all paths inside ``cwd`` are allowed. ``execute``,
      ``delete``, ``edit``/``move`` outside ``cwd`` or without a usable path, and unknown or
      missing kinds ask.
    * ``full``: allows ``execute`` and other kinds, and ``edit``/``move``/``delete`` inside
      ``cwd``. Outside or pathless ``edit``/``move``/``delete`` ask. A missing kind is denied.

    ``ask`` with no ``approver`` is a denial. Otherwise ``approver(request)`` is called with
    the dict from :func:`_approval_request`; only a literal ``True`` allows, and an exception
    or any other value denies.

    The policy returns ``allow_once`` when allowed and ``reject_once`` otherwise, and never
    ``allow_always``/``reject_always``. A denial with no ``reject_once`` offered returns
    None, which the client reports as cancelled.
    """
    if mode not in PERMISSION_MODES:
        raise ValueError(f"permission mode must be one of {', '.join(PERMISSION_MODES)}; got {mode!r}")
    root = _absolute_dir(cwd)

    def policy(params: dict) -> "str | None":
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = [o for o in (params.get("options") or []) if isinstance(o, dict)]
        verdict = _classify(mode, tool_call, root)
        if verdict == ASK and approver is not None and _approved(approver, tool_call, root):
            verdict = ALLOW
        return _option_id(options, "allow_once" if verdict == ALLOW else "reject_once")

    return policy


def _option_id(options: list[dict], wanted: str) -> "str | None":
    for option in options:
        if option.get("kind") == wanted and isinstance(option.get("optionId"), str):
            return option["optionId"]
    return None


def _classify(mode: str, tool_call: dict, root: str) -> str:
    """Return :data:`ALLOW`, :data:`DENY` or :data:`ASK` for one permission request."""
    kind = tool_call.get("kind")
    kind = kind if isinstance(kind, str) and kind else None
    if kind in READ_KINDS:
        return ALLOW  # reading protected directories is fine: agents need the vault's decisions
    if any(_is_protected_request_path(raw, root) for raw in _request_paths(tool_call)):
        return DENY  # protected targets are never offered for approval, in any mode
    if mode == "read":
        return DENY
    if mode == "edit":
        if kind in EDIT_KINDS:
            return ALLOW if _paths_inside(tool_call, root) else ASK
        return ASK  # execute, delete, unknown and missing kinds
    # full mode
    if kind is None:
        return DENY
    if kind in PATH_KINDS:
        return ALLOW if _paths_inside(tool_call, root) else ASK
    return ALLOW  # execute and other kinds


def _approved(approver: Callable[[dict], bool], tool_call: dict, root: str) -> bool:
    try:
        return approver(_approval_request(tool_call, root)) is True
    except Exception:
        return False


def _cap(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _approval_request(tool_call: dict, root: str) -> dict:
    """The fields a human approver sees for one ``ask`` request. Every key is always present."""
    kind = tool_call.get("kind")
    kind = kind if isinstance(kind, str) and kind else None
    title_full = tool_call.get("title") if isinstance(tool_call.get("title"), str) else ""
    raw_input = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    if isinstance(raw_input.get("command"), str):
        command_full: str | None = raw_input["command"]
    elif kind == "execute":
        command_full = title_full
    else:
        command_full = None
    command, command_truncated = (None, False) if command_full is None else _cap(command_full, APPROVAL_TEXT_LIMIT)
    title, _ = _cap(title_full, APPROVAL_TEXT_LIMIT)
    paths: list[str] = []
    outside = False
    for raw in _request_paths(tool_call):
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            continue
        real = _resolve_path(raw, root)
        shown = real if real is not None else raw
        if shown not in paths:
            paths.append(shown)
        if real is None or not _is_within(real, root):
            outside = True
    diffs: list[dict] = []
    content = tool_call.get("content")
    for item in content if isinstance(content, list) else []:
        if len(diffs) >= APPROVAL_DIFF_LIMIT:
            break
        if not isinstance(item, dict) or item.get("type") != "diff":
            continue
        old_text, old_cut = _cap(item["oldText"] if isinstance(item.get("oldText"), str) else "",
                                 APPROVAL_DIFF_TEXT_LIMIT)
        new_text, new_cut = _cap(item["newText"] if isinstance(item.get("newText"), str) else "",
                                 APPROVAL_DIFF_TEXT_LIMIT)
        raw_path = item.get("path")
        path = ""
        if isinstance(raw_path, str) and raw_path and "\x00" not in raw_path:
            real = _resolve_path(raw_path, root)
            path = real if real is not None else raw_path
        diffs.append({"path": path, "old_text": old_text, "new_text": new_text,
                      "truncated": old_cut or new_cut})
    if kind == "execute":
        reason = "command"
    elif kind == "delete":
        reason = "delete"
    elif outside:
        reason = "outside_project"
    else:
        reason = "other"
    return {
        "kind": kind,
        "title": title,
        "command": command,
        "command_truncated": command_truncated,
        "paths": paths,
        "reason": reason,
        "outside_project": outside,
        "diff": diffs,
    }


def _request_paths(tool_call: dict) -> list:
    """Every path the request names. A location or diff without a usable path yields None (fail closed)."""
    found: list = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for location in locations:
            found.append(location.get("path") if isinstance(location, dict) else None)
    content = tool_call.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "diff":
                found.append(item.get("path"))
    raw = tool_call.get("rawInput")
    if isinstance(raw, dict):
        found.extend(raw[key] for key in RAW_INPUT_PATH_KEYS if key in raw)
    return found


def _paths_inside(tool_call: dict, root: str) -> bool:
    paths = _request_paths(tool_call)
    return bool(paths) and all(_path_allowed(raw, root) for raw in paths)


def _resolve_path(raw: Any, root: str) -> "str | None":
    """Real (symlink-free) absolute path for ``raw``, relative paths taken from ``root``; None if unusable."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    candidate = raw if os.path.isabs(raw) else os.path.join(root, raw)
    try:
        return os.path.realpath(candidate)
    except (OSError, ValueError):
        return None


def _path_allowed(raw: Any, root: str) -> bool:
    """True when ``raw`` resolves inside ``root`` and is not a protected target."""
    real = _resolve_path(raw, root)
    return real is not None and _is_within(real, root) and not is_protected_path(real, root)


def _is_protected_request_path(raw: Any, root: str) -> bool:
    """True when ``raw`` resolves to a protected target inside ``root``."""
    real = _resolve_path(raw, root)
    return real is not None and _is_within(real, root) and is_protected_path(real, root)


def is_protected_path(real: str, root: str) -> bool:
    """True when the resolved path ``real`` lies under a protected directory of ``root``.

    ``real`` must already be inside ``root``; components are compared case-insensitively.
    """
    parts = [part.lower() for part in re.split(r"[\\/]+", os.path.relpath(real, root)) if part not in ("", ".")]
    for prefix in PROTECTED_PREFIXES:
        size = len(prefix)
        if any(tuple(parts[i:i + size]) == prefix for i in range(len(parts) - size + 1)):
            return True
    return False


def _absolute_dir(cwd: str) -> str:
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise ACPError("session cwd must be an absolute path")
    if not os.path.isdir(cwd):
        raise ACPError(f"session cwd is not a directory: {cwd}")
    return os.path.realpath(cwd)


def _option_values(option: dict) -> list[str]:
    values: list[str] = []
    for item in option.get("options") or []:
        if not isinstance(item, dict):
            continue
        if "value" in item:
            values.append(str(item["value"]))
        elif isinstance(item.get("options"), list):  # grouped options
            values.extend(str(sub["value"]) for sub in item["options"] if isinstance(sub, dict) and "value" in sub)
    return values


def _find_model_option(options: list) -> dict | None:
    for option in options:
        if isinstance(option, dict) and (option.get("category") == "model" or option.get("id") == "model"):
            return option
    return None


def _find_effort_option(options: list) -> dict | None:
    """The reasoning-effort option: category ``thought_level`` first, else a known id."""
    for option in options:
        if isinstance(option, dict) and option.get("category") == "thought_level":
            return option
    for option in options:
        if isinstance(option, dict) and option.get("id") in ("effort", "reasoning_effort"):
            return option
    return None


class _Turn:
    """Aggregates the session/update notifications belonging to one prompt."""

    def __init__(self) -> None:
        self.text_parts: list[str] = []
        self.updates = 0
        self.usage: dict | None = None
        self.subagents: list[dict] = []

    def add(self, update: dict) -> None:
        self.updates += 1
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
                self.text_parts.append(content["text"])
        elif kind == "usage_update":
            self.usage = update
        elif kind == "subagent_update":
            self.subagents.append(update)


class ACPClient:
    """One ACP agent subprocess. Construction spawns the process."""

    def __init__(
        self,
        argv,
        *,
        cwd: str | None = None,
        env: dict | None = None,
        permission_policy: PermissionPolicy | None = None,
        allow_writes: bool = True,
        on_update: Callable[[dict], None] | None = None,
        request_timeout: float | None = DEFAULT_REQUEST_TIMEOUT,
        close_timeout: float = CLOSE_GRACE_SECONDS,
    ):
        argv = [str(a) for a in (argv or [])]
        if not argv:
            raise ACPError("empty ACP command")
        self.argv = resolve_argv(argv)
        self.allow_writes = bool(allow_writes)
        self.permission_policy: PermissionPolicy = permission_policy or default_permission_policy
        self.permission_log: list[dict] = []
        self.agent_info: dict = {}
        self.agent_capabilities: dict = {}
        self.auth_methods: list = []
        self.request_timeout = request_timeout
        self.close_timeout = close_timeout
        self._on_update = on_update
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, concurrent.futures.Future] = {}
        self._next_id = 0
        self._turns: dict[str, _Turn] = {}
        self._config_options: dict[str, list] = {}
        self._session_roots: dict[str, str] = {}
        self.applied_models: dict[str, str] = {}  # session_id -> option value actually applied
        self._diagnostics: deque[str] = deque(maxlen=DIAGNOSTIC_LINES)
        self._exit_reason: str | None = None
        self._stdin_closed = False
        self._closed = False
        self.forced_stop = False  # True once close() had to terminate/kill the agent itself
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        try:
            self._proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=cwd,
                env=env,
                **popen_kwargs,
            )
        except OSError as exc:
            raise ACPError(f"cannot start ACP agent {self.argv[0]!r}: {exc}") from exc
        self._workers = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="acp-handler")
        self._reader = threading.Thread(target=self._read_loop, name="acp-reader", daemon=True)
        self._stderr_reader = threading.Thread(target=self._stderr_loop, name="acp-stderr", daemon=True)
        self._reader.start()
        self._stderr_reader.start()

    # ----- context manager / lifecycle -------------------------------------
    def __enter__(self) -> "ACPClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def returncode(self) -> int | None:
        return self._proc.poll()

    def diagnostics(self) -> list[str]:
        """Last stderr lines (and non-JSON stdout lines) from the agent."""
        return list(self._diagnostics)

    def close(self) -> None:
        """Close stdin, wait ``close_timeout``, then terminate, then kill."""
        if self._closed:
            return
        self._closed = True
        with self._write_lock:
            self._stdin_closed = True
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except (OSError, ValueError):
                pass
        try:
            self._proc.wait(timeout=self.close_timeout)
        except subprocess.TimeoutExpired:
            self._signal_group(kill=False)
            try:
                self._proc.wait(timeout=self.close_timeout)
            except subprocess.TimeoutExpired:
                self._signal_group(kill=True)
                try:
                    self._proc.wait(timeout=self.close_timeout)
                except subprocess.TimeoutExpired:
                    pass
        self._workers.shutdown(wait=False, cancel_futures=True)
        for thread in (self._reader, self._stderr_reader):
            thread.join(timeout=1.0)
        # Closing a stream while its reader thread is blocked in readline() deadlocks on Windows.
        # A reader that outlived the process (a grandchild still holds the pipe) is a daemon thread
        # and ends with the interpreter, so leave its stream alone.
        for stream, thread in ((self._proc.stdout, self._reader), (self._proc.stderr, self._stderr_reader)):
            if thread.is_alive():
                continue
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except (OSError, ValueError):
                pass

    def _signal_group(self, *, kill: bool) -> None:
        self.forced_stop = True
        if os.name != "nt":
            sig = getattr(signal, "SIGKILL", signal.SIGTERM) if kill else signal.SIGTERM
            try:
                os.killpg(self._proc.pid, sig)
                return
            except (OSError, ProcessLookupError):
                pass
        if os.name == "nt":
            # A .cmd launcher runs as cmd.exe -> powershell/node. Ending only cmd.exe leaves the
            # grandchildren holding our stdout pipe, so the reader never sees EOF. A console tree
            # has no graceful signal on Windows anyway; taskkill /T ends the whole tree.
            try:
                subprocess.run(["taskkill", "/PID", str(self._proc.pid), "/T", "/F"],
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=15, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            self._proc.kill() if kill else self._proc.terminate()
        except OSError:
            pass

    # ----- protocol methods ------------------------------------------------
    def initialize(self) -> dict:
        result = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": True, "writeTextFile": self.allow_writes},
                    "terminal": False,
                },
            },
            timeout=self.request_timeout,
        )
        if not isinstance(result, dict):
            raise ACPError("initialize returned no result object")
        if result.get("protocolVersion") != PROTOCOL_VERSION:
            raise ACPError(f"unsupported ACP protocolVersion: {result.get('protocolVersion')!r}")
        self.agent_info = result.get("agentInfo") if isinstance(result.get("agentInfo"), dict) else {}
        self.agent_capabilities = result.get("agentCapabilities") if isinstance(result.get("agentCapabilities"), dict) else {}
        self.auth_methods = result.get("authMethods") if isinstance(result.get("authMethods"), list) else []
        return result

    def new_session(
        self,
        cwd: str,
        mcp_servers: list | None = None,
        *,
        timeout: float | None = SESSION_NEW_TIMEOUT,
    ) -> dict:
        root = _absolute_dir(cwd)
        try:
            result = self._request(
                "session/new",
                {"cwd": cwd, "mcpServers": list(mcp_servers or [])},
                timeout=timeout,
            )
        except ACPTimeoutError as exc:
            raise ACPTimeoutError(
                f"{exc}; agent did not answer session/new; for opencode this is usually global "
                "MCP servers/plugins; isolation is on by default",
                code=exc.code,
                data=exc.data,
            ) from exc
        if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str):
            raise ACPError("session/new returned no sessionId")
        sid = result["sessionId"]
        with self._pending_lock:
            self._session_roots[sid] = root
            self._config_options[sid] = list(result.get("configOptions") or [])
        return result

    def load_session(self, session_id: str, cwd: str) -> dict:
        if not self.agent_capabilities.get("loadSession"):
            raise ACPError("agent did not advertise agentCapabilities.loadSession")
        root = _absolute_dir(cwd)
        result = self._request(
            "session/load",
            {"sessionId": session_id, "cwd": cwd, "mcpServers": []},
            timeout=self.request_timeout,
        )
        with self._pending_lock:
            self._session_roots[session_id] = root
            if isinstance(result, dict) and isinstance(result.get("configOptions"), list):
                self._config_options[session_id] = result["configOptions"]
        return result if isinstance(result, dict) else {}

    def set_model(self, session_id: str, model: str) -> bool:
        """Apply ``model`` via the model config option. False if none is offered.

        Exact match first. For ``provider/model#variant`` the part before ``#``
        is tried next. The value actually applied is kept in ``applied_models``.
        """
        option = _find_model_option(self._config_options.get(session_id) or [])
        if option is None:
            return False
        allowed = _option_values(option)
        candidates = [model]
        if "#" in model:
            candidates.append(model.split("#", 1)[0])
        # Cursor's CLI names carry the effort (grok-4.7-medium, grok-4.7-high-fast) while its ACP
        # lists the bare model (grok-4.7) with effort/fast as separate options.
        bare = re.sub(r"(-(low|medium|high|xhigh|max))?(-fast)?$", "", model.split("#", 1)[0])
        if bare and bare not in candidates:
            candidates.append(bare)
        chosen = next((c for c in candidates if c in allowed), None)
        if chosen is None:
            # Cursor lists values as `grok-4.7[context=256k,reasoning_effort=high]`; match the name
            # before the bracket and apply the value exactly as the agent listed it.
            for c in candidates:
                chosen = next((a for a in allowed if a.split("[", 1)[0] == c), None)
                if chosen is not None:
                    break
        if chosen is None:
            raise ACPError(
                f"model {model!r} is not offered by the agent (tried {', '.join(repr(c) for c in candidates)}); "
                f"options: {', '.join(allowed) or '(none)'}"
            )
        if not isinstance(option.get("id"), str):
            raise ACPError("model config option has no string id")
        self.set_config(session_id, option["id"], chosen)
        self.applied_models[session_id] = chosen
        return True

    def set_effort(self, session_id: str, effort: str) -> bool:
        """Apply ``effort`` via the thought-level option. False if none is offered.

        The value must match an offered option exactly; there is no silent mapping.
        """
        option = _find_effort_option(self._config_options.get(session_id) or [])
        if option is None:
            return False
        allowed = _option_values(option)
        if effort not in allowed:
            raise ACPError(
                f"effort {effort!r} is not offered by the agent; options: {', '.join(allowed) or '(none)'}"
            )
        if not isinstance(option.get("id"), str):
            raise ACPError("effort config option has no string id")
        self.set_config(session_id, option["id"], effort)
        return True

    def set_config(self, session_id: str, config_id: str, value: Any) -> dict:
        result = self._request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
            timeout=self.request_timeout,
        )
        with self._pending_lock:
            if isinstance(result, dict) and isinstance(result.get("configOptions"), list):
                self._config_options[session_id] = result["configOptions"]
            else:
                for option in self._config_options.get(session_id, []):
                    if isinstance(option, dict) and option.get("id") == config_id:
                        option["currentValue"] = value
        return result if isinstance(result, dict) else {}

    def prompt(self, session_id: str, text: str, *, timeout: float | None = None) -> dict:
        """Send one text prompt and wait for the turn to end.

        ``timeout=None`` waits indefinitely (use :meth:`cancel` from another
        thread to stop it). On timeout the turn is cancelled and
        :class:`ACPTimeoutError` is raised.
        """
        if not isinstance(text, str):
            raise ACPError("prompt text must be a string")
        turn = _Turn()
        with self._pending_lock:
            self._turns[session_id] = turn
        try:
            try:
                result = self._request(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
                    timeout=timeout,
                )
            except ACPTimeoutError:
                try:
                    self.cancel(session_id)
                except ACPError:
                    pass
                raise
        finally:
            with self._pending_lock:
                self._turns.pop(session_id, None)
        stop = result.get("stopReason") if isinstance(result, dict) else None
        return {
            "stopReason": stop,
            "text": "".join(turn.text_parts),
            "updates": turn.updates,
            "usage": turn.usage,
            "subagents": list(turn.subagents),
        }

    def cancel(self, session_id: str) -> None:
        self._notify("session/cancel", {"sessionId": session_id})

    # ----- transport -------------------------------------------------------
    def _send(self, message: dict) -> None:
        data = json.dumps(message, separators=(",", ":")) + "\n"
        with self._write_lock:
            if self._stdin_closed or self._proc.stdin is None:
                raise ACPError("ACP agent stdin is closed")
            try:
                self._proc.stdin.write(data)
                self._proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise ACPError(f"failed to write to ACP agent: {exc}") from exc

    def _notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: dict, *, timeout: float | None) -> Any:
        with self._pending_lock:
            if self._exit_reason is not None:
                raise ACPError(self._exit_reason)
            self._next_id += 1
            req_id = self._next_id
            future: concurrent.futures.Future = concurrent.futures.Future()
            self._pending[req_id] = future
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except ACPError:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise ACPTimeoutError(f"{method} timed out after {timeout}s") from exc

    def _read_loop(self) -> None:
        reason = "ACP agent closed its stdout"
        try:
            for line in self._proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    self._diagnostics.append(f"[stdout non-JSON] {line[:300]}")
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        except (OSError, ValueError) as exc:
            reason = f"ACP reader failed: {exc}"
        finally:
            self._fail_all(reason)

    def _stderr_loop(self) -> None:
        try:
            for line in self._proc.stderr:
                self._diagnostics.append(line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass

    def _fail_all(self, reason: str) -> None:
        tail = " | ".join(list(self._diagnostics)[-5:])
        message = f"{reason}; stderr tail: {tail}" if tail else reason
        with self._pending_lock:
            if self._exit_reason is None:
                self._exit_reason = message
            pending = list(self._pending.values())
            self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(ACPError(message))

    def _dispatch(self, message: dict) -> None:
        if "method" in message and "id" in message:
            self._workers.submit(self._serve_request, message)
        elif "method" in message:
            self._handle_notification(message)
        elif "id" in message:
            self._handle_response(message)

    def _handle_response(self, message: dict) -> None:
        with self._pending_lock:
            future = self._pending.pop(message.get("id"), None)
        if future is None or future.done():
            return
        error = message.get("error")
        if error is not None:
            if isinstance(error, dict):
                future.set_exception(
                    ACPError(str(error.get("message", "agent error")), code=error.get("code"), data=error.get("data"))
                )
            else:
                future.set_exception(ACPError(str(error)))
        else:
            future.set_result(message.get("result"))

    def _handle_notification(self, message: dict) -> None:
        if message.get("method") != "session/update":
            return
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        update = params.get("update")
        if not isinstance(update, dict):
            return
        with self._pending_lock:
            turn = self._turns.get(params.get("sessionId"))
        if turn is not None:
            turn.add(update)
        if self._on_update is not None:
            try:
                self._on_update(update)
            except Exception as exc:  # callback bugs must not kill the reader
                self._diagnostics.append(f"[on_update error] {exc}")

    def _serve_request(self, message: dict) -> None:
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        try:
            if method == "session/request_permission":
                result = self._on_permission(params)
            elif method == "fs/read_text_file":
                result = self._on_read(params)
            elif method == "fs/write_text_file":
                result = self._on_write(params)
            else:
                raise _RpcError(-32601, f"method not found: {method}")
            reply: dict = {"jsonrpc": "2.0", "id": req_id, "result": result}
        except _RpcError as exc:
            reply = {"jsonrpc": "2.0", "id": req_id, "error": {"code": exc.code, "message": exc.message}}
        except Exception as exc:
            reply = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"internal error: {exc}"}}
        try:
            self._send(reply)
        except ACPError:
            pass

    # ----- agent -> client handlers ---------------------------------------
    def _on_permission(self, params: dict) -> dict:
        options = [o for o in (params.get("options") or []) if isinstance(o, dict) and isinstance(o.get("optionId"), str)]
        offered = {o["optionId"] for o in options}
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        entry: dict[str, Any] = {
            "sessionId": params.get("sessionId"),
            "toolKind": tool_call.get("kind"),
            "title": str(tool_call.get("title", ""))[:200],
            "offered": sorted(offered),
            "optionId": None,
            "optionKind": None,
            "outcome": "cancelled",
        }
        try:
            chosen = self.permission_policy(params)
        except Exception as exc:
            chosen = None
            entry["error"] = f"policy error: {exc}"
        if chosen is not None and chosen in offered:
            entry["optionId"] = chosen
            entry["outcome"] = "selected"
            entry["optionKind"] = next((o.get("kind") for o in options if o["optionId"] == chosen), None)
        elif chosen is not None:
            entry["error"] = "policy chose an option the agent did not offer"
        self.permission_log.append(entry)
        if entry["outcome"] == "cancelled":
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": entry["optionId"]}}

    def _resolve_fs_path(self, params: dict, *, for_write: bool = False) -> str:
        session_id = params.get("sessionId")
        with self._pending_lock:
            root = self._session_roots.get(session_id) if isinstance(session_id, str) else None
        if root is None:
            raise _RpcError(-32602, "unknown sessionId for filesystem request")
        raw = params.get("path")
        if not isinstance(raw, str) or not raw:
            raise _RpcError(-32602, "path must be a non-empty string")
        candidate = raw if os.path.isabs(raw) else os.path.join(root, raw)
        real = os.path.realpath(candidate)
        if not _is_within(real, root):
            raise _RpcError(-32602, "path is outside the session cwd")
        if for_write and is_protected_path(real, root):
            raise _RpcError(-32602, "path is a protected target")
        return real

    @staticmethod
    def _optional_int(value: Any, name: str) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise _RpcError(-32602, f"{name} must be an integer")
        return value

    def _on_read(self, params: dict) -> dict:
        path = self._resolve_fs_path(params)
        if not os.path.isfile(path):
            raise _RpcError(-32002, "file not found")
        if os.path.getsize(path) > MAX_READ_BYTES:
            raise _RpcError(-32603, "file exceeds the read size limit")
        with open(path, encoding="utf-8", errors="replace", newline="") as handle:
            text = handle.read()
        line = self._optional_int(params.get("line"), "line")
        limit = self._optional_int(params.get("limit"), "limit")
        if line is not None or limit is not None:
            lines = text.splitlines(keepends=True)
            start = max(line - 1, 0) if line is not None else 0
            end = None if limit is None else start + max(limit, 0)
            text = "".join(lines[start:end])
        return {"content": text}

    def _on_write(self, params: dict) -> None:
        if not self.allow_writes:
            raise _RpcError(-32001, "file writes are disabled for this client")
        path = self._resolve_fs_path(params, for_write=True)
        content = params.get("content")
        if not isinstance(content, str):
            raise _RpcError(-32602, "content must be a string")
        directory = os.path.dirname(path)
        if not os.path.isdir(directory):
            raise _RpcError(-32602, "parent directory does not exist")
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".acp-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
            if os.path.exists(path):
                shutil.copymode(path, tmp)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return None
