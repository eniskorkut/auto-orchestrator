#!/usr/bin/env python3
"""Local A2A gateway: publishes verified model_registry roles as A2A agents on 127.0.0.1.

Each verified ``platform.role`` (for example ``codex.subagent``) is one agent with a card at
``/agents/<id>/.well-known/agent-card.json`` and a JSON-RPC endpoint at ``/agents/<id>/``. The
root card ``/.well-known/agent-card.json`` is public and lists the published agents. Every other
request needs ``Authorization: Bearer <token>``; Host and Origin headers are checked against
DNS-rebinding and browser CSRF.

A task's text is the goal. The gateway creates a vault task card (``tools.task_card``), runs the
agent with the card text as the prompt (``tools.agent_runner.run_task`` by default) and maps the
result to a Task with one text Artifact. Message metadata may carry ``files``, ``docs`` (vault ids
or project-relative ``.md`` paths), ``tests`` and ``acceptance`` (lists of strings) and ``e2e``
(a string, or ``none: <reason>``); they are checked at submit time (invalid params) and passed to
the card. For the ``subagent`` role the last ``E2E: passed | failed - <reason> | not run - <reason>``
line of the reply becomes ``metadata.e2e`` = ``{"status", "detail"}``, with status passed, failed,
not_run, not_reported (no line) or not_required (``none:``). The A2A task still completes when the
run did, but the vault card is finished ``done`` only for passed or not_required. Otherwise it is
finished ``blocked`` with the E2E problem first in its summary, and the status message carries a
WARNING. Task states, methods and error codes come from
``tools.a2a_protocol`` (A2A 1.0.0).

Limits: ``max_concurrent`` running executors (the rest are queued as SUBMITTED), a per-task
timeout backstop, and a delegation depth read from ``metadata.ao_depth``.

Cancel: ``CancelTask`` reports the task CANCELED at once and sets the task's ``threading.Event``,
which the executor receives as ``cancel_event``. The agent run stops (see ``agent_runner.run_task``)
and the concurrency slot is released when the executor returns. Every run gets ``env`` with
``AO_A2A_DEPTH`` (the child's depth), ``AO_PLATFORM``, ``AO_AGENT`` and ``AO_TASK_ID``. Executors
written without ``cancel_event``, ``env`` or ``permission_mode`` keyword arguments still work
(they receive fewer).
The depth is also written into the task card constraints.

Permissions: the gateway runs every task with the ``permission_mode`` it was started with
(``serve --permissions read|edit|full``, default ``edit``; see ``agent_runner.run_task``). Message
metadata cannot change it. A result with ``error`` fails the task. A completed result carrying
warnings (for example a denied permission) completes with those warnings in the status message.

Approvals: when the permission mode would ask a human (see ``acp_client.make_permission_policy``),
the task moves to INPUT_REQUIRED and a pending approval is listed by ``GET /admin/approvals``.
A human answers with ``POST /admin/approvals/<id>`` ``{"decision": "allow"|"deny"}``. Only ``allow``
lets the action run. An approval with no answer within ``approval_timeout`` seconds is denied, and the
task's final status says so. ``approval_timeout=0`` turns approvals off: every ask is denied at once.
An agent cannot approve its own request: no MCP or A2A method answers approvals. Cancelling a task,
finishing it, or shutting the gateway down denies its pending approvals. A blocking send returns on
INPUT_REQUIRED; a stream stays open until the task is terminal.

Model re-checks: publication follows the model_registry lock. An agent that is stale (config changed
or never checked in this project), unverified (CLI missing or not signed in) is re-checked by calling
``registry.recheck(platform)`` (a no-op when the registry has no such method). A published claude agent
is re-checked too, because its CLI can be removed after its lock entry was written. ``start()`` runs these
checks before serving. Later, the root card serves the last known state and the check runs in a
background thread, while agent cards and JSON-RPC calls wait briefly for it. A platform is checked
at most once per ``recheck_interval`` seconds and never twice at once; checks run outside the request
lock. Invalid entries are never published. ``status --json`` lists each configured agent with its
availability (published, stale, unverified, invalid) and reason.

CLI::

    python tools/a2a_gateway.py serve [--root .] [--home H] [--port 0] [--max-concurrent 3]
                                      [--max-depth 2] [--task-timeout 1800] [--recheck-interval 30]
                                      [--permissions edit] [--approval-timeout 300]
                                      [--host 127.0.0.1 --allow-remote]
    python tools/a2a_gateway.py status [--json] [--home H] [--root R]
    python tools/a2a_gateway.py stop [--home H]
    python tools/a2a_gateway.py token [--home H]        (prints the token file path, not the token)
"""
from __future__ import annotations

import argparse
import hmac
import inspect
import json
import math
import os
import re
import secrets
import signal
import sys
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

if __package__ in (None, ""):  # run as `python tools/a2a_gateway.py`: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import a2a_protocol as proto  # noqa: E402
from tools import agent_runner, model_registry, run_owner, task_card, vault  # noqa: E402
from tools.acp_client import DEFAULT_PERMISSION_MODE, PERMISSION_MODES  # noqa: E402

GATEWAY_VERSION = "1.0.0"
CHILD_ENV_PREFIX = "AO_"
DEFAULT_MAX_CONCURRENT = 3
DEFAULT_TASK_TIMEOUT = 1800.0
DEFAULT_MAX_DEPTH = 2
DEFAULT_TIMEOUT_GRACE = 30.0
DEFAULT_RECHECK_INTERVAL = 30.0
DEFAULT_APPROVAL_TIMEOUT = 300.0
APPROVAL_MEMORY = 512  # resolved approval ids kept so a repeat decision gets 409, not 404
APPROVAL_STATUS_LIMIT = 120
APPROVAL_PATH = re.compile(r"/admin/approvals/(?P<id>[A-Za-z0-9_-]{1,128})")
APPROVAL_DECISIONS = ("allow", "deny")
RECHECK_WAIT_SECONDS = 25.0  # how long an agent card or JSON-RPC call waits for a re-check
MAX_BODY_BYTES = 1 << 20
SUMMARY_LIMIT = 500
TITLE_LIMIT = 80
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
CANCEL_REASONS = ("cancelled", "canceled")
VAULT_AGENT = "a2a-gateway"
CODE_SKILL_ID = "code-task"
SUBAGENT_ROLE = "subagent"  # only these tasks carry an E2E verdict
E2E_PASSING = ("passed", "not_required")  # the vault card is done only with one of these
E2E_DETAIL_LIMIT = 200
_E2E_MARKUP = re.compile(r"[*_`]")  # bold, italics and code marks around the E2E line
_E2E_LEADING = re.compile(r"^[\s>#-]+")  # quote, heading and bullet marks before it
_E2E_LINE = re.compile(r"E2E\s*:\s*(?P<state>passed|failed|not\s+run)\b(?P<rest>.*)", re.IGNORECASE)
_DETAIL_SEPARATORS = "-\u2013\u2014:."  # hyphen, en dash, em dash, colon, full stop
AGENT_PATH = re.compile(r"/agents/(?P<agent>[^/]+)(?P<rest>/\.well-known/agent-card\.json|/)")
STREAMING_METHODS = (proto.METHOD_SEND_STREAMING_MESSAGE, proto.METHOD_SUBSCRIBE_TO_TASK)
SEND_METHODS = (proto.METHOD_SEND_MESSAGE, proto.METHOD_SEND_STREAMING_MESSAGE)


class _HomedRegistry:
    """Binds the model_registry module to one root and home (the default registry)."""

    def __init__(self, module, root: Path, home: Path):
        self._module = module
        self._root = root
        self._home = home

    def status_rows(self) -> list:
        return self._module.status_rows(root=self._root, home=self._home)

    def resolve(self, platform, role, root=None):
        return self._module.resolve(platform, role, root=self._root, home=self._home)

    def resolve_override(self, platform, model, effort=None):
        return self._module.resolve_override(platform, model, effort)

    def recheck(self, platform):
        """Re-classify one platform and write its lock entries in the project (local CLI list only)."""
        self._module.check(root=self._root, home=self._home, platforms=[platform])


def availability_of(row: dict) -> str:
    """Publication state of one registry row: published, stale, unverified, invalid, or not-set."""
    status = row.get("status")
    if status == "verified":
        return "published"
    if status == model_registry.STALE_LABEL:
        return "stale"  # includes a missing lock ("never checked") and a changed configuration
    if status in ("unverified", "invalid"):
        return status
    return "not-set"


def agent_availability(root, home=None) -> list[dict]:
    """Every configured agent with its availability and reason (read-only; no CLI is run)."""
    agents = []
    for row in model_registry.status_rows(root=Path(root), home=home):
        if row.get("model") is None:
            continue
        agents.append({
            "agent": f"{row['platform']}.{row['role']}",
            "platform": row["platform"],
            "role": row["role"],
            "model": row.get("model"),
            "effort": row.get("effort"),
            "availability": availability_of(row),
            "reason": row.get("reason") or "",
        })
    return agents


_RECHECK_AVAILABILITY = ("stale", "unverified")
# A published claude lock entry can outlive its CLI, so these platforms are re-checked while published too.
_CLI_PRESENCE_PLATFORMS = ("claude",)


def _needs_recheck(row: dict) -> bool:
    if availability_of(row) in _RECHECK_AVAILABILITY:
        return True
    return availability_of(row) == "published" and row.get("platform") in _CLI_PRESENCE_PLATFORMS


def _write_secret(path: Path, text: str) -> None:
    """Write a token file atomically with mode 0600 on POSIX (ignored on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}-{time.time_ns()}")
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def _pid_alive(pid: Any) -> bool:
    return run_owner.read_process_identity(pid) is not None


def _title(text: str) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return (first or "A2A task")[:TITLE_LIMIT]


def _child_env(platform: str, role: str, depth: int, task_id: str) -> dict[str, str]:
    """Environment for the agent run: the delegation depth of the child and the task identity."""
    return {
        f"{CHILD_ENV_PREFIX}A2A_DEPTH": str(depth + 1),
        f"{CHILD_ENV_PREFIX}PLATFORM": platform,
        f"{CHILD_ENV_PREFIX}AGENT": f"{platform}.{role}",
        f"{CHILD_ENV_PREFIX}TASK_ID": task_id,
    }


def _supported_kwargs(func: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Keep only the keywords ``func`` accepts, so executors written before cancel/env still work."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {name: kwargs[name] for name in ("timeout", "model", "effort") if name in kwargs}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {name: value for name, value in kwargs.items() if name in params}


def _iso_after(seconds: float) -> str:
    moment = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _one_line(text: Any, limit: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit - 3] + "..."


def _approval_subject(request: dict) -> str:
    return _one_line(request.get("command") or request.get("title") or "", APPROVAL_STATUS_LIMIT)


def _approval_status(request: dict) -> str:
    return f"waiting for approval: {request.get('kind') or 'unknown'} ({_approval_subject(request)})"


def _meta_str_list(metadata: dict, key: str) -> list[str]:
    """``metadata[key]`` as a list of strings (absent means empty); otherwise invalid params."""
    value = metadata.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise proto.A2AError(proto.ERR_INVALID_PARAMS, f"metadata.{key} must be a list of strings")
    return value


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
        return status, _one_line(detail, E2E_DETAIL_LIMIT)
    return None


def e2e_verdict(text: Any, scenario: str | None) -> dict:
    """E2E status of one subagent run: ``{"status", "detail"}``.

    ``scenario`` is the task's ``e2e`` input. A ``none: <reason>`` scenario is ``not_required``
    unless the worker reports a pass or a failure.
    """
    reason = task_card.e2e_reason(scenario)
    found = parse_e2e_line(text)
    if found is None:
        if reason is not None:
            return {"status": "not_required", "detail": _one_line(reason, E2E_DETAIL_LIMIT)}
        return {"status": "not_reported", "detail": "the reply has no E2E line"}
    status, detail = found
    if reason is not None and status == "not_run":
        return {"status": "not_required", "detail": _one_line(reason, E2E_DETAIL_LIMIT)}
    return {"status": status, "detail": detail}


def e2e_problem(verdict: dict) -> str:
    """A verdict that does not pass, as one line that starts with the status: ``E2E not run: ...``."""
    return f"E2E {verdict['status'].replace('_', ' ')}: {verdict['detail']}"


class ApprovalError(Exception):
    """An approval decision refused with an HTTP status (400, 404 or 409)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Gateway:
    """The gateway state, scheduler and JSON-RPC dispatch. HTTP is handled by ``_Handler``."""

    def __init__(self, root, home=None, *, executor: Callable[..., dict] | None = None,
                 registry: Any = None, host: str = "127.0.0.1", port: int = 0,
                 allow_remote: bool = False, max_concurrent: int = DEFAULT_MAX_CONCURRENT,
                 max_depth: int = DEFAULT_MAX_DEPTH, task_timeout: float = DEFAULT_TASK_TIMEOUT,
                 timeout_grace: float = DEFAULT_TIMEOUT_GRACE,
                 recheck_interval: float = DEFAULT_RECHECK_INTERVAL,
                 permission_mode: str = DEFAULT_PERMISSION_MODE,
                 approval_timeout: float = DEFAULT_APPROVAL_TIMEOUT):
        if host not in LOOPBACK_HOSTS and not allow_remote:
            raise ValueError(f"host {host!r} is not loopback; pass allow_remote (token still required)")
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        if max_depth < 0:
            raise ValueError("max_depth must be zero or more")
        if task_timeout <= 0:
            raise ValueError("task_timeout must be positive")
        if recheck_interval < 0:
            raise ValueError("recheck_interval must be zero or more")
        if permission_mode not in PERMISSION_MODES:
            raise ValueError(f"permission_mode must be one of {', '.join(PERMISSION_MODES)}")
        if not math.isfinite(float(approval_timeout)) or float(approval_timeout) < 0:
            raise ValueError("approval_timeout must be a finite number of seconds, zero or more")
        self.root = Path(root).resolve()
        self.home = Path(home) if home is not None else Path.home()
        self.host = host
        self.port_request = int(port)
        self.port: int | None = None
        self.url: str | None = None
        self.allow_remote = allow_remote
        self.max_concurrent = max_concurrent
        self.max_depth = max_depth
        self.task_timeout = float(task_timeout)
        self.timeout_grace = float(timeout_grace)
        self.recheck_interval = float(recheck_interval)
        self.permission_mode = permission_mode
        self.approval_timeout = float(approval_timeout)  # 0 disables approvals (every ask is denied)
        self.token = secrets.token_urlsafe(32)
        self.started_at: str | None = None
        self._registry = registry if registry is not None else _HomedRegistry(model_registry, self.root, self.home)
        self._executor = executor if executor is not None else self._default_executor
        self._cond = threading.Condition()
        self._tasks: dict[str, dict] = {}
        self._approvals: dict[str, dict] = {}  # pending only, oldest first (insertion order)
        self._resolved_approvals: OrderedDict[str, str] = OrderedDict()  # id -> decision, bounded
        self._queue: deque[str] = deque()
        self._running: set[str] = set()
        self._stopping = False
        self._stopped = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        # Re-check bookkeeping, guarded by _recheck_lock (never held while a check runs).
        self._recheck_lock = threading.Lock()
        self._check_run_lock = threading.Lock()  # one registry check at a time: they share the lock file
        self._rechecking: dict[str, threading.Event] = {}
        self._last_recheck: dict[str, float] = {}
        self.recheck_errors: dict[str, str] = {}

    # ----- lifecycle ------------------------------------------------------------------------

    def start(self) -> str:
        if self._server is not None:
            raise RuntimeError("gateway already started")
        existing = proto.read_state(self.home)
        if existing is not None and _pid_alive(existing.get("pid")):
            raise RuntimeError(f"a gateway is already running at {existing.get('url')}")
        try:  # initial checks run before the first request is served
            self._schedule_recheck(self._platforms_to_recheck(self._rows()), wait=RECHECK_WAIT_SECONDS)
        except Exception as exc:  # a broken models.toml must not stop the gateway from starting
            self._log(f"a2a initial registry check failed: {exc}")
        server = _Server((self.host, self.port_request), _Handler)
        server.gateway = self
        self._server = server
        self.port = int(server.server_address[1])
        self.url = f"http://{self.host}:{self.port}"
        self.started_at = proto.now_iso()
        _write_secret(proto.token_path(self.home), self.token)
        run_owner.atomic_write_json(proto.state_path(self.home), {
            "url": self.url,
            "port": self.port,
            "host": self.host,
            "pid": os.getpid(),
            "root": str(self.root),
            "started_at": self.started_at,
            "spec_version": proto.SPEC_VERSION,
        })
        self._thread = threading.Thread(target=server.serve_forever, name="a2a-http", daemon=True)
        self._thread.start()
        return self.url

    def shutdown(self) -> None:
        """Stop accepting requests, wake streams, remove the state file. Safe to call twice."""
        with self._cond:
            if self._stopping:
                return
            self._stopping = True
            self._release_approvals_locked(reason="gateway shutdown")
            self._cond.notify_all()
        server = self._server
        if server is not None and self._thread is not None and self._thread.is_alive():
            server.shutdown()
        if server is not None:
            server.server_close()
        try:
            proto.state_path(self.home).unlink()
        except FileNotFoundError:
            pass
        self._stopped.set()

    def stop(self) -> None:
        self.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def wait_stopped(self, timeout: float) -> bool:
        return self._stopped.wait(timeout)

    # ----- registry and cards ---------------------------------------------------------------

    def _rows(self) -> dict[str, dict]:
        return {f"{row['platform']}.{row['role']}": row for row in self._registry.status_rows()}

    @staticmethod
    def _platforms_to_recheck(rows: dict[str, dict]) -> set[str]:
        return {row["platform"] for row in rows.values() if _needs_recheck(row)}

    def _schedule_recheck(self, platforms, *, wait: float = 0.0) -> None:
        """Start a background re-check for each platform that is not throttled or already running.

        With ``wait`` > 0 the caller blocks at most that long for the checks it touched (including
        one started earlier by another request). Nothing here holds the request lock.
        """
        pending: list[threading.Event] = []
        with self._recheck_lock:
            now = time.monotonic()
            for platform in sorted(platforms):
                if platform in self._rechecking:
                    pending.append(self._rechecking[platform])
                    continue
                last = self._last_recheck.get(platform)
                if last is not None and now - last < self.recheck_interval:
                    continue
                done = threading.Event()
                self._rechecking[platform] = done
                self._last_recheck[platform] = now
                threading.Thread(target=self._run_recheck, args=(platform, done),
                                 name=f"a2a-recheck-{platform}", daemon=True).start()
                pending.append(done)
        if wait > 0 and pending:
            deadline = time.monotonic() + wait
            for done in pending:
                done.wait(max(0.0, deadline - time.monotonic()))

    def _run_recheck(self, platform: str, done: threading.Event) -> None:
        try:
            with self._check_run_lock:
                recheck = getattr(self._registry, "recheck", None)
                if callable(recheck):
                    recheck(platform)
            with self._recheck_lock:
                self.recheck_errors.pop(platform, None)
        except Exception as exc:  # the next check is still allowed after the interval
            with self._recheck_lock:
                self.recheck_errors[platform] = str(exc)
            self._log(f"a2a registry re-check for {platform} failed: {exc}")
        finally:
            with self._recheck_lock:
                self._rechecking.pop(platform, None)
            done.set()

    def _agent_row(self, agent_id: str, *, wait: float) -> dict | None:
        """The agent's registry row; a stale or unverified platform is re-checked first."""
        rows = self._rows()
        row = rows.get(agent_id)
        if row is not None and _needs_recheck(row):
            self._schedule_recheck({row["platform"]}, wait=wait)
            if wait > 0:
                rows = self._rows()
                row = rows.get(agent_id)
        return row

    def refresh_agent(self, agent_id: str, *, wait: float = 0.0) -> None:
        """Re-check the agent's platform when it is stale or unverified (used before a JSON-RPC call)."""
        self._agent_row(agent_id, wait=wait)

    def published_row(self, agent_id: str, *, wait: float = 0.0) -> dict | None:
        row = self._agent_row(agent_id, wait=wait)
        if row is None or availability_of(row) != "published":
            return None
        return row

    def _published_or_raise(self, agent_id: str) -> dict:
        row = self._agent_row(agent_id, wait=0.0)
        if row is None:
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, f"unknown agent {agent_id!r}")
        if availability_of(row) != "published":
            raise proto.A2AError(
                proto.ERR_INVALID_PARAMS,
                f"agent {agent_id!r} is not published (status: {row.get('status')}); "
                f"run model_setup for {row['platform']}.{row['role']}",
            )
        return row

    def _security_fields(self) -> dict:
        return {
            "version": GATEWAY_VERSION,
            "capabilities": {"streaming": True, "pushNotifications": False},
            "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {
                "scheme": "Bearer",
                "description": "Token in the gateway token file (see the token command).",
            }}},
            "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
        }

    def _interface(self, agent_id: str) -> dict:
        return {
            "url": f"{self.url}{proto.agent_endpoint_path(agent_id)}",
            "protocolBinding": proto.PROTOCOL_BINDING_JSONRPC,
            "protocolVersion": proto.PROTOCOL_VERSION,
        }

    def agent_card(self, agent_id: str, row: dict) -> dict:
        platform, role = row["platform"], row["role"]
        effort = row.get("effort") or "default"
        card = {
            "name": f"{platform} {role} agent",
            "description": (f"Runs {role} coding tasks on {platform} with model {row.get('model')} "
                            f"(effort {effort}). Delegation depth limit {self.max_depth}."),
            "supportedInterfaces": [self._interface(agent_id)],
            "skills": [{
                "id": CODE_SKILL_ID,
                "name": "Code task",
                "description": "Carries out a coding task in the project root; the message text is the goal.",
                "tags": [platform, role],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
            }],
        }
        card.update(self._security_fields())
        return card

    def root_card(self) -> dict:
        rows = self._rows()
        # Serve the last known state; a stale platform is re-checked in the background for later requests.
        self._schedule_recheck(self._platforms_to_recheck(rows))
        agents = {aid: row for aid, row in rows.items() if availability_of(row) == "published"}
        skills = [{
            "id": aid,
            "name": f"{row['platform']} {row['role']}",
            "description": f"Model {row.get('model')} (effort {row.get('effort') or 'default'}).",
            "tags": [row["platform"], row["role"]],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
        } for aid, row in sorted(agents.items())]
        card = {
            "name": "auto-orchestrator A2A gateway",
            "description": "Local gateway on loopback exposing verified model roles as A2A agents.",
            "supportedInterfaces": [self._interface(aid) for aid in sorted(agents)],
            "skills": skills,
        }
        card.update(self._security_fields())
        return card

    # ----- request guards -------------------------------------------------------------------

    def _allowed_hosts(self) -> set[str]:
        allowed = set(LOOPBACK_HOSTS)
        if self.allow_remote:
            allowed.add(self.host.lower())
        return allowed

    def refusal(self, headers) -> tuple[int, str] | None:
        """Host (DNS rebinding) and Origin (browser CSRF) guards. None means allowed."""
        host = (headers.get("Host") or "").strip()
        if host.startswith("["):
            name = host[1:].split("]")[0]
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if not host or name.lower() not in self._allowed_hosts():
            return 403, "Host header not allowed"
        origin = headers.get("Origin")
        if origin is not None and origin.strip().lower() != "null":
            return 403, "cross-origin requests are refused"
        return None

    def authorized(self, authorization: str | None) -> bool:
        if not authorization:
            return False
        scheme, _, token = authorization.strip().partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return False
        return hmac.compare_digest(token.strip().encode("utf-8"), self.token.encode("utf-8"))

    # ----- tasks ----------------------------------------------------------------------------

    def _task_json(self, rec: dict) -> dict:
        task: dict[str, Any] = {
            "id": rec["id"],
            "contextId": rec["context_id"],
            "status": proto.make_status(rec["state"], timestamp=rec["timestamp"],
                                        message=rec["status_message"]),
            "artifacts": list(rec["artifacts"]),
            "history": list(rec["history"]),
            "metadata": {
                "agentId": rec["agent_id"],
                "platform": rec["platform"],
                "role": rec["role"],
                "model": rec["model"],
                "effort": rec["effort"],
                "depth": rec["depth"],
                "vaultTaskId": rec["vault_id"],
            },
        }
        if rec["warnings"]:
            task["metadata"]["warnings"] = list(rec["warnings"])
        if rec.get("e2e") is not None:
            task["metadata"]["e2e"] = dict(rec["e2e"])
        return task

    def _persist_locked(self, rec: dict) -> None:
        directory = self.root / proto.STATE_DIR_NAME / proto.A2A_DIR_NAME / "tasks"
        try:
            run_owner.atomic_write_json(directory / f"{rec['id']}.json", self._task_json(rec))
        except OSError as exc:
            rec["warnings"].append(f"persist failed: {exc}")

    def _set_state_locked(self, rec: dict, state: str, *, status_text: str | None = None) -> None:
        rec["state"] = state
        rec["timestamp"] = proto.now_iso()
        rec["status_message"] = None
        if status_text is not None:
            rec["status_message"] = proto.make_message(
                status_text, role=proto.ROLE_AGENT, context_id=rec["context_id"], task_id=rec["id"])
        status = proto.make_status(state, timestamp=rec["timestamp"], message=rec["status_message"])
        rec["events"].append({"statusUpdate": {"taskId": rec["id"], "contextId": rec["context_id"],
                                               "status": status}})
        self._persist_locked(rec)
        self._cond.notify_all()

    def _add_artifact_locked(self, rec: dict, text: str) -> None:
        artifact = proto.make_artifact(text)
        rec["artifacts"].append(artifact)
        rec["events"].append({"artifactUpdate": {"taskId": rec["id"], "contextId": rec["context_id"],
                                                 "artifact": artifact, "lastChunk": True}})
        self._cond.notify_all()

    def _lookup_locked(self, agent_id: str, task_id: Any) -> dict:
        if not isinstance(task_id, str) or not task_id:
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "params.id must be a task id")
        rec = self._tasks.get(task_id)
        if rec is None or rec["agent_id"] != agent_id:
            raise proto.A2AError(proto.ERR_TASK_NOT_FOUND, f"task {task_id} not found")
        return rec

    def submit(self, agent_id: str, params: dict) -> dict:
        """Validate a SendMessage/SendStreamingMessage request and queue its task."""
        row = self._published_or_raise(agent_id)
        message = params.get("message")
        try:
            text = proto.text_from_message(message)
        except ValueError as exc:
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, str(exc)) from None
        metadata = params.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "params.metadata must be an object")
        depth = metadata.get("ao_depth", 0)
        if type(depth) is not int or depth < 0:
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "metadata.ao_depth must be an integer >= 0")
        if depth > self.max_depth:
            raise proto.A2AError(proto.ERR_INVALID_PARAMS,
                                 f"delegation depth {depth} exceeds the limit {self.max_depth}")
        files = _meta_str_list(metadata, "files")
        acceptance = _meta_str_list(metadata, "acceptance")
        tests = _meta_str_list(metadata, "tests")
        e2e = metadata.get("e2e")
        if e2e is not None and not isinstance(e2e, str):
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "metadata.e2e must be a string")
        try:  # the same checks the card makes, now, so the caller gets invalid params and no task
            docs = task_card.doc_refs(self.root, _meta_str_list(metadata, "docs"))
            task_card.e2e_reason(e2e)
        except task_card.TaskCardError as exc:
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, str(exc)) from None
        model = metadata.get("model")
        effort = metadata.get("effort")
        if model is not None and not isinstance(model, str):
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "metadata.model must be a string")
        if effort is not None and not isinstance(effort, str):
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "metadata.effort must be a string")
        configuration = params.get("configuration") or {}
        if not isinstance(configuration, dict):
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "params.configuration must be an object")
        return_immediately = configuration.get("returnImmediately", True)
        if not isinstance(return_immediately, bool):
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, "configuration.returnImmediately must be a boolean")

        context_id = message.get("contextId") if isinstance(message.get("contextId"), str) else proto.new_id()
        task_id = proto.new_id()
        now = proto.now_iso()
        rec: dict[str, Any] = {
            "id": task_id,
            "context_id": context_id,
            "agent_id": agent_id,
            "platform": row["platform"],
            "role": row["role"],
            "model": model or row.get("model"),
            "effort": effort or row.get("effort"),
            "text": text,
            "files": files,
            "docs": docs,
            "tests": tests,
            "acceptance": acceptance,
            "e2e_scenario": e2e or None,
            "e2e": None,  # {"status", "detail"} once a subagent run has finished
            "depth": depth,
            "cancel_event": threading.Event(),
            "override_model": model,
            "override_effort": effort,
            "state": proto.TASK_STATE_SUBMITTED,
            "timestamp": now,
            "status_message": None,
            "history": [message],
            "artifacts": [],
            "events": [],
            "vault_id": None,
            "warnings": [],
            "pending_approvals": set(),
            "approval_notes": [],
            "blocking": not return_immediately,
        }
        with self._cond:
            rec["events"].append({"task": self._task_json(rec)})
            self._tasks[task_id] = rec
            self._persist_locked(rec)
            self._queue.append(task_id)
            self._dispatch_locked()
            self._cond.notify_all()
        self._log(f"a2a task {task_id} submitted to {agent_id} (depth {depth})")
        return rec

    def dispatch(self, agent_id: str, method: str, params: dict) -> dict:
        """Non-streaming JSON-RPC methods. Raises A2AError for protocol errors."""
        if method == proto.METHOD_SEND_MESSAGE:
            rec = self.submit(agent_id, params)
            if rec["blocking"]:
                self._wait_until_settled(rec, self.task_timeout + self.timeout_grace + 5.0)
            with self._cond:
                return {"task": self._task_json(rec)}
        if method == proto.METHOD_GET_TASK:
            with self._cond:
                return self._task_json(self._lookup_locked(agent_id, params.get("id")))
        if method == proto.METHOD_CANCEL_TASK:
            return self.cancel(agent_id, params.get("id"))
        if method == proto.METHOD_LIST_TASKS:
            with self._cond:
                tasks = [self._task_json(rec) for rec in self._tasks.values() if rec["agent_id"] == agent_id]
            context = params.get("contextId")
            if isinstance(context, str) and context:
                tasks = [t for t in tasks if t["contextId"] == context]
            tasks.sort(key=lambda t: t["status"]["timestamp"], reverse=True)
            return {"tasks": tasks, "nextPageToken": "", "pageSize": len(tasks), "totalSize": len(tasks)}
        if method in proto.PUSH_NOTIFICATION_METHODS:
            raise proto.A2AError(proto.ERR_PUSH_NOT_SUPPORTED, "push notifications are not supported")
        if method == proto.METHOD_GET_EXTENDED_AGENT_CARD:
            raise proto.A2AError(proto.ERR_EXTENDED_CARD_NOT_CONFIGURED, "no extended agent card")
        if method in STREAMING_METHODS:
            raise proto.A2AError(proto.ERR_INVALID_PARAMS, f"{method} is a streaming method; use the SSE path")
        raise proto.A2AError(proto.ERR_METHOD_NOT_FOUND, f"method not found: {method}")

    def open_stream(self, agent_id: str, method: str, params: dict) -> dict:
        """Streaming JSON-RPC methods. Returns the task record whose events are streamed."""
        if method == proto.METHOD_SEND_STREAMING_MESSAGE:
            return self.submit(agent_id, params)
        with self._cond:
            return self._lookup_locked(agent_id, params.get("id"))

    def iter_events(self, rec: dict):
        """Yield StreamResponse objects from the start until a terminal state or shutdown."""
        index = 0
        while True:
            with self._cond:
                while index >= len(rec["events"]) and not proto.is_terminal(rec["state"]) and not self._stopping:
                    self._cond.wait(1.0)
                pending = list(rec["events"][index:])
                ended = proto.is_terminal(rec["state"]) or self._stopping
            for event in pending:
                index += 1
                yield event
            if ended:
                return

    def _wait_until_settled(self, rec: dict, timeout: float) -> None:
        """Wait until the task is terminal or waiting for a human (INPUT_REQUIRED), or the gateway stops."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._is_settled(rec["state"]) and not self._stopping:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._cond.wait(min(remaining, 1.0))

    def cancel(self, agent_id: str, task_id: Any) -> dict:
        with self._cond:
            rec = self._lookup_locked(agent_id, task_id)
            if proto.is_terminal(rec["state"]):
                raise proto.A2AError(proto.ERR_TASK_NOT_CANCELABLE,
                                     f"task {task_id} is already {rec['state']}")
            if rec["id"] in self._queue:
                self._queue.remove(rec["id"])
            self._set_state_locked(rec, proto.TASK_STATE_CANCELED, status_text="canceled by request")
            rec["cancel_event"].set()  # stops the agent run; the slot is freed when the executor returns
            self._release_approvals_locked(rec["id"], reason="task canceled")
            # The vault card is finished inside the same critical section, so a reader that sees
            # CANCELED also sees the card as blocked.
            if rec["vault_id"]:
                self._vault_finish(rec, rec["vault_id"], "blocked", "canceled")
            return self._task_json(rec)

    # ----- scheduler and execution ----------------------------------------------------------

    def _dispatch_locked(self) -> None:
        while self._queue and len(self._running) < self.max_concurrent:
            task_id = self._queue.popleft()
            rec = self._tasks[task_id]
            if rec["state"] != proto.TASK_STATE_SUBMITTED:
                continue
            self._running.add(task_id)
            threading.Thread(target=self._supervise, args=(task_id,),
                             name=f"a2a-task-{task_id[:8]}", daemon=True).start()

    def _supervise(self, task_id: str) -> None:
        try:
            self._run(task_id)
        except Exception as exc:  # never leave a task stuck in WORKING
            self._finish(task_id, proto.TASK_STATE_FAILED, error=f"gateway error: {exc}")
        finally:
            with self._cond:
                self._running.discard(task_id)
                self._dispatch_locked()
                self._cond.notify_all()

    def _run(self, task_id: str) -> None:
        with self._cond:
            rec = self._tasks[task_id]
            if rec["state"] != proto.TASK_STATE_SUBMITTED:
                return
        depth_line = (f"A2A delegation depth {rec['depth']} of max {self.max_depth}; "
                      "do not delegate further than this depth")
        try:
            created = task_card.create_task(
                self.root, _title(rec["text"]), rec["text"], platform=rec["platform"], role=rec["role"],
                files=rec["files"] or None, constraints=[depth_line], acceptance=rec["acceptance"] or None,
                docs=rec["docs"] or None, tests=rec["tests"] or None, e2e=rec["e2e_scenario"],
                registry=self._registry)
            task_card.start_task(self.root, created["task_id"])
        except Exception as exc:
            self._finish(task_id, proto.TASK_STATE_FAILED, error=f"could not create task card: {exc}")
            return
        vault_id = created["task_id"]
        with self._cond:
            rec["vault_id"] = vault_id
            if rec["state"] == proto.TASK_STATE_CANCELED:  # canceled while the card was being created
                self._vault_finish(rec, vault_id, "blocked", "canceled")
                return
            # WORKING only once the vault card exists: a client that sees WORKING (and cancels)
            # always finds vaultTaskId, and cancel() closes the card under the same lock. Card
            # creation is slow enough on Windows for the old order to race.
            self._set_state_locked(rec, proto.TASK_STATE_WORKING)

        box: dict[str, Any] = {}
        approver = (lambda request: self._request_approval(task_id, request)) if self.approval_timeout > 0 else None
        kwargs = _supported_kwargs(self._executor, {
            "timeout": self.task_timeout, "model": rec["override_model"], "effort": rec["override_effort"],
            "env": _child_env(rec["platform"], rec["role"], rec["depth"], task_id),
            "cancel_event": rec["cancel_event"],
            "permission_mode": self.permission_mode,  # fixed at startup; never read from the request
            "approver": approver,  # None when approvals are disabled: every ask is denied
        })

        def call() -> None:
            try:
                box["result"] = self._executor(rec["platform"], rec["role"], created["card"],
                                               self.root, **kwargs)
            except BaseException as exc:  # reported as a failed task below
                box["error"] = exc

        worker = threading.Thread(target=call, name=f"a2a-exec-{task_id[:8]}", daemon=True)
        worker.start()
        worker.join(self.task_timeout + self.timeout_grace)
        if worker.is_alive():
            self._finish(task_id, proto.TASK_STATE_FAILED,
                         error=f"timed out after {self.task_timeout:g} s")
            return
        if "error" in box:
            self._finish(task_id, proto.TASK_STATE_FAILED, error=f"{type(box['error']).__name__}: {box['error']}")
            return
        result = box.get("result")
        if not isinstance(result, dict):
            self._finish(task_id, proto.TASK_STATE_FAILED, error="executor returned no result")
            return
        if result.get("error"):
            self._finish(task_id, proto.TASK_STATE_FAILED, error=str(result["error"]))
            return
        if str(result.get("stop_reason") or "").lower() in CANCEL_REASONS:
            self._finish(task_id, proto.TASK_STATE_CANCELED, error="agent reported the run was cancelled")
            return
        warnings = [str(w) for w in (result.get("warnings") or []) if w]
        reply = str(result.get("text") or "")
        verdict = None
        if rec["role"] == SUBAGENT_ROLE:
            verdict = e2e_verdict(reply, rec["e2e_scenario"])
            if verdict["status"] not in E2E_PASSING:
                warnings.append(f"WARNING: {e2e_problem(verdict)}. The vault task stays blocked until E2E passes.")
        self._finish(task_id, proto.TASK_STATE_COMPLETED, text=reply,
                     status_text="; ".join(warnings) or None, e2e=verdict)

    def _finish(self, task_id: str, state: str, *, text: str | None = None, error: str | None = None,
                status_text: str | None = None, e2e: dict | None = None) -> bool:
        with self._cond:
            rec = self._tasks[task_id]
            if proto.is_terminal(rec["state"]):
                return False
            notes = list(rec["approval_notes"])  # approval timeouts stay visible in the final status
            if e2e is not None:
                rec["e2e"] = dict(e2e)  # set before the state is persisted, so the record carries it
            if state == proto.TASK_STATE_COMPLETED:
                self._add_artifact_locked(rec, text or "")
                self._set_state_locked(rec, state, status_text="; ".join(m for m in [status_text, *notes] if m) or None)
                summary = (text or "")[:SUMMARY_LIMIT]
                vault_status = "done"
                if e2e is not None and e2e["status"] not in E2E_PASSING:
                    vault_status = "blocked"
                    summary = _one_line(f"{e2e_problem(e2e)}. Reply: {text or ''}", SUMMARY_LIMIT)
            else:
                self._set_state_locked(rec, state, status_text="; ".join(m for m in [error or state, *notes] if m))
                summary = (error or "")[:SUMMARY_LIMIT]
                vault_status = "blocked"
            self._release_approvals_locked(task_id, reason="task ended")
            if rec["vault_id"]:
                self._vault_finish(rec, rec["vault_id"], vault_status, summary)
        return True

    def _vault_finish(self, rec: dict, vault_id: str, status: str, summary: str) -> None:
        """Finish the vault card. Callers hold ``self._cond`` (re-entrant) so state and card agree."""
        try:
            task_card.finish_task(self.root, vault_id, status=status, summary=summary or None)
        except Exception as exc:
            rec["warnings"].append(f"vault finish failed: {exc}")
            self._persist_locked(rec)

    def _log(self, text: str) -> None:
        try:
            vault.append_log(self.root, text, agent=VAULT_AGENT)
        except Exception:
            pass  # the log is advisory; a vault failure must not fail the request

    # ----- approvals ------------------------------------------------------------------------

    @staticmethod
    def _is_settled(state: str) -> bool:
        """States that end a blocking send: terminal, or waiting for a human approval."""
        return proto.is_terminal(state) or state == proto.TASK_STATE_INPUT_REQUIRED

    def _request_approval(self, task_id: str, request: dict) -> bool:
        """The task's approver, called on the agent's worker thread. Blocks until decided.

        Only an ``allow`` decision returns True. Timeout, deny, cancel, task end and shutdown all
        return False. Several approvals may be pending for one task at once.
        """
        with self._cond:
            rec = self._tasks.get(task_id)
            if rec is None or self._stopping or proto.is_terminal(rec["state"]) or rec["cancel_event"].is_set():
                return False
            approval = {
                "id": secrets.token_urlsafe(16),
                "task_id": task_id,
                "request": dict(request),
                "created_at": proto.now_iso(),
                "expires_at": _iso_after(self.approval_timeout),
                "deadline": time.monotonic() + self.approval_timeout,
                "decision": None,
            }
            self._approvals[approval["id"]] = approval
            rec["pending_approvals"].add(approval["id"])
            if rec["state"] == proto.TASK_STATE_WORKING:
                self._set_state_locked(rec, proto.TASK_STATE_INPUT_REQUIRED,
                                       status_text=_approval_status(approval["request"]))
            self._cond.notify_all()
            while approval["decision"] is None:
                remaining = approval["deadline"] - time.monotonic()
                if remaining <= 0:
                    self._decide_locked(approval, "timeout")
                    break
                self._cond.wait(min(remaining, 1.0))
            return approval["decision"] == "allow"

    def _decide_locked(self, approval: dict, decision: str, *, reason: str | None = None) -> None:
        """Record one decision (allow, deny or timeout). Callers hold ``self._cond``. A second call is a no-op."""
        if approval["decision"] is not None:
            return
        approval["decision"] = decision
        self._approvals.pop(approval["id"], None)
        self._resolved_approvals[approval["id"]] = decision
        while len(self._resolved_approvals) > APPROVAL_MEMORY:
            self._resolved_approvals.popitem(last=False)
        rec = self._tasks[approval["task_id"]]
        rec["pending_approvals"].discard(approval["id"])
        request = approval["request"]
        kind = request.get("kind") or "unknown"
        if decision == "timeout":
            note = f"approval timed out for {kind}: {_approval_subject(request)}"
            rec["approval_notes"].append(note)
            rec["warnings"].append(note)
            self._persist_locked(rec)
        if not rec["pending_approvals"] and rec["state"] == proto.TASK_STATE_INPUT_REQUIRED:
            self._set_state_locked(rec, proto.TASK_STATE_WORKING)
        self._cond.notify_all()
        suffix = f" ({reason})" if reason else ""
        self._log(f"a2a approval {decision}: agent {rec['agent_id']} kind {kind} "
                  f"title {_one_line(request.get('title') or '', APPROVAL_STATUS_LIMIT)}{suffix}")

    def _expire_approvals_locked(self) -> None:
        now = time.monotonic()
        for approval in list(self._approvals.values()):
            if approval["deadline"] <= now:
                self._decide_locked(approval, "timeout")

    def _release_approvals_locked(self, task_id: str | None = None, *, reason: str) -> None:
        """Deny the pending approvals of one task, or of every task when ``task_id`` is None."""
        for approval in list(self._approvals.values()):
            if task_id is None or approval["task_id"] == task_id:
                self._decide_locked(approval, "deny", reason=reason)

    def _approval_json_locked(self, approval: dict) -> dict:
        rec = self._tasks[approval["task_id"]]
        return {**approval["request"], "id": approval["id"], "task_id": approval["task_id"],
                "vault_task_id": rec["vault_id"], "agent": rec["agent_id"], "platform": rec["platform"],
                "role": rec["role"], "created_at": approval["created_at"],
                "expires_at": approval["expires_at"]}

    def list_approvals(self) -> dict:
        """Pending approvals, oldest first (``GET /admin/approvals``)."""
        with self._cond:
            self._expire_approvals_locked()
            items = [self._approval_json_locked(approval) for approval in self._approvals.values()]
        return {"approvals": items, "timeout_seconds": self.approval_timeout, "root": str(self.root)}

    def decide_approval(self, approval_id: str, decision: str) -> dict:
        """Answer one approval once (``POST /admin/approvals/<id>``). Raises ApprovalError."""
        with self._cond:
            self._expire_approvals_locked()
            approval = self._approvals.get(approval_id)
            if approval is not None:
                self._decide_locked(approval, decision)
                return {"id": approval_id, "decision": decision, "status": "resolved"}
            if approval_id in self._resolved_approvals:
                raise ApprovalError(409, "approval already decided or expired")
            raise ApprovalError(404, "unknown approval id")

    def _default_executor(self, platform, role, prompt, root, **kwargs) -> dict:
        return agent_runner.run_task(platform, role, prompt, root=root, registry=self._registry, **kwargs)


# ----- HTTP layer ---------------------------------------------------------------------------

class _Server(ThreadingHTTPServer):
    daemon_threads = True
    gateway: Gateway

    def handle_error(self, request, client_address):
        # A client that drops its connection (readiness probes, keep-alive close) makes Windows
        # raise WinError 10054; that is not a gateway fault, so keep the log free of tracebacks.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "auto-orchestrator-a2a"
    sys_version = ""

    @property
    def gw(self) -> Gateway:
        return self.server.gateway  # type: ignore[attr-defined]

    def log_message(self, format, *args) -> None:  # noqa: A002 - BaseHTTPRequestHandler signature
        return

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def _route(self, verb: str) -> None:
        gw = self.gw
        try:
            refused = gw.refusal(self.headers)
            if refused is not None:
                self._send_json(refused[0], {"error": refused[1]})
                return
            path = urlsplit(self.path).path
            if verb == "GET" and path == proto.AGENT_CARD_PATH:
                self._send_json(200, gw.root_card())
                return
            if not gw.authorized(self.headers.get("Authorization")):
                self._send_json(401, {"error": "missing or invalid bearer token"},
                                {"WWW-Authenticate": "Bearer"})
                return
            if verb == "POST" and path == "/admin/shutdown":
                self._send_json(200, {"stopping": True})
                threading.Thread(target=gw.shutdown, name="a2a-shutdown", daemon=True).start()
                return
            if verb == "GET" and path == "/admin/approvals":
                self._send_json(200, gw.list_approvals())
                return
            approval_match = APPROVAL_PATH.fullmatch(path)
            if verb == "POST" and approval_match is not None:
                self._handle_decision(approval_match.group("id"))
                return
            match = AGENT_PATH.fullmatch(path)
            if match is None:
                self._send_json(404, {"error": "not found"})
                return
            agent_id = unquote(match.group("agent"))
            if match.group("rest") == "/":
                if verb != "POST":
                    self._send_json(404, {"error": "not found"})
                    return
                self._handle_rpc(agent_id)
                return
            if verb != "GET" or match.group("rest") != proto.AGENT_CARD_PATH:
                self._send_json(404, {"error": "not found"})
                return
            row = gw.published_row(agent_id, wait=RECHECK_WAIT_SECONDS)
            if row is None:
                self._send_json(404, {"error": f"agent {agent_id!r} is not published"})
                return
            self._send_json(200, gw.agent_card(agent_id, row))
        except Exception as exc:  # last resort; the server must keep serving
            self._send_json(500, {"error": f"internal error: {exc}"})

    def _handle_decision(self, approval_id: str) -> None:
        body = self._read_admin_body()
        if body is None:
            return
        decision = body.get("decision")
        if decision not in APPROVAL_DECISIONS:
            self._send_json(400, {"error": 'decision must be "allow" or "deny"'})
            return
        try:
            result = self.gw.decide_approval(approval_id, decision)
        except ApprovalError as exc:
            self._send_json(exc.status, {"error": exc.message})
            return
        self._send_json(200, result)

    def _read_admin_body(self) -> dict | None:
        """A JSON object request body within MAX_BODY_BYTES; otherwise an error is sent and None returned."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "request body too large"})
            return None
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"error": "body must be JSON"})
            return None
        if not isinstance(body, dict):
            self._send_json(400, {"error": "body must be a JSON object"})
            return None
        return body

    def _handle_rpc(self, agent_id: str) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, proto.jsonrpc_error(None, proto.ERR_PARSE, "invalid Content-Length"))
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, proto.jsonrpc_error(None, proto.ERR_INVALID_REQUEST, "request body too large"))
            return
        raw = self.rfile.read(length) if length else b""
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, proto.jsonrpc_error(None, proto.ERR_PARSE, "parse error"))
            return
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            rid = request.get("id") if isinstance(request, dict) else None
            self._send_json(400, proto.jsonrpc_error(rid, proto.ERR_INVALID_REQUEST, "invalid JSON-RPC request"))
            return
        rid = request.get("id")
        method = request["method"]
        params = request.get("params") if request.get("params") is not None else {}
        if not isinstance(params, dict):
            self._send_json(200, proto.jsonrpc_error(rid, proto.ERR_INVALID_PARAMS, "params must be an object"))
            return
        # Sends wait (briefly) for a re-check of a stale platform; other methods only kick one off.
        self.gw.refresh_agent(agent_id, wait=RECHECK_WAIT_SECONDS if method in SEND_METHODS else 0.0)
        try:
            if method in STREAMING_METHODS:
                record = self.gw.open_stream(agent_id, method, params)
            else:
                result = self.gw.dispatch(agent_id, method, params)
        except proto.A2AError as exc:
            self._send_json(200, proto.jsonrpc_error(rid, exc.code, exc.message, exc.data))
            return
        if method in STREAMING_METHODS:
            self._stream(rid, record)
            return
        self._send_json(200, proto.jsonrpc_result(rid, result))

    def _stream(self, rid: Any, record: dict) -> None:
        self.send_response(200)
        self.send_header("Content-Type", proto.MEDIA_SSE)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            for event in self.gw.iter_events(record):
                frame = proto.jsonrpc_result(rid, event)
                self.wfile.write(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send_json(self, status: int, payload: Any, headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", proto.MEDIA_JSON)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if status >= 400:
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)


# ----- CLI ----------------------------------------------------------------------------------

def _serve(gateway: Gateway, out) -> int:
    try:
        gateway.start()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"A2A gateway listening at {gateway.url} (pid {os.getpid()})", file=out, flush=True)
    print(f"token file: {proto.token_path(gateway.home)}", file=out, flush=True)
    try:
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=gateway.shutdown, daemon=True).start())
    except (ValueError, OSError):
        pass  # not in the main thread or unsupported platform
    try:
        while not gateway.wait_stopped(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        gateway.stop()
    return 0


def _status(home: Path, as_json: bool, out, root=None) -> int:
    state = proto.read_state(home)
    if state is None:
        payload = {"running": False}
        rc = 1
    elif not _pid_alive(state.get("pid")):
        payload = {"running": False, "stale": True, "url": state.get("url"), "pid": state.get("pid")}
        rc = 1
    else:
        payload = {"running": True, "url": state.get("url"), "pid": state.get("pid"),
                   "root": state.get("root"), "started_at": state.get("started_at"),
                   "spec_version": state.get("spec_version")}
        rc = 0
    # Read-only: the registry state as it is now (no CLI list is run and nothing is re-checked).
    agents_root = root or (state or {}).get("root") or "."
    try:
        payload["agents"] = agent_availability(agents_root, home)
    except Exception as exc:  # a broken models.toml is reported, not hidden
        payload["agents"] = []
        payload["agents_error"] = str(exc)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=out)
        return rc
    if payload["running"]:
        print(f"running at {payload['url']} (pid {payload['pid']}, root {payload['root']})", file=out)
    elif payload.get("stale"):
        print(f"stale state file (pid {payload['pid']} is not alive); run stop to clean it up", file=out)
    else:
        print("not running", file=out)
    if payload.get("agents_error"):
        print(f"agents: could not read model config: {payload['agents_error']}", file=out)
    for agent in payload["agents"]:
        detail = f" ({agent['reason']})" if agent["reason"] else ""
        print(f"  {agent['agent']:<32} {agent['availability']:<12} {agent['model']}{detail}", file=out)
    return rc


def _stop(home: Path, out) -> int:
    state = proto.read_state(home)
    if state is None:
        print("not running", file=out)
        return 0
    if not _pid_alive(state.get("pid")):
        try:
            proto.state_path(home).unlink()
        except FileNotFoundError:
            pass
        print("stale state file removed; gateway was not running", file=out)
        return 0
    try:
        token = proto.token_path(home).read_text(encoding="utf-8").strip()
    except OSError:
        print("error: token file missing; cannot authenticate the stop request", file=sys.stderr)
        return 1
    request = Request(f"{state['url']}/admin/shutdown", data=b"", method="POST",
                      headers={"Authorization": f"Bearer {token}", proto.A2A_VERSION_HEADER: proto.PROTOCOL_VERSION})
    try:
        with urlopen(request, timeout=10):
            pass
    except (HTTPError, URLError, OSError) as exc:
        print(f"error: shutdown request failed: {exc}", file=sys.stderr)
        return 1
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if proto.read_state(home) is None:
            print("stopped", file=out)
            return 0
        time.sleep(0.2)
    print("error: gateway did not stop within 10 s", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="a2a_gateway", description="Local A2A gateway (A2A 1.0.0).")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the gateway in the foreground")
    serve.add_argument("--root", default=".")
    serve.add_argument("--home", default=None)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--allow-remote", action="store_true", help="allow a non-loopback --host (token still required)")
    serve.add_argument("--port", type=int, default=0, help="0 picks a free port")
    serve.add_argument("--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT)
    serve.add_argument("--max-depth", type=int, default=DEFAULT_MAX_DEPTH)
    serve.add_argument("--task-timeout", type=float, default=DEFAULT_TASK_TIMEOUT)
    serve.add_argument("--recheck-interval", type=float, default=DEFAULT_RECHECK_INTERVAL,
                       help="seconds between registry re-checks of one platform (0 allows every request)")
    serve.add_argument("--permissions", choices=PERMISSION_MODES, default=DEFAULT_PERMISSION_MODE,
                       help="ACP permission gate for every task: read, edit (default) or full")
    serve.add_argument("--approval-timeout", type=float, default=DEFAULT_APPROVAL_TIMEOUT,
                       help="seconds a human has to answer an approval before it is denied; 0 turns approvals off")
    status = sub.add_parser("status", help="show whether a gateway is running and each agent's availability")
    status.add_argument("--home", default=None)
    status.add_argument("--root", default=None, help="project root for the agent list (default: the running gateway's root)")
    status.add_argument("--json", action="store_true")
    stop = sub.add_parser("stop", help="stop the running gateway via its authenticated shutdown endpoint")
    stop.add_argument("--home", default=None)
    token = sub.add_parser("token", help="print the token file path (never the token)")
    token.add_argument("--home", default=None)
    return parser


def main(argv=None, *, out=None) -> int:
    out = out if out is not None else sys.stdout
    args = build_parser().parse_args(argv)
    home = Path(args.home) if args.home else Path.home()
    if args.command == "serve":
        try:
            gateway = Gateway(Path(args.root), home, host=args.host, port=args.port,
                              allow_remote=args.allow_remote, max_concurrent=args.max_concurrent,
                              max_depth=args.max_depth, task_timeout=args.task_timeout,
                              recheck_interval=args.recheck_interval, permission_mode=args.permissions,
                              approval_timeout=args.approval_timeout)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return _serve(gateway, out)
    if args.command == "status":
        return _status(home, args.json, out, root=args.root)
    if args.command == "stop":
        return _stop(home, out)
    print(proto.token_path(home), file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
