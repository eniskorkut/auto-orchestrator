#!/usr/bin/env python3
"""MCP stdio server "auto-orchestrator": lets IDE agents delegate work and read the vault.

Serves Model Context Protocol over stdio and forwards delegation to the local A2A gateway
(tools/a2a_gateway.py). Also registers itself with Codex, OpenCode, Antigravity (agy), Cursor
and Claude Code. Stdlib only.

Protocol facts, checked against the official specification (fetched 2026-12-18):
* Lifecycle, version negotiation, initialize / notifications/initialized:
  https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle
* stdio transport (newline-delimited UTF-8 JSON-RPC, no embedded newlines, stdout only for
  protocol messages, stderr for logs): https://modelcontextprotocol.io/specification/2025-11-25/basic/transports
* Tools (tools/list, tools/call, content / isError / _meta, unknown tool -> -32602,
  tool execution errors -> result with isError true):
  https://modelcontextprotocol.io/specification/2025-11-25/server/tools
  Results are plain text in content; machine data is under _meta (key auto-orchestrator/data).
  structuredContent is never sent (see _tool_result).
* Revisions: https://modelcontextprotocol.io/specification/2025-11-25/changelog lists 2025-06-18
  as the revision before 2025-11-25. No newer revision was found at fetch time.

UNVERIFIED (not on the fetched pages): the ping result shape ({}), the JSON-RPC codes -32700,
-32600 and -32601 (JSON-RPC 2.0 spec), and the 2025-06-18 tool shapes (assumed identical for
the subset used here).

Subcommands:
  serve       run the stdio server (default root: cwd)
  register    print (dry run) or run (--apply) the registration for IDE platforms
  unregister  same, removing the server entry
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):  # run as a script: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import a2a_protocol as proto  # noqa: E402
from tools import code_graph, model_registry, task_card, vault  # noqa: E402

SERVER_NAME = "auto-orchestrator"
SERVER_VERSION = "0.1.0"
SERVER_KEY = SERVER_NAME
PROTOCOL_LATEST = "2025-11-25"
PROTOCOL_SUPPORTED = (PROTOCOL_LATEST, "2025-06-18")
SCRIPT_PATH = Path(__file__).resolve()
PLATFORMS = ("codex", "opencode", "antigravity", "cursor", "claude")
TEXT_LIMIT = 4000
GOAL_LIMIT = 4000
E2E_LIMIT = 600
SUBAGENT_ROLE = "subagent"
SUBAGENT_SUFFIX = "." + SUBAGENT_ROLE  # delegate(to=...) ending: the worker needs an E2E scenario
E2E_REQUIRED_TEXT = ("e2e is required when delegating to a subagent: describe the end-to-end scenario the "
                     "worker runs as a user would, with the exact steps and the expected result, or pass e2e "
                     "as 'none: <reason>' if no E2E is needed")
DEFAULT_WAIT_SECONDS = 120
MAX_WAIT_SECONDS = 600
POLL_START = 0.5
POLL_CAP = 8.0
# Ends a delegate(wait) early. INPUT_REQUIRED is not here: a task waiting for a human approval is
# still active, so waits keep going until the task finishes or the wait deadline passes.
PAUSED_STATES = (proto.TASK_STATE_AUTH_REQUIRED,)
AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\.[a-z][a-z0-9_-]{0,31}$")
MODEL_CARD_RE = re.compile(r"Model (.+?) \(effort ([^)]*)\)")
SEARCH_KINDS = ("decision", "task")
INBOX_KINDS = ("note", "decision", "task")
GREP_DEFAULT_LIMIT = 30
GREP_MAX_LIMIT = 100
GRAPH_ROW_LIMIT = 30  # rows per graph answer (and per impact section)
GRAPH_DEPTH_MAX = 5
GRAPH_ACTIONS = ("find", "callers", "callees", "impact", "advise")
GRAPH_QUESTION = ("Build the code graph of this project so agents can find code faster?\n"
                  "1. Only this project (recommended)  2. Every project I open  3. No")

JSONRPC_PARSE_ERROR = -32700  # UNVERIFIED (JSON-RPC 2.0)
JSONRPC_INVALID_REQUEST = -32600  # UNVERIFIED (JSON-RPC 2.0)
JSONRPC_METHOD_NOT_FOUND = -32601  # UNVERIFIED (JSON-RPC 2.0)
JSONRPC_INVALID_PARAMS = -32602  # named in the MCP tools page example
JSONRPC_INTERNAL = -32603


class BridgeError(Exception):
    """A tool failure. Returned to the client as a tool result with isError true."""


# ----- JSON-RPC helpers ---------------------------------------------------------------------

def _rpc_result(req_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


META_DATA_KEY = "auto-orchestrator/data"


def _tool_result(text: str, *, error: bool = False, data: dict | None = None) -> dict:
    """The readable answer goes in content[0].text. Machine data goes in _meta, never structuredContent:
    Claude Code shows the model only structuredContent when it is present, which hid the text answer."""
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": bool(error)}
    if data is not None:
        result["_meta"] = {META_DATA_KEY: data}
    return result


def _log(message: str) -> None:
    sys.stderr.write(f"[mcp_bridge] {message}\n")
    sys.stderr.flush()


# ----- tool schemas -------------------------------------------------------------------------

_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}
_READ_ONLY = {"readOnlyHint": True}
_MUTATING = {"readOnlyHint": False, "destructiveHint": False}

TOOLS: list[dict] = [
    {
        "name": "list_agents",
        "description": "List verified A2A agents (id, model, effort) from the local gateway.",
        "inputSchema": _NO_ARGS,
        "annotations": _READ_ONLY,
    },
    {
        "name": "delegate",
        "description": ("Hand one task to a verified agent through the local A2A gateway. Pick the related "
                        "Markdown files (docs), the tests and the acceptance criteria. For .subagent, e2e is "
                        "required: the exact steps the worker runs as a user, and the expected result (or "
                        "e2e 'none: <reason>'). Keep goal short. wait=true polls until the task finishes; a "
                        "pending human approval does not end the wait."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "pattern": AGENT_ID_RE.pattern,
                       "description": "Agent id platform.role, e.g. codex.subagent"},
                "goal": {"type": "string", "minLength": 1, "maxLength": GOAL_LIMIT,
                         "description": "Short task goal."},
                "files": {"type": "array", "items": {"type": "string", "maxLength": 500},
                          "maxItems": 50, "description": "Project-relative file paths."},
                "docs": {"type": "array", "items": {"type": "string", "maxLength": 500},
                         "maxItems": 50,
                         "description": "Markdown the worker reads first: project-relative .md paths or "
                                        "vault ids (ADR-0001, T-0001). Decisions must be accepted; an "
                                        "open (proposed) decision is refused."},
                "acceptance": {"type": "array", "items": {"type": "string", "maxLength": 500},
                               "maxItems": 50, "description": "Acceptance criteria, one per item."},
                "tests": {"type": "array", "items": {"type": "string", "maxLength": 500},
                          "maxItems": 50, "description": "Tests the worker writes and runs, one per item."},
                "e2e": {"type": "string", "maxLength": E2E_LIMIT,
                        "description": "End-to-end scenario the worker runs as a user would: the exact steps "
                                       "AND the expected result. Required when to ends with .subagent; "
                                       "'none: <reason>' if no E2E is needed."},
                "wait": {"type": "boolean", "default": False},
                "wait_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_WAIT_SECONDS,
                                 "default": DEFAULT_WAIT_SECONDS},
                "model": {"type": "string", "maxLength": 100},
                "effort": {"type": "string", "maxLength": 40},
            },
            "required": ["to", "goal"],
            "additionalProperties": False,
        },
        "annotations": _MUTATING,
    },
    {
        "name": "task_status",
        "description": "State, last message and result text (truncated) of a delegated task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "pattern": AGENT_ID_RE.pattern},
                "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            "required": ["to", "task_id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "cancel_task",
        "description": "Cancel a queued or running delegated task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "pattern": AGENT_ID_RE.pattern},
                "task_id": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            "required": ["to", "task_id"],
            "additionalProperties": False,
        },
        "annotations": _MUTATING,
    },
    {
        "name": "vault_search",
        "description": "Search decisions and tasks in the project vault. Returns compact hits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 200},
                "kind": {"type": "string", "enum": list(SEARCH_KINDS)},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "vault_note",
        "description": "Body of one vault note by id (truncated to 4000 characters).",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "minLength": 1, "maxLength": 200}},
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "inbox_add",
        "description": "Add a note to the vault inbox for later review (agent taken from AO_AGENT).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "body": {"type": "string", "minLength": 1, "maxLength": 65536},
                "proposed_kind": {"type": "string", "enum": list(INBOX_KINDS), "default": "note"},
                "target": {"type": "string", "maxLength": 200},
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        "annotations": _MUTATING,
    },
    {
        "name": "models_status",
        "description": "Configured model per platform and role, with verification state.",
        "inputSchema": _NO_ARGS,
        "annotations": _READ_ONLY,
    },
    {
        "name": "code_grep",
        "description": ("Text search over project files (literal by default). Needs no graph and never "
                        "creates one. Each hit shows its file, line and enclosing symbol. Use for error "
                        "text, exact strings and config keys."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "minLength": 1, "maxLength": 500,
                            "description": "Text to find (literal), or a regex when regex is true."},
                "regex": {"type": "boolean", "default": False},
                "lang": {"type": "string", "enum": list(code_graph.LANG_CHOICES),
                         "description": "Only files of this language."},
                "limit": {"type": "integer", "minimum": 1, "maximum": GREP_MAX_LIMIT,
                          "default": GREP_DEFAULT_LIMIT},
                "include_tests": {"type": "boolean", "default": True},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "code_graph",
        "description": ("Code graph queries on the project (Python, TypeScript, JavaScript). find: where a "
                        "symbol is defined; callers / callees: who calls or is called by NAME; impact: "
                        "direct and indirect callers of a symbol or file; advise: grep or graph for a "
                        "question (no graph needed). Needs the human's consent (consent_status); when it is "
                        "unset the tool returns the open question and builds nothing."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(GRAPH_ACTIONS)},
                "name": {"type": "string", "minLength": 1, "maxLength": 200,
                         "description": "Symbol name (or file path for impact). Not for advise."},
                "question": {"type": "string", "minLength": 1, "maxLength": 500,
                             "description": "The question to classify (advise only)."},
                "depth": {"type": "integer", "minimum": 1, "maximum": GRAPH_DEPTH_MAX,
                          "description": "Levels of callers or callees (callers/callees default 1, impact 3)."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
]


# ----- argument validation ------------------------------------------------------------------

def _req_str(args: dict, key: str, *, max_len: int, pattern: re.Pattern | None = None) -> str:
    value = args.get(key)
    if value is None:
        raise BridgeError(f"{key} is required")
    if not isinstance(value, str):
        raise BridgeError(f"{key} must be a string")
    if not value.strip():
        raise BridgeError(f"{key} must not be empty")
    if len(value) > max_len:
        raise BridgeError(f"{key} is longer than {max_len} characters")
    if pattern is not None and not pattern.match(value):
        raise BridgeError(f"{key} has an invalid format (expected platform.role, e.g. codex.subagent)")
    return value


def _opt_str(args: dict, key: str, *, max_len: int) -> str | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise BridgeError(f"{key} must be a string")
    if len(value) > max_len:
        raise BridgeError(f"{key} is longer than {max_len} characters")
    return value


def _opt_int(args: dict, key: str, *, default: int, lo: int, hi: int) -> int:
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise BridgeError(f"{key} must be an integer")
    if not lo <= value <= hi:
        raise BridgeError(f"{key} must be between {lo} and {hi}")
    return value


def _opt_bool(args: dict, key: str, *, default: bool) -> bool:
    value = args.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise BridgeError(f"{key} must be a boolean")
    return value


def _opt_enum(args: dict, key: str, choices: tuple[str, ...], default: str | None) -> str | None:
    value = args.get(key)
    if value is None:
        return default
    if value not in choices:
        raise BridgeError(f"{key} must be one of {', '.join(choices)}")
    return value


def _opt_str_list(args: dict, key: str, *, max_items: int, max_len: int) -> list[str]:
    value = args.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise BridgeError(f"{key} must be a list of strings")
    if len(value) > max_items:
        raise BridgeError(f"{key} has more than {max_items} items")
    if any(len(item) > max_len for item in value):
        raise BridgeError(f"each {key} entry is longer than {max_len} characters")
    return list(value)


# ----- task text helpers --------------------------------------------------------------------

def _state(task: dict) -> str:
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    return str(status.get("state") or proto.TASK_STATE_UNSPECIFIED)


def _message_text(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    try:
        return proto.text_from_message(message)
    except ValueError:
        return ""


def _artifact_text(task: dict) -> str:
    texts: list[str] = []
    for artifact in task.get("artifacts") or []:
        for part in (artifact.get("parts") or []) if isinstance(artifact, dict) else []:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "\n".join(texts)


def _status_text(task: dict) -> str:
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    text = _message_text(status.get("message"))
    if text:
        return text
    for message in reversed(task.get("history") or []):
        if isinstance(message, dict) and message.get("role") == proto.ROLE_AGENT:
            text = _message_text(message)
            if text:
                return text
    return ""


def _truncate(text: str) -> tuple[str, bool]:
    if len(text) <= TEXT_LIMIT:
        return text, False
    return text[:TEXT_LIMIT], True


def _approval_note(task: dict) -> str:
    waiting = _status_text(task) or "waiting for approval"
    return (f"{waiting}. A human must approve or deny this in the dashboard (Approvals); "
            "an agent cannot approve its own request.")


def _is_subagent(task: dict) -> bool:
    meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
    return meta.get("role") == SUBAGENT_ROLE


def _e2e_of(task: dict) -> dict | None:
    """E2E status of a subagent task: the gateway's ``metadata.e2e`` once the run has reported it.

    A subagent task that ended without a verdict (a failed or cancelled run) is ``not_run``.
    None for other roles and while the task is still running.
    """
    if not _is_subagent(task):
        return None
    verdict = task["metadata"].get("e2e")
    if isinstance(verdict, dict) and verdict.get("status"):
        return {"status": str(verdict["status"]), "detail": str(verdict.get("detail") or "")}
    if proto.is_terminal(_state(task)):
        return {"status": "not_run", "detail": "the task ended before the E2E check"}
    return None


def _e2e_line(task: dict, e2e: dict | None) -> str | None:
    if e2e is not None:
        detail = f" - {e2e['detail']}" if e2e["detail"] else ""
        return f"E2E: {e2e['status']}{detail}"
    if _is_subagent(task):
        return "E2E: pending (the worker reports it when the task finishes)"
    return None


def _task_summary(task: dict) -> tuple[str, bool]:
    if _state(task) == proto.TASK_STATE_INPUT_REQUIRED:
        body, truncated = _truncate(_approval_note(task))
    else:
        body, truncated = _truncate(_artifact_text(task) or _status_text(task))
    head = f"task {task.get('id')} {_state(task)}"
    e2e_line = _e2e_line(task, _e2e_of(task))
    if e2e_line:
        head += f"\n{e2e_line}"
    if truncated:
        head += "\ntruncated: true"
    return (f"{head}\n{body}" if body else head), truncated


def _e2e_arg(args: dict, to: str) -> str | None:
    """The ``e2e`` input: required for subagents; a bare ``none`` (no reason) is refused."""
    e2e = (_opt_str(args, "e2e", max_len=E2E_LIMIT) or "").strip() or None
    if e2e is None:
        if to.endswith(SUBAGENT_SUFFIX):
            raise BridgeError(E2E_REQUIRED_TEXT)
        return None
    try:
        task_card.e2e_reason(e2e)
    except task_card.TaskCardError as exc:
        raise BridgeError(str(exc)) from None
    return e2e


def _symbol_label(symbol: Any) -> str:
    return str(symbol) if symbol else "(module level)"


def _tag(row: dict) -> str:
    return "test" if row.get("is_test") else "prod"


def _callee_line(row: dict) -> str:
    target = row["target"] or f"unresolved, {row['candidates']} candidates"
    return (f"L{row['level']}  line {row['line']}  {_symbol_label(row['symbol'])} -> {row['callee']}  "
            f"({target})  [{_tag(row)}]")


def _unavailable_note(stats: dict) -> str:
    """One line when code_graph.update could not refresh some JS/TS files (no tree-sitter in that Python)."""
    count = stats.get("unavailable_files", 0)
    if not isinstance(count, int) or count <= 0:
        return ""
    reasons = stats.get("unavailable") or {}
    values = reasons.values() if isinstance(reasons, dict) else reasons
    reason = "; ".join(str(value) for value in values) or "unknown reason"
    return f"note: {count} file(s) were not refreshed: {reason}"


def _graph_text(rows: list, render: Callable[[dict], str], action: str, consent: str) -> tuple[str, dict]:
    """Render graph rows capped at GRAPH_ROW_LIMIT, with the total and a truncation note."""
    if not rows:
        return "no results", {"action": action, "total": 0, "truncated": False, "consent": consent}
    lines = [render(row) for row in rows[:GRAPH_ROW_LIMIT]]
    truncated = len(rows) > GRAPH_ROW_LIMIT
    if truncated:
        lines.append(f"showing {GRAPH_ROW_LIMIT} of {len(rows)} rows; use a smaller depth or a more specific name")
    body, cut = _truncate("\n".join(lines))
    if cut:
        body += "\n[truncated]"
    return body, {"action": action, "total": len(rows), "truncated": truncated or cut, "consent": consent}


def _tail(text: str, limit: int = 300) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else "..." + flat[-limit:]


# ----- the bridge ---------------------------------------------------------------------------

class Bridge:
    """Stateless MCP request handler. Gateway, vault and registry are reached per call."""

    def __init__(self, root, home=None, *, env: dict | None = None,
                 now: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None):
        self.root = Path(root).resolve()
        self.home = Path(home) if home is not None else Path.home()
        self.env = dict(os.environ) if env is None else dict(env)
        self._now = now or time.monotonic
        self._sleep = sleep or time.sleep
        self._tools: dict[str, Callable[[dict], tuple[str, dict | None]]] = {
            "list_agents": self._list_agents,
            "delegate": self._delegate,
            "task_status": self._task_status,
            "cancel_task": self._cancel_task,
            "vault_search": self._vault_search,
            "vault_note": self._vault_note,
            "inbox_add": self._inbox_add,
            "models_status": self._models_status,
            "code_grep": self._code_grep,
            "code_graph": self._code_graph,
        }

    # ----- JSON-RPC dispatch --------------------------------------------------------------

    def handle_line(self, line: str) -> dict | None:
        try:
            msg = json.loads(line)
        except ValueError:
            return _rpc_error(None, JSONRPC_PARSE_ERROR, "Parse error")
        return self.handle(msg)

    def handle(self, msg: Any) -> dict | None:
        if not isinstance(msg, dict):
            return _rpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid Request: expected an object")
        if "method" not in msg:
            if "result" in msg or "error" in msg:
                return None  # a reply to a request this server never sent
            return _rpc_error(msg.get("id"), JSONRPC_INVALID_REQUEST, "Invalid Request: missing method")
        if "id" not in msg:
            return None  # notification (e.g. notifications/initialized): never answered
        req_id = msg["id"]
        method = msg["method"]
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(method, str):
            return _rpc_error(req_id, JSONRPC_INVALID_REQUEST, "Invalid Request: method must be a string")
        if not isinstance(params, dict):
            return _rpc_error(req_id, JSONRPC_INVALID_PARAMS, "params must be an object")
        if method == "initialize":
            return _rpc_result(req_id, self._initialize(params))
        if method == "ping":
            return _rpc_result(req_id, {})
        if method == "tools/list":
            return _rpc_result(req_id, {"tools": TOOLS})
        if method == "tools/call":
            return self._tools_call(req_id, params)
        return _rpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")

    def _initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_SUPPORTED else PROTOCOL_LATEST
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": ("Before delegating, plan the job and ask the user about every open point, one "
                             "question at a time; do not delegate while an important question is open. "
                             "Delegate coding work with delegate(); check it with task_status(). "
                             "Start the gateway first: python tools/a2a_gateway.py serve --root <root>."),
        }

    def _tools_call(self, req_id: Any, params: dict) -> dict:
        name = params.get("name")
        if not isinstance(name, str):
            return _rpc_error(req_id, JSONRPC_INVALID_PARAMS, "tools/call requires a tool name")
        if name not in self._tools:
            return _rpc_error(req_id, JSONRPC_INVALID_PARAMS, f"Unknown tool: {name}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _rpc_error(req_id, JSONRPC_INVALID_PARAMS, "arguments must be an object")
        return _rpc_result(req_id, self.call_tool(name, arguments))

    def call_tool(self, name: str, arguments: dict) -> dict:
        try:
            text, data = self._tools[name](arguments)
        except BridgeError as exc:
            return _tool_result(str(exc), error=True)
        except Exception as exc:  # defensive: never let a tool kill the server
            _log(f"tool {name} failed: {traceback.format_exc()}")
            return _tool_result(f"internal error in {name}: {type(exc).__name__}", error=True)
        return _tool_result(text, data=data)

    # ----- helpers that reach other components --------------------------------------------

    def _gateway_hint(self) -> str:
        return ("A2A gateway not running (no live gateway state under "
                f"{proto.a2a_dir(self.home)}). start: python tools/a2a_gateway.py serve --root {self.root}")

    def _client(self) -> proto.A2AClient:
        found = proto.discover(self.home)
        if found is None:
            raise BridgeError(self._gateway_hint())
        return proto.A2AClient(found["url"], found["token"], timeout=20.0)

    def _gw(self, fn: Callable[[], Any]) -> Any:
        """Run a gateway call and turn transport and protocol failures into tool errors."""
        try:
            return fn()
        except proto.A2AError as exc:
            raise BridgeError(f"A2A error {exc.code}: {exc.message}") from None
        except OSError as exc:  # includes URLError: connection refused, stale gateway
            raise BridgeError(f"{self._gateway_hint()} ({exc})") from None
        except ValueError as exc:
            raise BridgeError(f"gateway response invalid: {exc}") from None

    @staticmethod
    def _local(fn: Callable[[], Any]) -> Any:
        """Run a vault or registry call; their ValueError/OSError are user-facing messages."""
        try:
            return fn()
        except (ValueError, OSError) as exc:
            raise BridgeError(str(exc)) from None

    def _depth(self) -> int:
        raw = (self.env.get("AO_A2A_DEPTH") or "0").strip()
        try:
            depth = int(raw)
        except ValueError:
            raise BridgeError("AO_A2A_DEPTH must be an integer >= 0") from None
        if depth < 0:
            raise BridgeError("AO_A2A_DEPTH must be an integer >= 0")
        return depth

    def _caller(self) -> str:
        return (self.env.get("AO_PLATFORM") or "").strip()[:40] or "unknown"

    # ----- tools --------------------------------------------------------------------------

    def _list_agents(self, args: dict) -> tuple[str, None]:
        client = self._client()
        card = self._gw(lambda: client.agent_card())
        lines = []
        for skill in card.get("skills") or []:
            if not isinstance(skill, dict) or not isinstance(skill.get("id"), str):
                continue
            match = MODEL_CARD_RE.search(str(skill.get("description") or ""))
            model, effort = (match.group(1), match.group(2)) if match else ("?", "?")
            lines.append(f"{skill['id']} model={model} effort={effort}")
        if not lines:
            return "no verified agents; run model_setup, then restart the gateway", None
        return "\n".join(lines), None

    def _delegate(self, args: dict) -> tuple[str, dict]:
        to = _req_str(args, "to", max_len=65, pattern=AGENT_ID_RE)
        goal = _req_str(args, "goal", max_len=GOAL_LIMIT)
        files = _opt_str_list(args, "files", max_items=50, max_len=500)
        docs = _opt_str_list(args, "docs", max_items=50, max_len=500)
        acceptance = _opt_str_list(args, "acceptance", max_items=50, max_len=500)
        tests = _opt_str_list(args, "tests", max_items=50, max_len=500)
        e2e = _e2e_arg(args, to)
        wait = _opt_bool(args, "wait", default=False)
        wait_seconds = _opt_int(args, "wait_seconds", default=DEFAULT_WAIT_SECONDS, lo=1, hi=MAX_WAIT_SECONDS)
        model = _opt_str(args, "model", max_len=100)
        effort = _opt_str(args, "effort", max_len=40)
        metadata: dict[str, Any] = {"files": files, "docs": docs, "acceptance": acceptance, "tests": tests,
                                    "ao_depth": self._depth(), "from": self._caller()}
        if e2e is not None:
            metadata["e2e"] = e2e
        if model:
            metadata["model"] = model
        if effort:
            metadata["effort"] = effort
        client = self._client()
        task = self._gw(lambda: client.send(to, goal, metadata=metadata, blocking=False))
        if not isinstance(task, dict) or not task.get("id"):
            raise BridgeError("gateway returned no task")
        elapsed = 0.0
        if wait:
            task, elapsed = self._wait_for(client, to, str(task["id"]), wait_seconds)
        text, truncated = _task_summary(task)
        state = _state(task)
        finished = proto.is_terminal(state) or state in PAUSED_STATES
        if wait and not finished:
            text += f"\nnot finished after {int(round(elapsed))}s; poll with task_status"
        return text, {"taskId": task.get("id"), "state": state, "truncated": truncated,
                      "finished": finished, "e2e": _e2e_of(task)}

    def _wait_for(self, client: proto.A2AClient, to: str, task_id: str,
                  wait_seconds: int) -> tuple[dict, float]:
        start = self._now()
        deadline = start + wait_seconds
        delay = POLL_START
        while True:
            task = self._gw(lambda: client.get_task(to, task_id))
            state = _state(task)
            if proto.is_terminal(state) or state in PAUSED_STATES:
                return task, self._now() - start
            remaining = deadline - self._now()
            if remaining <= 0:
                return task, self._now() - start
            self._sleep(min(delay, remaining))
            delay = min(delay * 2, POLL_CAP)

    def _task_status(self, args: dict) -> tuple[str, dict]:
        to = _req_str(args, "to", max_len=65, pattern=AGENT_ID_RE)
        task_id = _req_str(args, "task_id", max_len=200)
        client = self._client()
        task = self._gw(lambda: client.get_task(to, task_id))
        text, truncated = _task_summary(task)
        return text, {"taskId": task.get("id"), "state": _state(task), "truncated": truncated,
                      "e2e": _e2e_of(task)}

    def _cancel_task(self, args: dict) -> tuple[str, dict]:
        to = _req_str(args, "to", max_len=65, pattern=AGENT_ID_RE)
        task_id = _req_str(args, "task_id", max_len=200)
        client = self._client()
        task = self._gw(lambda: client.cancel(to, task_id))
        return f"task {task.get('id', task_id)} {_state(task)}", {"taskId": task.get("id", task_id),
                                                               "state": _state(task)}

    def _vault_search(self, args: dict) -> tuple[str, None]:
        query = _req_str(args, "query", max_len=200)
        kind = _opt_enum(args, "kind", SEARCH_KINDS, None)
        limit = _opt_int(args, "limit", default=5, lo=1, hi=10)
        hits = self._local(lambda: vault.search(self.root, query, kind=kind, limit=limit))
        if not hits:
            return "no matches", None
        lines = [f"{hit.get('id')} [{hit.get('kind')}/{hit.get('status')}] {hit.get('title')} "
                 f":: {hit.get('snippet', '')}" for hit in hits]
        return "\n".join(lines), None

    def _vault_note(self, args: dict) -> tuple[str, dict]:
        note_id = _req_str(args, "id", max_len=200)
        note = self._local(lambda: vault.get_note(self.root, note_id))
        meta = note.get("meta") if isinstance(note.get("meta"), dict) else {}
        body, truncated = _truncate(str(note.get("body") or ""))
        head = f"{note.get('id')} {meta.get('title') or ''}".rstrip()
        text = f"{head}\n{body}" + ("\n[truncated]" if truncated else "")
        return text, {"truncated": truncated}

    def _inbox_add(self, args: dict) -> tuple[str, dict]:
        title = _req_str(args, "title", max_len=200)
        body = _req_str(args, "body", max_len=65536)
        proposed_kind = _opt_enum(args, "proposed_kind", INBOX_KINDS, "note")
        target = _opt_str(args, "target", max_len=200)
        agent = (self.env.get("AO_AGENT") or "").strip() or "mcp-client"
        platform = (self.env.get("AO_PLATFORM") or "").strip() or None
        path = self._local(lambda: vault.inbox_add(self.root, body, proposed_kind=proposed_kind,
                                                   agent=agent, platform=platform, target=target,
                                                   title=title))
        return f"inbox: {path.name}", {"file": path.name}

    def _models_status(self, args: dict) -> tuple[str, None]:
        rows = self._local(lambda: model_registry.status_rows(root=self.root, home=self.home))
        return self._local(lambda: model_registry.render_status(rows)), None

    def _code_grep(self, args: dict) -> tuple[str, dict]:
        pattern = _req_str(args, "pattern", max_len=500)
        regex = _opt_bool(args, "regex", default=False)
        lang = _opt_enum(args, "lang", code_graph.LANG_CHOICES, None)
        limit = _opt_int(args, "limit", default=GREP_DEFAULT_LIMIT, lo=1, hi=GREP_MAX_LIMIT)
        include_tests = _opt_bool(args, "include_tests", default=True)
        result = self._local(lambda: code_graph.search_text(
            self.root, pattern, regex=regex, lang=lang, limit=limit, include_tests=include_tests))
        matches = result["matches"]
        total = result["total"]
        if not matches:
            return "no matches", {"total": 0, "shown": 0, "truncated": False}
        lines = []
        for m in matches:
            tag = " [test]" if m["is_test"] else ""
            lines.append(f"{m['file']}:{m['line']}  {_symbol_label(m['symbol'])}{tag}: {m['text']}")
        if result["truncated"]:
            lines.append(f"showing {len(matches)} of {total} matches; raise limit (max {GREP_MAX_LIMIT}) "
                         "or narrow the pattern")
        body, truncated = _truncate("\n".join(lines))
        if truncated:
            body += "\n[truncated]"
        return body, {"total": total, "shown": len(matches), "truncated": result["truncated"] or truncated}

    def _code_graph(self, args: dict) -> tuple[str, dict]:
        action = _opt_enum(args, "action", GRAPH_ACTIONS, None)
        if action is None:
            raise BridgeError(f"action is required; one of {', '.join(GRAPH_ACTIONS)}")
        if action == "advise":
            question = _req_str(args, "question", max_len=500)
            advice = code_graph.advise(question)
            return f"tool: {advice['tool']}\nreason: {advice['reason']}", {"action": action, **advice}
        name = _req_str(args, "name", max_len=200)
        depth = _opt_int(args, "depth", default=3 if action == "impact" else 1, lo=1, hi=GRAPH_DEPTH_MAX)
        consent = code_graph.consent_status(self.root)
        if consent == "unset":
            return (f"Graph consent is unset for {self.root}: nothing was built or queried. Ask the human "
                    f"once, in their language:\n\"{GRAPH_QUESTION}\"\n"
                    "In a non-interactive run, stop here and return this question. After the answer, store it "
                    f"with: python tools/code_graph.py --root {self.root} consent --set project|all|never\n"
                    "Until then, use code_grep for text search."), {"action": action, "consent": consent}
        if consent == "never":
            return ("Graph is off for this project (consent never). Use code_grep for text search and read "
                    "the code to confirm definitions and callers."), {"action": action, "consent": consent}
        # project or all: the server may refresh the graph (incremental) before it queries.
        stats = self._local(lambda: code_graph.update(self.root))
        if stats["error"]:
            raise BridgeError(stats["error"])
        try:
            text, data = self._graph_query(action, name, depth, consent)
        except (code_graph.GraphMissing, code_graph.GraphStale) as exc:
            raise BridgeError(str(exc)) from None
        note = _unavailable_note(stats)
        return (f"{text}\n{note}" if note else text), data

    def _graph_query(self, action: str, name: str, depth: int, consent: str) -> tuple[str, dict]:
        root = self.root
        if action == "find":
            rows = self._local(lambda: code_graph.find(root, name))
            return _graph_text(rows, lambda r: f"{r['path']}:{r['line']}  {r['kind']}  {r['symbol']}"
                               + (" [test]" if r.get("is_test") else ""), action, consent)
        if action == "callers":
            rows = self._local(lambda: code_graph.callers(root, name, depth))
            return _graph_text(rows, lambda r: f"L{r['level']}  {r['path']}:{r['line']}  "
                               f"{_symbol_label(r['symbol'])}  [{_tag(r)}]", action, consent)
        if action == "callees":
            rows = self._local(lambda: code_graph.callees(root, name, depth))
            return _graph_text(rows, _callee_line, action, consent)
        kind, data = self._local(lambda: code_graph.impact_target(root, name, depth))
        if kind == "path":
            return _graph_text(data, lambda r: f"depth {r.get('depth')}  {r.get('path')}  via {r.get('via')}",
                               action, consent)
        if not data["definitions"] and not data["direct"] and not data["indirect"]:
            return f"no file or symbol named {name!r} in the graph", {"action": action, "total": 0,
                                                                     "truncated": False, "consent": consent}
        parts, truncated = [], False
        for label, rows in (("direct", data["direct"]), ("indirect", data["indirect"])):
            shown = rows[:GRAPH_ROW_LIMIT]
            truncated = truncated or len(rows) > GRAPH_ROW_LIMIT
            parts.append(f"{label} ({len(rows)}):")
            parts += [f"  L{r['level']}  {r['path']}:{r['line']}  {_symbol_label(r['symbol'])}  [{_tag(r)}]"
                      for r in shown]
        parts.append(f"production files: {', '.join(data['production_files']) or '-'}")
        parts.append(f"test files: {', '.join(data['test_files']) or '-'}")
        if truncated:
            parts.append(f"showing up to {GRAPH_ROW_LIMIT} rows per section; use a smaller depth")
        body, cut = _truncate("\n".join(parts))
        if cut:
            body += "\n[truncated]"
        return body, {"action": action, "total": len(data["direct"]) + len(data["indirect"]),
                      "truncated": truncated or cut, "consent": consent}


# ----- stdio loop ---------------------------------------------------------------------------

def _configure_stdio() -> None:
    """UTF-8 on every platform; LF newlines so Windows does not add CR to protocol lines."""
    for stream, kwargs in ((sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
                           (sys.stdout, {"encoding": "utf-8", "newline": "\n"})):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(**kwargs)


def serve(root, home=None, *, env: dict | None = None, stdin=None, stdout=None) -> int:
    real_stdio = stdin is None and stdout is None
    if real_stdio:
        _configure_stdio()
    bridge = Bridge(root, home, env=env)
    fin = sys.stdin if stdin is None else stdin
    fout = sys.stdout if stdout is None else stdout
    for raw in fin:
        line = raw.strip()
        if not line:
            continue
        try:
            reply = bridge.handle_line(line)
        except Exception:  # defensive: the loop must survive any single bad message
            _log(f"unhandled error: {traceback.format_exc()}")
            reply = _rpc_error(None, JSONRPC_INTERNAL, "Internal error")
        if reply is not None:
            fout.write(json.dumps(reply, ensure_ascii=False, separators=(",", ":")) + "\n")
            fout.flush()
    return 0


# ----- registration -------------------------------------------------------------------------

@dataclass(frozen=True)
class Step:
    platform: str
    via: str  # "cli", "json" or "manual"
    argv: tuple[str, ...] | None = None
    cwd: str | None = None
    json_path: str | None = None
    entry: dict | None = None  # None means: remove the server key
    note: str = ""


def server_command(python_exe: str, root: Path) -> list[str]:
    return [str(python_exe), str(SCRIPT_PATH), "serve", "--root", str(root)]


def build_steps(platforms: list[str], *, action: str, root, python_exe: str,
                which: Callable[[str], str | None] = shutil.which) -> list[Step]:
    root = Path(root).resolve()
    cmd = server_command(python_exe, root)
    steps: list[Step] = []
    for plat in platforms:
        env_arg = f"AO_PLATFORM={plat}"
        register = action == "register"
        if plat in ("codex", "opencode", "antigravity"):
            binary = {"codex": "codex", "opencode": "opencode", "antigravity": "agy"}[plat]
            if register:
                steps.append(Step(plat, "cli", argv=(binary, "mcp", "add", "--env", env_arg,
                                                     SERVER_KEY, "--", *cmd),
                                  cwd=str(root) if plat == "opencode" else None))
            elif plat == "opencode":
                steps.append(Step(plat, "manual", note=(
                    "this opencode has no 'mcp remove' subcommand (list, add, auth, logout); "
                    f"delete the '{SERVER_KEY}' entry from its MCP config by hand")))
            else:
                steps.append(Step(plat, "cli", argv=(binary, "mcp", "remove", SERVER_KEY)))
        elif plat == "cursor":
            steps.append(_json_step(plat, root / ".cursor" / "mcp.json", cmd, register))
        elif plat == "claude":
            if which("claude"):
                if register:
                    argv = ("claude", "mcp", "add", "--transport", "stdio", "--scope", "project",
                            SERVER_KEY, "--env", env_arg, "--", *cmd)
                else:
                    argv = ("claude", "mcp", "remove", SERVER_KEY, "--scope", "project")
                steps.append(Step(plat, "cli", argv=argv, cwd=str(root)))
            else:
                steps.append(_json_step(plat, root / ".mcp.json", cmd, register,
                                        note="claude CLI not on PATH"))
        else:
            raise ValueError(f"unknown platform: {plat}")
    return steps


def _json_step(plat: str, path: Path, cmd: list[str], register: bool, note: str = "") -> Step:
    entry = None
    if register:
        entry = {"command": cmd[0],
                 "args": [SCRIPT_PATH.as_posix(), "serve", "--root", Path(cmd[-1]).as_posix()],
                 "env": {"AO_PLATFORM": plat}}
    return Step(plat, "json", json_path=str(path), entry=entry, note=note)


def _show(argv) -> str:
    return " ".join(shlex.quote(str(part)) for part in argv)


def _load_json_object(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object; left unchanged")
    return data


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _apply_json(step: Step) -> None:
    path = Path(step.json_path)
    data = _load_json_object(path)
    if step.entry is None and "mcpServers" not in data:
        return  # nothing to remove; do not touch the file
    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path}: mcpServers is not an object; left unchanged")
    if step.entry is None:
        servers.pop(SERVER_KEY, None)
    else:
        servers[SERVER_KEY] = step.entry
    data["mcpServers"] = servers
    _atomic_write_json(path, data)


def _default_runner(argv: list[str], cwd: str | None) -> tuple[int, str]:
    exe = shutil.which(argv[0])
    if exe is None:
        return 127, f"command not found: {argv[0]}"
    try:
        proc = subprocess.run([exe, *argv[1:]], cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120, check=False)
    except subprocess.TimeoutExpired:
        return 124, "timed out after 120s"
    except OSError as exc:
        return 126, str(exc)
    return proc.returncode, (proc.stderr or proc.stdout or "")


def run_registration(action: str, platforms: list[str], root, python_exe: str, apply: bool, *,
                     out, runner: Callable[[list[str], str | None], tuple[int, str]] | None = None,
                     which: Callable[[str], str | None] = shutil.which) -> int:
    root = Path(root).resolve()
    steps = build_steps(platforms, action=action, root=root, python_exe=python_exe, which=which)
    if not apply:
        print(f"auto-orchestrator MCP {action} (dry run; nothing written or executed)", file=out)
        print(f"server command: {_show(server_command(python_exe, root))}", file=out)
        for step in steps:
            print(_describe(step, action), file=out)
        print("re-run with --apply to execute", file=out)
        return 0
    runner = runner or _default_runner
    failed = False
    for step in steps:
        if step.via == "manual":
            print(f"[{step.platform}] manual: {step.note}", file=out)
            continue
        if step.via == "cli":
            rc, output = runner(list(step.argv), step.cwd)
            if rc == 0:
                print(f"[{step.platform}] ok", file=out)
            else:
                failed = True
                print(f"[{step.platform}] failed (exit {rc}): {_tail(output)}", file=out)
            continue
        try:
            _apply_json(step)
            print(f"[{step.platform}] ok ({step.json_path})", file=out)
        except (OSError, ValueError) as exc:
            failed = True
            print(f"[{step.platform}] failed: {exc}", file=out)
    return 1 if failed else 0


def _describe(step: Step, action: str) -> str:
    if step.via == "manual":
        return f"[{step.platform}] manual: {step.note}"
    if step.via == "cli":
        where = f" (cwd {step.cwd})" if step.cwd else ""
        return f"[{step.platform}] would run: {_show(step.argv)}{where}"
    suffix = f" ({step.note})" if step.note else ""
    if step.entry is None:
        return f"[{step.platform}] would remove mcpServers.{SERVER_KEY} from {step.json_path}{suffix}"
    return (f"[{step.platform}] would write {step.json_path}: mcpServers.{SERVER_KEY} = "
            f"{json.dumps(step.entry, sort_keys=True)}{suffix}")


# ----- CLI ----------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp_bridge.py",
                                     description="MCP stdio bridge to the auto-orchestrator A2A gateway.")
    sub = parser.add_subparsers(dest="command", required=True)
    serve_p = sub.add_parser("serve", help="run the stdio MCP server")
    serve_p.add_argument("--root", default=None, help="project root (default: cwd)")
    serve_p.add_argument("--home", default=None, help="home directory holding gateway state")
    for name in ("register", "unregister"):
        reg = sub.add_parser(name, help=f"{name} the server with IDE platforms (dry run by default)")
        reg.add_argument("--platform", required=True, choices=(*PLATFORMS, "all"))
        reg.add_argument("--root", default=None, help="project root (default: cwd)")
        reg.add_argument("--apply", action="store_true", help="execute instead of printing")
        if name == "register":
            reg.add_argument("--python", default=None, help="python executable (default: this one)")
    return parser


def main(argv=None, *, out=None, runner=None, which=None, env: dict | None = None) -> int:
    out = out if out is not None else sys.stdout
    args = build_parser().parse_args(argv)
    root = Path(args.root).resolve() if args.root else Path.cwd()
    if args.command == "serve":
        if not root.is_dir():
            print(f"error: root does not exist: {root}", file=sys.stderr)
            return 2
        home = Path(args.home) if args.home else None
        return serve(root, home, env=env)
    if not root.is_dir():
        print(f"error: root does not exist: {root}", file=sys.stderr)
        return 2
    platforms = list(PLATFORMS) if args.platform == "all" else [args.platform]
    python_exe = getattr(args, "python", None) or sys.executable
    return run_registration(args.command, platforms, root, python_exe, args.apply, out=out,
                            runner=runner, which=which or shutil.which)


if __name__ == "__main__":
    raise SystemExit(main())
