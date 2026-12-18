#!/usr/bin/env python3
"""A2A (Agent2Agent) protocol constants, pure helpers, state-file helpers and a stdlib client.

Spec: A2A Protocol 1.0.0 (Linux Foundation, github.com/a2aproject/A2A). Verified sources:

* https://a2a-protocol.org/latest/specification/ : error codes (section 5.4, -32001..-32009),
  JSON-RPC method names (section 9.4: SendMessage, SendStreamingMessage, GetTask, ListTasks,
  CancelTask, SubscribeToTask, GetExtendedAgentCard, push-config methods), SSE framing
  (section 9.4.2: ``text/event-stream``, each ``data:`` line is a JSON-RPC response whose
  ``result`` is a StreamResponse), AgentCard required fields (section 4.4.1), A2A-Version header.
* https://github.com/a2aproject/A2A/blob/main/specification/a2a.proto : message shapes and enum
  values. JSON uses the protobuf camelCase field names (``messageId``, ``contextId``, ...), enum
  values are the proto names (``TASK_STATE_COMPLETED``, ``ROLE_USER``), SecurityScheme is a
  oneof keyed ``httpAuthSecurityScheme``, SendMessageResponse / StreamResponse are oneofs.
  Operation HTTP paths: ``/message:send``, ``/message:stream``, ``/tasks/{id}``, ``/tasks``,
  ``/tasks/{id}:cancel``, ``/tasks/{id}:subscribe``, ``/extendedAgentCard``.
* https://aaif.io/blog/a2a-v1-0-a-builder-s-guide-part-1-discovery-tasks-and-clients : card path
  ``/.well-known/agent-card.json``, ``A2A-Version: 1.0`` on every request, ``supportedInterfaces``
  with ``protocolBinding`` / ``url`` / ``protocolVersion``.

Not confirmed by any fetched source are marked ``# UNVERIFIED``. Gateway-defined (non-spec)
paths are documented as such in :func:`agent_card_path`.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import quote

if __package__ in (None, ""):  # run as a script: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import run_owner  # noqa: E402

SPEC_NAME = "A2A Protocol"
SPEC_VERSION = "1.0.0"
PROTOCOL_VERSION = "1.0"  # value of the A2A-Version header and AgentInterface.protocolVersion
A2A_VERSION_HEADER = "A2A-Version"
AGENT_CARD_PATH = "/.well-known/agent-card.json"
PROTOCOL_BINDING_JSONRPC = "JSONRPC"
JSONRPC_VERSION = "2.0"
MEDIA_JSON = "application/json"
MEDIA_SSE = "text/event-stream"

# JSON-RPC method names (spec section 9.4).
METHOD_SEND_MESSAGE = "SendMessage"
METHOD_SEND_STREAMING_MESSAGE = "SendStreamingMessage"
METHOD_GET_TASK = "GetTask"
METHOD_LIST_TASKS = "ListTasks"
METHOD_CANCEL_TASK = "CancelTask"
METHOD_SUBSCRIBE_TO_TASK = "SubscribeToTask"
METHOD_GET_EXTENDED_AGENT_CARD = "GetExtendedAgentCard"
PUSH_NOTIFICATION_METHODS = (
    "CreateTaskPushNotificationConfig",
    "GetTaskPushNotificationConfig",
    "ListTaskPushNotificationConfigs",
    "DeleteTaskPushNotificationConfig",
)

# TaskState enum (proto a2a.proto, JSON spelling is the proto name).
TASK_STATE_UNSPECIFIED = "TASK_STATE_UNSPECIFIED"
TASK_STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
TASK_STATE_WORKING = "TASK_STATE_WORKING"
TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
TASK_STATE_FAILED = "TASK_STATE_FAILED"
TASK_STATE_CANCELED = "TASK_STATE_CANCELED"
TASK_STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
TASK_STATE_REJECTED = "TASK_STATE_REJECTED"
TASK_STATE_AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"
TERMINAL_STATES = (TASK_STATE_COMPLETED, TASK_STATE_FAILED, TASK_STATE_CANCELED, TASK_STATE_REJECTED)

# Role enum (proto).
ROLE_USER = "ROLE_USER"
ROLE_AGENT = "ROLE_AGENT"

# A2A-specific errors (spec section 5.4; section 9.5 says -32001..-32099 are A2A errors).
ERR_TASK_NOT_FOUND = -32001
ERR_TASK_NOT_CANCELABLE = -32002
ERR_PUSH_NOT_SUPPORTED = -32003
ERR_UNSUPPORTED_OPERATION = -32004
ERR_CONTENT_TYPE_NOT_SUPPORTED = -32005
ERR_INVALID_AGENT_RESPONSE = -32006
ERR_EXTENDED_CARD_NOT_CONFIGURED = -32007
ERR_EXTENSION_SUPPORT_REQUIRED = -32008
ERR_VERSION_NOT_SUPPORTED = -32009
# Generic JSON-RPC codes. -32602 and -32603 are named in the fetched sources; the rest are
# from the JSON-RPC 2.0 specification and were not re-fetched here.
ERR_PARSE = -32700  # UNVERIFIED
ERR_INVALID_REQUEST = -32600  # UNVERIFIED
ERR_METHOD_NOT_FOUND = -32601  # UNVERIFIED
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

ERROR_NAMES = {
    ERR_TASK_NOT_FOUND: "TaskNotFoundError",
    ERR_TASK_NOT_CANCELABLE: "TaskNotCancelableError",
    ERR_PUSH_NOT_SUPPORTED: "PushNotificationNotSupportedError",
    ERR_UNSUPPORTED_OPERATION: "UnsupportedOperationError",
    ERR_CONTENT_TYPE_NOT_SUPPORTED: "ContentTypeNotSupportedError",
    ERR_INVALID_AGENT_RESPONSE: "InvalidAgentResponseError",
    ERR_EXTENDED_CARD_NOT_CONFIGURED: "ExtendedAgentCardNotConfiguredError",
    ERR_EXTENSION_SUPPORT_REQUIRED: "ExtensionSupportRequiredError",
    ERR_VERSION_NOT_SUPPORTED: "VersionNotSupportedError",
}

# Gateway-defined layout (not part of the spec).
STATE_DIR_NAME = ".auto-orchestrator"
A2A_DIR_NAME = "a2a"
STATE_FILE_NAME = "gateway.json"
TOKEN_FILE_NAME = "token"


class A2AError(Exception):
    """A JSON-RPC error. ``code`` is the JSON-RPC/A2A error code."""

    def __init__(self, code: int, message: str, data: Any = None, *, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.status = status


# ----- pure helpers -------------------------------------------------------------------------

def new_id() -> str:
    return str(uuid.uuid4())


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def is_terminal(state: str) -> bool:
    return state in TERMINAL_STATES


def make_message(text: str, *, role: str = ROLE_USER, message_id: str | None = None,
                 context_id: str | None = None, task_id: str | None = None) -> dict:
    message: dict[str, Any] = {
        "messageId": message_id or new_id(),
        "role": role,
        "parts": [{"text": text}],
    }
    if context_id:
        message["contextId"] = context_id
    if task_id:
        message["taskId"] = task_id
    return message


def text_from_message(message: Any) -> str:
    """Join the text parts of a Message. Raises ValueError when there is no text."""
    if not isinstance(message, dict):
        raise ValueError("message must be an object")
    parts = message.get("parts")
    if not isinstance(parts, list):
        raise ValueError("message.parts must be a list")
    texts = [p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
    text = "\n".join(texts)
    if not text.strip():
        raise ValueError("message has no non-empty text part")
    return text


def make_artifact(text: str, *, name: str = "result") -> dict:
    return {"artifactId": new_id(), "name": name, "parts": [{"text": text}]}


def make_status(state: str, *, timestamp: str | None = None, message: dict | None = None) -> dict:
    status: dict[str, Any] = {"state": state, "timestamp": timestamp or now_iso()}
    if message is not None:
        status["message"] = message
    return status


def jsonrpc_result(request_id: Any, result: Any) -> dict:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def jsonrpc_error(request_id: Any, code: int, message: str, data: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


def parse_sse(lines: Iterable[Any]) -> Iterator[str]:
    """Yield the joined ``data:`` payload of each SSE event (spec section 9.4.2 framing)."""
    data: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        line = line.rstrip("\r\n")
        if line == "":
            if data:
                yield "\n".join(data)
                data = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            data.append(value)
    if data:
        yield "\n".join(data)


def agent_endpoint_path(agent_id: str) -> str:
    """Gateway-defined JSON-RPC endpoint of one agent (the card's supportedInterfaces url)."""
    return f"/agents/{quote(agent_id, safe='')}/"


def agent_card_path(agent_id: str | None = None) -> str:
    """Root card is the spec path. Per-agent card is gateway-defined: ``/agents/<id>/.well-known/...``."""
    if agent_id is None:
        return AGENT_CARD_PATH
    return f"/agents/{quote(agent_id, safe='')}{AGENT_CARD_PATH}"


# ----- state, token and discovery files -----------------------------------------------------

def a2a_dir(home=None) -> Path:
    base = Path(home) if home is not None else Path.home()
    return base / STATE_DIR_NAME / A2A_DIR_NAME


def state_path(home=None) -> Path:
    return a2a_dir(home) / STATE_FILE_NAME


def token_path(home=None) -> Path:
    return a2a_dir(home) / TOKEN_FILE_NAME


def read_state(home=None) -> dict | None:
    try:
        state = json.loads(state_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def discover(home=None) -> dict | None:
    """Return ``{"url", "token"}`` of a live local gateway, or None (missing, stale or no token)."""
    state = read_state(home)
    if state is None or not isinstance(state.get("url"), str):
        return None
    if run_owner.read_process_identity(state.get("pid")) is None:
        return None
    try:
        token = token_path(home).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not token:
        return None
    return {"url": state["url"], "token": token}


# ----- HTTP client --------------------------------------------------------------------------

def _error_from_http(exc: urllib.error.HTTPError) -> A2AError:
    try:
        body = json.loads(exc.read().decode("utf-8"))
    except (OSError, ValueError, AttributeError):
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        return A2AError(err.get("code", ERR_INTERNAL), str(err.get("message", exc.reason)),
                        err.get("data"), status=exc.code)
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        return A2AError(ERR_INTERNAL, body["error"], status=exc.code)
    return A2AError(ERR_INTERNAL, f"HTTP {exc.code} {exc.reason}", status=exc.code)


class A2AClient:
    """Stdlib client for the gateway (JSON-RPC over HTTP, bearer token, SSE streaming)."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0):
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = float(timeout)

    def _headers(self, *, accept: str = MEDIA_JSON, json_body: bool = False) -> dict:
        headers = {
            "Authorization": f"Bearer {self.token}",
            A2A_VERSION_HEADER: PROTOCOL_VERSION,
            "Accept": accept,
        }
        if json_body:
            headers["Content-Type"] = MEDIA_JSON
        return headers

    def _open(self, request: urllib.request.Request):
        try:
            return urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            raise _error_from_http(exc) from None

    def _get_json(self, path: str) -> dict:
        request = urllib.request.Request(self.base_url + path, method="GET", headers=self._headers())
        with self._open(request) as response:
            return json.loads(response.read().decode("utf-8"))

    def _rpc(self, agent_id: str, method: str, params: dict) -> Any:
        body = json.dumps({"jsonrpc": JSONRPC_VERSION, "id": new_id(), "method": method,
                           "params": params}).encode("utf-8")
        request = urllib.request.Request(self.base_url + agent_endpoint_path(agent_id), data=body,
                                         method="POST", headers=self._headers(json_body=True))
        with self._open(request) as response:
            reply = json.loads(response.read().decode("utf-8"))
        if "error" in reply:
            err = reply["error"]
            raise A2AError(err.get("code", ERR_INTERNAL), str(err.get("message", "")), err.get("data"))
        return reply.get("result")

    def agent_card(self, agent_id: str | None = None) -> dict:
        return self._get_json(agent_card_path(agent_id))

    def list_agents(self) -> list[str]:
        """Agent ids published by the gateway (from the root card's skills)."""
        return [skill["id"] for skill in self.agent_card().get("skills", [])]

    def send(self, agent_id: str, text: str, *, metadata: dict | None = None,
             blocking: bool = False) -> dict:
        """SendMessage. Returns the Task (``returnImmediately`` is the inverse of ``blocking``)."""
        params: dict[str, Any] = {
            "message": make_message(text),
            "configuration": {"returnImmediately": not blocking},
        }
        if metadata:
            params["metadata"] = metadata
        result = self._rpc(agent_id, METHOD_SEND_MESSAGE, params)
        if isinstance(result, dict) and "task" in result:
            return result["task"]
        return result

    def get_task(self, agent_id: str, task_id: str) -> dict:
        return self._rpc(agent_id, METHOD_GET_TASK, {"id": task_id})

    def cancel(self, agent_id: str, task_id: str) -> dict:
        return self._rpc(agent_id, METHOD_CANCEL_TASK, {"id": task_id})

    def stream(self, agent_id: str, text: str, metadata: dict | None = None) -> Iterator[dict]:
        """SendStreamingMessage. Yields StreamResponse objects until the terminal status update."""
        params: dict[str, Any] = {"message": make_message(text)}
        if metadata:
            params["metadata"] = metadata
        body = json.dumps({"jsonrpc": JSONRPC_VERSION, "id": new_id(),
                           "method": METHOD_SEND_STREAMING_MESSAGE, "params": params}).encode("utf-8")
        request = urllib.request.Request(self.base_url + agent_endpoint_path(agent_id), data=body,
                                         method="POST",
                                         headers=self._headers(accept=MEDIA_SSE, json_body=True))
        with self._open(request) as response:
            for payload in parse_sse(response):
                frame = json.loads(payload)
                if "error" in frame:
                    err = frame["error"]
                    raise A2AError(err.get("code", ERR_INTERNAL), str(err.get("message", "")))
                yield frame.get("result")
