"""Offline tests for the A2A gateway and protocol client (temp root/home, fake registry, fake executor).

No real CLI or model runs here: every Gateway gets an injected registry and executor.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import a2a_gateway as gw_mod
from tools import a2a_protocol as proto
from tools import acp_client
from tools import model_registry as registry
from tools import vault
from tools.a2a_gateway import Gateway
from tools.a2a_protocol import A2AClient, A2AError

ROOT = Path(__file__).resolve().parents[1]

ROWS = [
    {"platform": "codex", "role": "subagent", "model": "codex-m1", "effort": "low", "status": "verified"},
    {"platform": "claude", "role": "subagent", "model": None, "effort": None, "status": "not set"},
    {"platform": "opencode", "role": "subagent", "model": "oc-m", "effort": None,
     "status": "stale (auto-recheck on next dispatch)"},
]


class FakeRegistry:
    """Stands in for tools.model_registry: status rows, resolve, resolve_override."""

    def __init__(self):
        self.rows = [dict(r) for r in ROWS]
        self.resolve_calls: list[tuple] = []

    def status_rows(self):
        return [dict(r) for r in self.rows]

    def resolve(self, platform, role, root=None):
        self.resolve_calls.append((platform, role))
        for row in self.rows:
            if row["platform"] == platform and row["role"] == role and row["status"] == "verified":
                return {"model": row["model"], "effort": row["effort"], "status": "verified"}
        raise ValueError(f"platform not verified; run model_setup ({platform}.{role})")

    def resolve_override(self, platform, model, effort=None):
        return {"model": model, "effort": effort, "status": "verified"}


STALE = "stale (auto-recheck on next dispatch)"


class RecheckRegistry(FakeRegistry):
    """FakeRegistry whose ``recheck(platform)`` sets each row of that platform to ``next_status``.

    ``gate`` (an Event) holds a check until it is set; ``fail`` makes the check raise;
    ``finished`` counts completed checks (started and finished are both recorded)."""

    def __init__(self):
        super().__init__()
        self.next_status: dict[str, str] = {}
        self.recheck_calls: list[str] = []
        self.finished = 0
        self.gate: threading.Event | None = None
        self.fail = False
        self.started = threading.Event()
        self._state_lock = threading.Lock()

    def recheck(self, platform):
        with self._state_lock:
            self.recheck_calls.append(platform)
        self.started.set()
        try:
            if self.gate is not None:
                self.gate.wait(10)
            if self.fail:
                raise RuntimeError("cli list timed out")
            for row in self.rows:
                if row["platform"] == platform and platform in self.next_status:
                    row["status"] = self.next_status[platform]
        finally:
            with self._state_lock:
                self.finished += 1

    def set_status(self, agent_id: str, status: str):
        platform, role = agent_id.split(".")
        for row in self.rows:
            if row["platform"] == platform and row["role"] == role:
                row["status"] = status


def root_ids(gw: Gateway) -> list[str]:
    return [skill["id"] for skill in gw.root_card()["skills"]]


def passing_reply(text: str) -> dict:
    """A completed run whose reply ends with a passing E2E line (subagent tasks need one)."""
    return {"error": None, "stop_reason": "end_turn", "text": f"{text}\nE2E: passed",
            "exit_code": 0, "warnings": []}


class FakeExecutor:
    """Records calls. Optionally blocks on ``gate`` or returns ``next_result``."""

    def __init__(self):
        self.calls: list[dict] = []
        self.gate: threading.Event | None = None
        self.next_result: dict | None = None
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, platform, role, prompt, root, **kwargs):
        with self._lock:
            self.calls.append({"platform": platform, "role": role, "prompt": prompt,
                               "root": root, **kwargs})
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.gate is not None:
                self.gate.wait(10)
            if self.next_result is not None:
                return dict(self.next_result)
            return {"platform": platform, "role": role,
                    "model": kwargs.get("model") or "codex-m1", "effort": kwargs.get("effort"),
                    "transport": "fake", "session_id": None, "stop_reason": "end_turn",
                    "text": f"fake result for {platform}.{role}", "usage": None,
                    "exit_code": 0, "error": None, "warnings": []}
        finally:
            with self._lock:
                self.active -= 1


class CancellableExecutor:
    """The first run blocks until its cancel_event is set (like run_task on a cancelled agent).
    Later runs return at once."""

    def __init__(self):
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def __call__(self, platform, role, prompt, root, *, timeout=None, model=None, effort=None,
                 env=None, cancel_event=None):
        with self._lock:
            self.calls.append({"prompt": prompt, "env": env, "cancel_event": cancel_event,
                               "timeout": timeout})
            index = len(self.calls)
        if index == 1 and cancel_event is not None:
            cancel_event.wait(10)
            return {"error": None, "stop_reason": "cancelled", "text": "", "exit_code": None,
                    "warnings": []}
        return {"error": None, "stop_reason": "end_turn", "text": f"done: {prompt}", "exit_code": 0,
                "warnings": []}


# Positive waits use generous deadlines: Windows CI runners are slow at file I/O and thread start-up.
# A passing wait returns as soon as the predicate holds, so the deadline only matters on failure.
def wait_for(predicate, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


GATEWAY_THREAD_PREFIXES = ("a2a-task-", "a2a-exec-", "a2a-recheck-")


def join_gateway_threads(timeout: float = 10.0) -> None:
    """Wait (one total limit) for the gateway's task, executor and recheck threads to finish.

    Gateway.stop() does not wait for them, and they write the task record and the vault into the
    temp folder, so a test must join them before it deletes that folder."""
    deadline = time.monotonic() + timeout
    threads = [t for t in threading.enumerate() if t.name.startswith(GATEWAY_THREAD_PREFIXES)]
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    alive = [t.name for t in threads if t.is_alive()]
    if alive:
        raise AssertionError(f"gateway threads still running after {timeout:g} s: {', '.join(alive)}")


def raw_request(port: int, method: str, path: str, *, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


class GatewayTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "home"
        self.home.mkdir()
        self.registry = FakeRegistry()
        self.executor = FakeExecutor()
        self.gw: Gateway | None = None
        self.client: A2AClient | None = None

    def tearDown(self):
        self.release_gates()
        if self.gw is not None:
            self.gw.stop()
        join_gateway_threads()
        self._tmp.cleanup()

    def release_gates(self) -> None:
        """Let every held run or check finish, so its thread can end before the temp folder goes."""
        for owner in (self.executor, self.registry, getattr(self.gw, "_executor", None)):
            gate = getattr(owner, "gate", None)
            if gate is not None:
                gate.set()

    def start(self, **options) -> Gateway:
        opts = {"executor": self.executor, "registry": self.registry,
                "task_timeout": 5.0, "timeout_grace": 0.5}
        opts.update(options)
        self.gw = Gateway(self.root, self.home, **opts)
        self.gw.start()
        self.client = A2AClient(self.gw.url, self.gw.token, timeout=10)
        return self.gw

    def auth_headers(self, **extra):
        headers = {"Authorization": f"Bearer {self.gw.token}", "A2A-Version": "1.0"}
        headers.update(extra)
        return headers

    def task_state(self, task_id: str, agent: str = "codex.subagent") -> str:
        return self.client.get_task(agent, task_id)["status"]["state"]

    def wait_state(self, task_id: str, state: str, agent: str = "codex.subagent", timeout: float = 20.0) -> dict:
        self.assertTrue(wait_for(lambda: self.task_state(task_id, agent) == state, timeout),
                        f"task {task_id} never reached {state}")
        return self.client.get_task(agent, task_id)


class ProtocolHelperTests(unittest.TestCase):
    def test_text_from_message_joins_text_parts(self):
        message = {"parts": [{"text": "one"}, {"data": {}}, {"text": "two"}]}
        self.assertEqual(proto.text_from_message(message), "one\ntwo")

    def test_text_from_message_requires_text(self):
        with self.assertRaises(ValueError):
            proto.text_from_message({"parts": [{"url": "https://example.test"}]})
        with self.assertRaises(ValueError):
            proto.text_from_message("not an object")

    def test_parse_sse_frames(self):
        lines = [b": comment\n", b"data: {\"a\": 1}\n", b"\n", b"data: x\n", b"data: y\n", b"\n"]
        self.assertEqual(list(proto.parse_sse(lines)), ['{"a": 1}', "x\ny"])

    def test_verified_constants(self):
        self.assertEqual(proto.SPEC_VERSION, "1.0.0")
        self.assertEqual(proto.AGENT_CARD_PATH, "/.well-known/agent-card.json")
        self.assertEqual(proto.METHOD_SEND_MESSAGE, "SendMessage")
        self.assertEqual(proto.ERR_TASK_NOT_FOUND, -32001)
        self.assertEqual(proto.ERR_TASK_NOT_CANCELABLE, -32002)
        self.assertIn(proto.TASK_STATE_CANCELED, proto.TERMINAL_STATES)


class GatewaySecurityTests(GatewayTestCase):
    def test_binds_loopback_only(self):
        gw = self.start()
        self.assertEqual(gw.host, "127.0.0.1")
        self.assertEqual(gw._server.server_address[0], "127.0.0.1")
        self.assertTrue(gw.url.startswith("http://127.0.0.1:"))

    def test_non_loopback_host_refused_without_allow_remote(self):
        with self.assertRaises(ValueError):
            Gateway(self.root, self.home, host="0.0.0.0", registry=self.registry)
        Gateway(self.root, self.home, host="0.0.0.0", allow_remote=True, registry=self.registry)

    def test_token_required(self):
        gw = self.start()
        status, _, _ = raw_request(gw._server.server_address[1], "GET", "/agents/codex.subagent/.well-known/agent-card.json")
        self.assertEqual(status, 401)
        status, _, _ = raw_request(gw._server.server_address[1], "GET", "/agents/codex.subagent/.well-known/agent-card.json",
                                   headers={"Authorization": "Bearer wrong-token"})
        self.assertEqual(status, 401)
        status, _, _ = raw_request(gw._server.server_address[1], "POST", "/agents/codex.subagent/",
                                   headers={"Content-Type": "application/json"}, body=b"{}")
        self.assertEqual(status, 401)

    def test_host_header_guard(self):
        gw = self.start()
        status, _, body = raw_request(gw._server.server_address[1], "GET", "/.well-known/agent-card.json",
                                      headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        self.assertIn(b"Host", body)

    def test_origin_guard(self):
        gw = self.start()
        port = gw._server.server_address[1]
        status, _, _ = raw_request(port, "GET", "/.well-known/agent-card.json",
                                   headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = raw_request(port, "GET", "/.well-known/agent-card.json", headers={"Origin": "null"})
        self.assertEqual(status, 200)

    def test_root_card_public_lists_only_verified(self):
        gw = self.start()
        status, _, body = raw_request(gw._server.server_address[1], "GET", "/.well-known/agent-card.json")
        self.assertEqual(status, 200)
        card = json.loads(body)
        self.assertEqual([s["id"] for s in card["skills"]], ["codex.subagent"])
        self.assertEqual(card["supportedInterfaces"][0]["url"], f"{gw.url}/agents/codex.subagent/")
        self.assertEqual(card["supportedInterfaces"][0]["protocolBinding"], "JSONRPC")

    def test_agent_card_fields(self):
        self.start()
        card = self.client.agent_card("codex.subagent")
        for key in ("name", "description", "supportedInterfaces", "version", "capabilities",
                    "defaultInputModes", "defaultOutputModes", "skills"):
            self.assertIn(key, card)
        self.assertEqual(card["capabilities"], {"streaming": True, "pushNotifications": False})
        self.assertEqual(card["securitySchemes"]["bearer"]["httpAuthSecurityScheme"]["scheme"], "Bearer")
        self.assertEqual(card["skills"][0]["id"], "code-task")
        self.assertIn("codex-m1", card["description"])
        self.assertIn("low", card["description"])
        self.assertEqual(self.client.list_agents(), ["codex.subagent"])

    def test_unverified_agents_are_not_published(self):
        self.start()
        for agent in ("claude.subagent", "opencode.subagent"):
            with self.assertRaises(A2AError) as ctx:
                self.client.agent_card(agent)
            self.assertEqual(ctx.exception.status, 404)
            with self.assertRaises(A2AError) as ctx:
                self.client.send(agent, "hello")
            self.assertEqual(ctx.exception.code, -32602)
            self.assertIn("model_setup", ctx.exception.message)
        with self.assertRaises(A2AError) as ctx:
            self.client.send("nope.subagent", "hello")
        self.assertEqual(ctx.exception.code, -32602)

    def test_invalid_json_and_params(self):
        gw = self.start()
        port = gw._server.server_address[1]
        status, _, body = raw_request(port, "POST", "/agents/codex.subagent/",
                                      headers=self.auth_headers(**{"Content-Type": "application/json"}),
                                      body=b"{bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                              "params": {"message": {"parts": []}}}).encode()
        status, _, body = raw_request(port, "POST", "/agents/codex.subagent/",
                                      headers=self.auth_headers(**{"Content-Type": "application/json"}),
                                      body=payload)
        self.assertEqual(json.loads(body)["error"]["code"], -32602)


class GatewayTaskTests(GatewayTestCase):
    def test_send_nonblocking_completes_with_artifact_and_vault_card(self):
        self.start()
        self.executor.next_result = passing_reply("fake result for codex.subagent")
        task = self.client.send("codex.subagent", "fix the parser", metadata={"files": ["src/parse.py"]})
        self.assertIn(task["status"]["state"], (proto.TASK_STATE_SUBMITTED, proto.TASK_STATE_WORKING,
                                                proto.TASK_STATE_COMPLETED))
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertEqual(final["artifacts"][0]["parts"][0]["text"], "fake result for codex.subagent\nE2E: passed")
        self.assertEqual(final["metadata"]["e2e"], {"status": "passed", "detail": ""})
        self.assertEqual(final["history"][0]["parts"][0]["text"], "fix the parser")
        prompt = self.executor.calls[0]["prompt"]
        self.assertIn("fix the parser", prompt)
        self.assertIn("src/parse.py", prompt)
        vault_id = final["metadata"]["vaultTaskId"]
        self.assertEqual(vault.get_note(self.root, vault_id)["meta"]["status"], "done")
        self.assertTrue(any(row.get("title") == "fix the parser"
                            for row in vault.list_notes(self.root, kind="task")))

    def test_blocking_send_returns_terminal_task(self):
        self.start()
        task = self.client.send("codex.subagent", "quick one", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertEqual(task["artifacts"][0]["parts"][0]["text"], "fake result for codex.subagent")

    def test_denied_turn_fails_but_a_genuine_cancel_is_canceled(self):
        base = {"platform": "codex", "role": "subagent", "model": "m", "effort": None, "transport": "acp",
                "session_id": "s", "usage": None, "exit_code": 0, "warnings": [], "text": ""}
        self.start()
        # run_task shape for a denial the Codex adapter reported as "cancelled" (no cancel requested)
        self.executor.next_result = dict(base, stop_reason="denied", exit_code=1, error=(
            "agent was denied permission for: edit (write /outside)"),
            permission_denials=[{"kind": "edit", "title": "write /outside"}])
        denied = self.client.send("codex.subagent", "write outside", blocking=True)
        self.assertEqual(denied["status"]["state"], proto.TASK_STATE_FAILED)
        # run_task shape for a real cancel: stop_reason cancelled, no error
        self.executor.next_result = dict(base, stop_reason="cancelled", error=None)
        cancelled = self.client.send("codex.subagent", "stop me", blocking=True)
        self.assertEqual(cancelled["status"]["state"], proto.TASK_STATE_CANCELED)

    def test_streaming_event_order(self):
        self.start()
        events = list(self.client.stream("codex.subagent", "stream me"))
        kinds = [next(iter(event)) for event in events]
        self.assertEqual(kinds, ["task", "statusUpdate", "artifactUpdate", "statusUpdate"])
        self.assertEqual(events[1]["statusUpdate"]["status"]["state"], proto.TASK_STATE_WORKING)
        self.assertEqual(events[2]["artifactUpdate"]["artifact"]["parts"][0]["text"],
                         "fake result for codex.subagent")
        self.assertEqual(events[-1]["statusUpdate"]["status"]["state"], proto.TASK_STATE_COMPLETED)

    def test_subscribe_to_finished_task_streams_and_ends(self):
        gw = self.start()
        task = self.client.send("codex.subagent", "done already", blocking=True)
        status, headers, body = raw_request(
            gw._server.server_address[1], "POST", "/agents/codex.subagent/",
            headers=self.auth_headers(**{"Content-Type": "application/json", "Accept": "text/event-stream"}),
            body=json.dumps({"jsonrpc": "2.0", "id": 7, "method": "SubscribeToTask",
                             "params": {"id": task["id"]}}).encode())
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/event-stream"))
        frames = [json.loads(p) for p in proto.parse_sse(body.splitlines(keepends=True))]
        self.assertEqual(frames[0]["id"], 7)
        self.assertEqual(frames[-1]["result"]["statusUpdate"]["status"]["state"], proto.TASK_STATE_COMPLETED)

    def test_cancel_running_task(self):
        self.start()
        self.executor.gate = threading.Event()
        task = self.client.send("codex.subagent", "long job")
        self.wait_state(task["id"], proto.TASK_STATE_WORKING)
        canceled = self.client.cancel("codex.subagent", task["id"])
        self.assertEqual(canceled["status"]["state"], proto.TASK_STATE_CANCELED)
        self.executor.gate.set()
        time.sleep(0.2)
        final = self.client.get_task("codex.subagent", task["id"])
        self.assertEqual(final["status"]["state"], proto.TASK_STATE_CANCELED)
        self.assertEqual(final["artifacts"], [])
        self.assertEqual(vault.get_note(self.root, final["metadata"]["vaultTaskId"])["meta"]["status"], "blocked")

    def test_cancel_terminal_task_is_not_cancelable(self):
        self.start()
        task = self.client.send("codex.subagent", "finish", blocking=True)
        with self.assertRaises(A2AError) as ctx:
            self.client.cancel("codex.subagent", task["id"])
        self.assertEqual(ctx.exception.code, -32002)

    def test_unknown_task_is_task_not_found(self):
        self.start()
        with self.assertRaises(A2AError) as ctx:
            self.client.get_task("codex.subagent", "missing-task")
        self.assertEqual(ctx.exception.code, -32001)
        with self.assertRaises(A2AError) as ctx:
            self.client.cancel("codex.subagent", "missing-task")
        self.assertEqual(ctx.exception.code, -32001)

    def test_depth_limit(self):
        self.start(max_depth=2)
        with self.assertRaises(A2AError) as ctx:
            self.client.send("codex.subagent", "too deep", metadata={"ao_depth": 3})
        self.assertEqual(ctx.exception.code, -32602)
        with self.assertRaises(A2AError):
            self.client.send("codex.subagent", "bad type", metadata={"ao_depth": "2"})
        task = self.client.send("codex.subagent", "at the limit", metadata={"ao_depth": 2}, blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertEqual(task["metadata"]["depth"], 2)
        self.assertIn("depth 2 of max 2", self.executor.calls[-1]["prompt"])

    def test_concurrency_queues_beyond_max(self):
        self.start(max_concurrent=3)
        self.executor.gate = threading.Event()
        ids = [self.client.send("codex.subagent", f"job {i}")["id"] for i in range(4)]

        def settled():
            states = [self.task_state(t) for t in ids]
            return states.count(proto.TASK_STATE_WORKING) == 3 and states.count(proto.TASK_STATE_SUBMITTED) == 1

        self.assertTrue(wait_for(settled, timeout=30),
                        "expected 3 working and 1 queued, got "
                        f"{[self.task_state(t) for t in ids]}")
        self.assertTrue(wait_for(lambda: self.executor.active == 3), "three executors never overlapped")
        time.sleep(0.2)  # the queued task must not reach the executor while all slots are busy
        self.assertEqual(self.executor.active, 3)
        self.assertEqual(len(self.executor.calls), 3)
        self.executor.gate.set()
        for task_id in ids:
            self.wait_state(task_id, proto.TASK_STATE_COMPLETED)
        self.assertEqual(len(self.executor.calls), 4)
        self.assertEqual(self.executor.max_active, 3)

    def test_model_and_effort_override_reach_executor(self):
        self.start()
        self.client.send("codex.subagent", "override", metadata={"model": "m-over", "effort": "high"},
                         blocking=True)
        call = self.executor.calls[-1]
        self.assertEqual(call["model"], "m-over")
        self.assertEqual(call["effort"], "high")
        self.assertEqual(call["timeout"], 5.0)

    def test_timeout_fails_task(self):
        self.start(task_timeout=0.3, timeout_grace=0.2)
        self.executor.gate = threading.Event()
        task = self.client.send("codex.subagent", "hangs")
        final = self.wait_state(task["id"], proto.TASK_STATE_FAILED, timeout=5)
        self.assertIn("timed out", final["status"]["message"]["parts"][0]["text"])
        self.assertEqual(vault.get_note(self.root, final["metadata"]["vaultTaskId"])["meta"]["status"], "blocked")

    def test_executor_error_fails_task(self):
        self.start()
        self.executor.next_result = {"error": "boom: agent exited", "text": "", "stop_reason": None}
        task = self.client.send("codex.subagent", "explode", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_FAILED)
        self.assertIn("boom", task["status"]["message"]["parts"][0]["text"])

    def test_list_tasks(self):
        self.start()
        self.client.send("codex.subagent", "one", blocking=True)
        self.client.send("codex.subagent", "two", blocking=True)
        listed = self.client._rpc("codex.subagent", "ListTasks", {})
        self.assertEqual(listed["totalSize"], 2)
        self.assertEqual(len(listed["tasks"]), 2)

    def test_unsupported_methods(self):
        self.start()
        with self.assertRaises(A2AError) as ctx:
            self.client._rpc("codex.subagent", "CreateTaskPushNotificationConfig", {})
        self.assertEqual(ctx.exception.code, -32003)
        with self.assertRaises(A2AError) as ctx:
            self.client._rpc("codex.subagent", "GetExtendedAgentCard", {})
        self.assertEqual(ctx.exception.code, -32007)
        with self.assertRaises(A2AError) as ctx:
            self.client._rpc("codex.subagent", "NoSuchMethod", {})
        self.assertEqual(ctx.exception.code, -32601)


class GatewayCancelAndEnvTests(GatewayTestCase):
    def test_cancel_running_task_frees_slot_for_queued_task(self):
        executor = CancellableExecutor()
        self.start(executor=executor, max_concurrent=1)
        first = self.client.send("codex.subagent", "first job")
        self.wait_state(first["id"], proto.TASK_STATE_WORKING)
        self.assertTrue(wait_for(lambda: len(executor.calls) == 1), "first run never started")
        second = self.client.send("codex.subagent", "second job")
        self.assertEqual(self.task_state(second["id"]), proto.TASK_STATE_SUBMITTED)
        self.assertEqual(len(executor.calls), 1)

        canceled = self.client.cancel("codex.subagent", first["id"])
        self.assertEqual(canceled["status"]["state"], proto.TASK_STATE_CANCELED)
        self.assertTrue(executor.calls[0]["cancel_event"].is_set())

        final = self.wait_state(second["id"], proto.TASK_STATE_COMPLETED)
        self.assertIn("done: ", final["artifacts"][0]["parts"][0]["text"])
        self.assertIn("second job", executor.calls[1]["prompt"])
        self.assertEqual(len(executor.calls), 2)
        self.assertEqual(self.task_state(first["id"]), proto.TASK_STATE_CANCELED)

    def test_cancel_queued_task_never_reaches_executor(self):
        executor = CancellableExecutor()
        self.start(executor=executor, max_concurrent=1)
        first = self.client.send("codex.subagent", "blocking job")
        self.wait_state(first["id"], proto.TASK_STATE_WORKING)
        self.assertTrue(wait_for(lambda: len(executor.calls) == 1), "first run never started")
        queued = self.client.send("codex.subagent", "queued job")
        self.client.cancel("codex.subagent", queued["id"])
        self.assertEqual(self.task_state(queued["id"]), proto.TASK_STATE_CANCELED)
        self.client.cancel("codex.subagent", first["id"])
        self.wait_state(first["id"], proto.TASK_STATE_CANCELED)
        time.sleep(0.2)
        self.assertEqual(len(executor.calls), 1)
        self.assertNotIn("queued job", executor.calls[0]["prompt"])

    def test_executor_receives_cancel_event_and_depth_env(self):
        self.start()
        task = self.client.send("codex.subagent", "with env", metadata={"ao_depth": 1}, blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        call = self.executor.calls[-1]
        self.assertIsInstance(call["cancel_event"], threading.Event)
        self.assertEqual(call["env"], {
            "AO_A2A_DEPTH": "2",
            "AO_PLATFORM": "codex",
            "AO_AGENT": "codex.subagent",
            "AO_TASK_ID": task["id"],
        })

    def test_default_depth_env_is_one(self):
        self.start()
        self.client.send("codex.subagent", "top level", blocking=True)
        self.assertEqual(self.executor.calls[-1]["env"]["AO_A2A_DEPTH"], "1")

    def test_executor_without_new_keywords_still_runs(self):
        seen = {}

        def legacy(platform, role, prompt, root, *, timeout=None, model=None, effort=None):
            seen["timeout"] = timeout
            return {"error": None, "stop_reason": "end_turn", "text": "legacy ok", "warnings": []}

        self.start(executor=legacy)
        task = self.client.send("codex.subagent", "old style", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertEqual(task["artifacts"][0]["parts"][0]["text"], "legacy ok")
        self.assertEqual(seen["timeout"], 5.0)

    def test_cancelled_stop_reason_from_executor_maps_to_canceled(self):
        self.start()
        self.executor.next_result = {"error": None, "stop_reason": "cancelled", "text": "", "warnings": []}
        task = self.client.send("codex.subagent", "stopped by agent", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_CANCELED)


class GatewayLifecycleTests(GatewayTestCase):
    def test_state_and_token_files(self):
        gw = self.start()
        state = proto.read_state(self.home)
        self.assertEqual(state["url"], gw.url)
        self.assertEqual(state["pid"], os.getpid())
        self.assertEqual(state["spec_version"], "1.0.0")
        self.assertEqual(Path(state["root"]), self.root.resolve())
        token_file = proto.token_path(self.home)
        self.assertEqual(token_file.read_text(encoding="utf-8"), gw.token)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
        gw.stop()
        self.assertIsNone(proto.read_state(self.home))

    def test_discover_round_trip(self):
        gw = self.start()
        found = proto.discover(self.home)
        self.assertEqual(found, {"url": gw.url, "token": gw.token})
        gw.stop()
        self.assertIsNone(proto.discover(self.home))

    def test_status_and_admin_stop_via_cli(self):
        gw = self.start()
        out = io.StringIO()
        self.assertEqual(gw_mod.main(["status", "--json", "--home", str(self.home)], out=out), 0)
        self.assertTrue(json.loads(out.getvalue())["running"])
        out = io.StringIO()
        self.assertEqual(gw_mod.main(["stop", "--home", str(self.home)], out=out), 0)
        self.assertIn("stopped", out.getvalue())
        self.assertIsNone(proto.read_state(self.home))
        out = io.StringIO()
        self.assertEqual(gw_mod.main(["status", "--home", str(self.home)], out=out), 1)
        self.assertIn("not running", out.getvalue())
        gw.stop()

    def test_token_command_prints_path_not_token(self):
        gw = self.start()
        out = io.StringIO()
        self.assertEqual(gw_mod.main(["token", "--home", str(self.home)], out=out), 0)
        self.assertIn(str(proto.token_path(self.home)), out.getvalue())
        self.assertNotIn(gw.token, out.getvalue())

    def test_second_gateway_refused_while_first_runs(self):
        self.start()
        other = Gateway(self.root, self.home, registry=self.registry, executor=self.executor)
        with self.assertRaises(RuntimeError):
            other.start()


class RecheckTests(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.registry = RecheckRegistry()

    def start_verified(self, **options) -> Gateway:
        """Start with opencode verified, so start() runs no check and later stale states are the test's."""
        self.registry.set_status("opencode.subagent", "verified")
        return self.start(**options)

    def test_stale_entry_is_published_after_start_recheck(self):
        self.registry.next_status = {"opencode": "verified"}
        gw = self.start()  # opencode.subagent is stale in the fixture rows
        self.assertEqual(self.registry.recheck_calls, ["opencode"])  # codex is verified, claude not set
        self.assertEqual(root_ids(gw), ["codex.subagent", "opencode.subagent"])
        card = self.client.agent_card("opencode.subagent")
        self.assertEqual(card["skills"][0]["id"], "code-task")

    def test_entry_that_turns_stale_is_published_on_a_later_request(self):
        gw = self.start_verified()
        self.assertEqual(self.registry.recheck_calls, [])
        self.registry.set_status("opencode.subagent", STALE)
        self.registry.next_status = {"opencode": "verified"}
        self.assertEqual(root_ids(gw), ["codex.subagent"])  # last known state is served at once
        self.assertTrue(wait_for(lambda: "opencode.subagent" in root_ids(gw)),
                        "background re-check never published opencode.subagent")

    def test_recheck_is_throttled_per_platform(self):
        gw = self.start(recheck_interval=60.0)  # stale at start: one check here
        self.assertTrue(wait_for(lambda: self.registry.finished == 1))
        for _ in range(5):
            root_ids(gw)
        self.client.list_agents()
        self.assertEqual(self.registry.recheck_calls, ["opencode"])
        gw._last_recheck["opencode"] -= 120.0  # the interval has passed
        root_ids(gw)
        self.assertTrue(wait_for(lambda: self.registry.finished == 2))
        self.assertEqual(self.registry.recheck_calls, ["opencode", "opencode"])
        with self.assertRaises(ValueError):
            Gateway(self.root, self.home, registry=self.registry, recheck_interval=-1)

    def test_invalid_entry_stays_hidden_and_is_not_rechecked(self):
        self.registry.set_status("opencode.subagent", "invalid")
        gw = self.start()
        self.assertEqual(root_ids(gw), ["codex.subagent"])
        with self.assertRaises(A2AError) as ctx:
            self.client.agent_card("opencode.subagent")
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(A2AError) as ctx:
            self.client.send("opencode.subagent", "hello")
        self.assertEqual(ctx.exception.code, -32602)
        self.assertEqual(self.registry.recheck_calls, [])

    def test_slow_recheck_does_not_block_root_card(self):
        gw = self.start_verified()  # no check at start
        self.registry.gate = threading.Event()
        self.registry.set_status("opencode.subagent", STALE)
        self.registry.next_status = {"opencode": "verified"}
        started = time.monotonic()
        self.assertEqual(root_ids(gw), ["codex.subagent"])
        self.assertTrue(self.registry.started.wait(5), "re-check did not start")
        status, _, body = raw_request(gw._server.server_address[1], "GET", "/.well-known/agent-card.json")
        self.assertEqual(status, 200)
        self.assertEqual([s["id"] for s in json.loads(body)["skills"]], ["codex.subagent"])
        self.assertLess(time.monotonic() - started, 5.0, "root card waited for the blocked re-check")
        self.registry.gate.set()
        self.assertTrue(wait_for(lambda: "opencode.subagent" in root_ids(gw)))

    def test_failed_recheck_is_recorded_and_keeps_serving(self):
        gw = self.start_verified()
        self.registry.set_status("opencode.subagent", STALE)
        self.registry.fail = True
        self.assertEqual(root_ids(gw), ["codex.subagent"])
        self.assertTrue(wait_for(lambda: gw.recheck_errors.get("opencode") == "cli list timed out"))
        self.assertEqual(root_ids(gw), ["codex.subagent"])

    def test_registry_without_recheck_is_a_noop(self):
        gw = self.start(registry=FakeRegistry())  # no recheck method on this registry
        self.assertEqual(root_ids(gw), ["codex.subagent"])
        gw.refresh_agent("opencode.subagent", wait=0.5)
        self.assertEqual(root_ids(gw), ["codex.subagent"])

    def test_status_json_reports_agent_availability(self):
        rows = [
            {"platform": "codex", "role": "subagent", "model": "codex-m1", "effort": "low",
             "status": "verified", "reason": "listed by codex CLI"},
            {"platform": "opencode", "role": "subagent", "model": "oc-m", "effort": None,
             "status": STALE, "reason": "never checked"},
            {"platform": "antigravity", "role": "orchestrator", "model": "ag-m", "effort": None,
             "status": "unverified", "reason": "CLI missing"},
            {"platform": "claude", "role": "subagent", "model": "bad", "effort": None,
             "status": "invalid", "reason": "model 'bad' not offered by claude"},
            {"platform": "gemini", "role": "subagent", "model": None, "effort": None,
             "status": "not set", "reason": ""},
        ]
        self.start()
        with mock.patch.object(gw_mod.model_registry, "status_rows", return_value=rows):
            out = io.StringIO()
            self.assertEqual(gw_mod.main(["status", "--json", "--home", str(self.home)], out=out), 0)
            payload = json.loads(out.getvalue())
            out = io.StringIO()
            self.assertEqual(gw_mod.main(["status", "--json", "--home", str(self.home),
                                          "--root", str(self.root)], out=out), 0)
        by_agent = {a["agent"]: a for a in payload["agents"]}
        self.assertEqual(sorted(by_agent), ["antigravity.orchestrator", "claude.subagent",
                                            "codex.subagent", "opencode.subagent"])
        self.assertEqual(by_agent["codex.subagent"]["availability"], "published")
        self.assertEqual(by_agent["opencode.subagent"]["availability"], "stale")
        self.assertEqual(by_agent["opencode.subagent"]["reason"], "never checked")
        self.assertEqual(by_agent["antigravity.orchestrator"]["availability"], "unverified")
        self.assertEqual(by_agent["claude.subagent"]["availability"], "invalid")
        self.assertIn("not offered", by_agent["claude.subagent"]["reason"])
        self.assertTrue(payload["running"])
        self.gw.stop()
        out = io.StringIO()
        with mock.patch.object(gw_mod.model_registry, "status_rows", return_value=rows):
            self.assertEqual(gw_mod.main(["status", "--json", "--home", str(self.home)], out=out), 1)
        self.assertEqual(len(json.loads(out.getvalue())["agents"]), 4)


class InjectedRegistry:
    """tools.model_registry bound to one root and home, with an injected `which` and CLI runner."""

    def __init__(self, root, home, which, runner):
        self.root, self.home, self.which, self.runner = root, home, which, runner

    def status_rows(self):
        return registry.status_rows(root=self.root, home=self.home)

    def resolve(self, platform, role, root=None):
        return registry.resolve(platform, role, root=self.root, home=self.home,
                                runner=self.runner, which=self.which)

    def recheck(self, platform):
        registry.check(root=self.root, home=self.home, runner=self.runner, which=self.which,
                       platforms=[platform])


class ClaudeCliGatewayTests(GatewayTestCase):
    """claude.subagent is published only while its CLI is on PATH (`path` is the injected PATH)."""

    def setUp(self):
        super().setUp()
        self.path = {"claude": None}
        registry.write_scope(registry.global_config_path(self.home),
                             {"claude": {"subagent": {"model": "haiku", "effort": "medium"}}})

    def claude_registry(self):
        def runner(argv, timeout):
            return SimpleNamespace(returncode=0, stdout="2.1.0 (Claude Code)\n", stderr="")
        return InjectedRegistry(self.root, self.home, lambda name: self.path.get(name), runner)

    def test_cli_missing_is_not_published_and_resolve_refuses(self):
        self.registry = self.claude_registry()
        gw = self.start(registry=self.registry, recheck_interval=0)
        self.assertNotIn("claude.subagent", root_ids(gw))
        with self.assertRaises(A2AError) as ctx:
            self.client.send("claude.subagent", "hello")
        self.assertEqual(ctx.exception.code, -32602)
        with self.assertRaisesRegex(registry.ModelConfigError, "claude CLI not found on PATH"):
            self.registry.resolve("claude", "subagent")

    def test_cli_present_is_published_and_resolves(self):
        self.path["claude"] = "/usr/local/bin/claude"
        self.registry = self.claude_registry()
        gw = self.start(registry=self.registry, recheck_interval=0)
        self.assertIn("claude.subagent", root_ids(gw))
        self.assertEqual(self.registry.resolve("claude", "subagent")["status"], "verified")

    def test_cli_installed_later_is_published_on_a_later_recheck(self):
        self.registry = self.claude_registry()
        gw = self.start(registry=self.registry, recheck_interval=0)
        self.assertNotIn("claude.subagent", root_ids(gw))
        self.path["claude"] = "/usr/local/bin/claude"
        self.assertTrue(wait_for(lambda: "claude.subagent" in root_ids(gw)),
                        "claude.subagent was not published after the CLI was installed")

    def test_cli_removed_later_is_unpublished_and_refused(self):
        self.path["claude"] = "/usr/local/bin/claude"
        self.registry = self.claude_registry()
        gw = self.start(registry=self.registry, recheck_interval=0)
        self.assertIn("claude.subagent", root_ids(gw))
        self.path["claude"] = None
        self.assertTrue(wait_for(lambda: "claude.subagent" not in root_ids(gw)),
                        "claude.subagent stayed published after the CLI was removed")
        with self.assertRaisesRegex(registry.ModelConfigError, "claude CLI not found on PATH"):
            self.registry.resolve("claude", "subagent")

    def test_old_verified_lock_without_cli_is_corrected_at_start(self):
        lock = registry.lock_path(home=self.home)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"claude": {"subagent": {
            "model": "haiku", "effort": "medium", "status": "verified", "display": "haiku",
            "reason": "validated against documented aliases (no CLI list)", "cli_version": None,
            "checked_at": "2026-01-01T00:00:00+00:00",
        }}}), encoding="utf-8")
        self.registry = self.claude_registry()
        gw = self.start(registry=self.registry)
        self.assertNotIn("claude.subagent", root_ids(gw))
        self.assertEqual(json.loads(lock.read_text(encoding="utf-8"))["claude"]["subagent"]["status"],
                         "unverified")


class GatewayPermissionTests(GatewayTestCase):
    """Permission mode is fixed at startup, passed to the executor, and never raised by a request."""

    def test_default_mode_is_edit(self):
        self.start()
        self.client.send("codex.subagent", "job", blocking=True)
        self.assertEqual(self.executor.calls[-1]["permission_mode"], "edit")

    def test_constructor_mode_reaches_executor(self):
        self.start(permission_mode="read")
        self.client.send("codex.subagent", "job", blocking=True)
        self.assertEqual(self.executor.calls[-1]["permission_mode"], "read")

    def test_metadata_cannot_raise_the_mode(self):
        self.start(permission_mode="read")
        for key in ("permission_mode", "permissionMode"):
            self.client.send("codex.subagent", "job", metadata={key: "full"}, blocking=True)
            self.assertEqual(self.executor.calls[-1]["permission_mode"], "read", key)

    def test_invalid_constructor_mode_is_refused(self):
        with self.assertRaises(ValueError):
            Gateway(self.root, self.home, registry=self.registry, executor=self.executor,
                    permission_mode="admin")

    def test_denial_without_text_fails_the_task_with_the_message(self):
        self.start()
        self.executor.next_result = {
            "error": "agent was denied permission for: edit (File calc.py)", "text": "",
            "stop_reason": "end_turn", "exit_code": 1, "warnings": ["permission denied for: edit (File calc.py)"],
            "permission_denials": [{"kind": "edit", "title": "File calc.py"}],
        }
        task = self.client.send("codex.subagent", "fix calc", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_FAILED)
        self.assertIn("agent was denied permission for: edit (File calc.py)",
                      task["status"]["message"]["parts"][0]["text"])

    def test_denial_with_text_completes_and_shows_the_warning_in_status(self):
        self.start()
        self.executor.next_result = {
            "error": None, "text": "I could not edit the file.", "stop_reason": "end_turn", "exit_code": 0,
            "warnings": ["permission denied for: edit (File calc.py)"],
            "permission_denials": [{"kind": "edit", "title": "File calc.py"}],
        }
        task = self.client.send("codex.subagent", "fix calc", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertEqual(task["artifacts"][0]["parts"][0]["text"], "I could not edit the file.")
        self.assertIn("permission denied for: edit (File calc.py)", task["status"]["message"]["parts"][0]["text"])

    def test_completed_without_warnings_has_no_status_message(self):
        self.start()
        self.executor.next_result = passing_reply("clean result")
        task = self.client.send("codex.subagent", "clean job", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertNotIn("message", task["status"])

    def test_serve_parser_accepts_known_modes_only(self):
        for mode in ("read", "edit", "full"):
            args = gw_mod.build_parser().parse_args(["serve", "--permissions", mode])
            self.assertEqual(args.permissions, mode)
        self.assertEqual(gw_mod.build_parser().parse_args(["serve"]).permissions, "edit")
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit):
                gw_mod.build_parser().parse_args(["serve", "--permissions", "admin"])


class ApprovalExecutor:
    """Asks the approver for each request (one thread each, so several can be pending at once).

    With no approver (approvals disabled) every request is denied. ``gate``, when set, holds the
    run after all answers arrive. The text of the result is ``answers <list of bools>``.
    """

    def __init__(self, requests: list[dict]):
        self.requests = requests
        self.answers: list | None = None
        self.approver_seen: list = []
        self.finished = threading.Event()
        self.gate: threading.Event | None = None

    def __call__(self, platform, role, prompt, root, *, approver=None, **kwargs):
        self.approver_seen.append(approver)
        answers: list = [False] * len(self.requests)
        if approver is not None:
            def ask(index: int, request: dict) -> None:
                answers[index] = approver(dict(request))

            threads = [threading.Thread(target=ask, args=(i, r), daemon=True) for i, r in enumerate(self.requests)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.answers = answers
        if self.gate is not None:
            self.gate.wait(10)
        self.finished.set()
        return {"platform": platform, "role": role, "model": "codex-m1", "effort": None, "transport": "fake",
                "session_id": None, "stop_reason": "end_turn", "text": f"answers {answers}", "usage": None,
                "exit_code": 0, "error": None, "warnings": []}


EXECUTE_REQUEST = {"kind": "execute", "title": "run tests", "command": "python3 -m unittest",
                   "command_truncated": False, "paths": [], "reason": "command",
                   "outside_project": False, "diff": []}


class GatewayApprovalTests(GatewayTestCase):
    def admin(self, method: str, path: str, body=None, *, token: bool = True, headers=None):
        all_headers = dict(headers or {})
        if token:
            all_headers["Authorization"] = f"Bearer {self.gw.token}"
        raw = None
        if body is not None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            all_headers.setdefault("Content-Type", "application/json")
        status, _, data = raw_request(self.gw.port, method, path, headers=all_headers, body=raw)
        return status, (json.loads(data.decode("utf-8")) if data else None)

    def pending(self) -> list[dict]:
        status, payload = self.admin("GET", "/admin/approvals")
        self.assertEqual(status, 200)
        return payload["approvals"]

    def wait_pending(self, count: int) -> list[dict]:
        self.assertTrue(wait_for(lambda: len(self.pending()) == count), f"never {count} pending approvals")
        return self.pending()

    def decide(self, approval_id: str, decision: str):
        return self.admin("POST", f"/admin/approvals/{approval_id}", {"decision": decision})

    def status_text(self, task_id: str, agent: str = "codex.subagent") -> str:
        message = self.client.get_task(agent, task_id)["status"].get("message") or {}
        return "".join(part.get("text", "") for part in message.get("parts", []))

    def start_approval_gateway(self, requests, **options):
        executor = ApprovalExecutor(requests)
        options.setdefault("approval_timeout", 20.0)
        self.start(executor=executor, **options)
        return executor

    def test_approve_completes_the_task_and_state_goes_back_to_working(self):
        executor = self.start_approval_gateway([EXECUTE_REQUEST])
        executor.gate = threading.Event()
        self.addCleanup(executor.gate.set)
        task = self.client.send("codex.subagent", "job")
        (item,) = self.wait_pending(1)
        self.assertEqual(item["kind"], "execute")
        self.assertEqual(item["command"], "python3 -m unittest")
        self.assertEqual(item["agent"], "codex.subagent")
        self.assertEqual(item["task_id"], task["id"])
        self.assertIn("vault_task_id", item)
        self.assertIn("platform", item)
        self.assertIn("role", item)
        self.assertIn("created_at", item)
        self.assertIn("expires_at", item)
        self.wait_state(task["id"], proto.TASK_STATE_INPUT_REQUIRED)
        self.assertEqual(self.status_text(task["id"]), "waiting for approval: execute (python3 -m unittest)")
        status, payload = self.decide(item["id"], "allow")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"id": item["id"], "decision": "allow", "status": "resolved"})
        self.wait_state(task["id"], proto.TASK_STATE_WORKING)  # the run is still going: gate holds it
        executor.gate.set()
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertIn("answers [True]", final["artifacts"][0]["parts"][0]["text"])
        self.assertEqual(self.pending(), [])

    def test_deny_is_refused_to_the_agent(self):
        executor = self.start_approval_gateway([EXECUTE_REQUEST])
        task = self.client.send("codex.subagent", "job")
        (item,) = self.wait_pending(1)
        self.assertEqual(self.decide(item["id"], "deny")[0], 200)
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertIn("answers [False]", final["artifacts"][0]["parts"][0]["text"])
        self.assertEqual(executor.answers, [False])

    def test_timeout_denies_and_the_final_status_says_so(self):
        self.start_approval_gateway([EXECUTE_REQUEST], approval_timeout=0.4)
        task = self.client.send("codex.subagent", "job")
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertIn("answers [False]", final["artifacts"][0]["parts"][0]["text"])
        self.assertIn("approval timed out for execute: python3 -m unittest", self.status_text(task["id"]))
        self.assertIn("approval timed out", " ".join(final["metadata"]["warnings"]))
        self.assertEqual(self.pending(), [])

    def test_cancel_while_pending_releases_the_executor_and_stays_canceled(self):
        executor = self.start_approval_gateway([EXECUTE_REQUEST], approval_timeout=30.0)
        task = self.client.send("codex.subagent", "job")
        self.wait_pending(1)
        self.assertIn(task["id"], self.gw._running)  # waiting for a human still counts as running
        canceled = self.client.cancel("codex.subagent", task["id"])
        self.assertEqual(canceled["status"]["state"], proto.TASK_STATE_CANCELED)
        self.assertTrue(executor.finished.wait(10), "the executor stayed blocked on the approval")
        self.assertEqual(executor.answers, [False])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.task_state(task["id"]), proto.TASK_STATE_CANCELED)
        self.assertTrue(wait_for(lambda: task["id"] not in self.gw._running))

    def test_shutdown_while_pending_releases_the_executor(self):
        executor = self.start_approval_gateway([EXECUTE_REQUEST], approval_timeout=30.0)
        self.client.send("codex.subagent", "job")
        self.wait_pending(1)
        self.gw.shutdown()
        self.assertTrue(executor.finished.wait(10), "the executor stayed blocked after shutdown")
        self.assertEqual(executor.answers, [False])

    def test_two_pending_approvals_resolve_one_by_one(self):
        second = dict(EXECUTE_REQUEST, title="second request", command="echo second")
        executor = self.start_approval_gateway([EXECUTE_REQUEST, second])
        executor.gate = threading.Event()
        self.addCleanup(executor.gate.set)
        task = self.client.send("codex.subagent", "job")
        first_item, second_item = self.wait_pending(2)
        self.assertEqual(second_item["command"], "echo second")  # oldest first
        self.wait_state(task["id"], proto.TASK_STATE_INPUT_REQUIRED)
        self.assertEqual(self.decide(first_item["id"], "allow")[0], 200)
        self.assertEqual(self.task_state(task["id"]), proto.TASK_STATE_INPUT_REQUIRED)  # one still pending
        self.assertEqual([p["id"] for p in self.pending()], [second_item["id"]])
        self.assertEqual(self.decide(second_item["id"], "deny")[0], 200)
        self.wait_state(task["id"], proto.TASK_STATE_WORKING)
        executor.gate.set()
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertIn("answers [True, False]", final["artifacts"][0]["parts"][0]["text"])

    def test_concurrent_decisions_exactly_one_wins(self):
        self.start_approval_gateway([EXECUTE_REQUEST])
        self.client.send("codex.subagent", "job")
        (item,) = self.wait_pending(1)
        barrier = threading.Barrier(2)
        results: list[int] = []
        lock = threading.Lock()

        def post(decision: str) -> None:
            barrier.wait(10)
            status, _ = self.decide(item["id"], decision)
            with lock:
                results.append(status)

        threads = [threading.Thread(target=post, args=(d,)) for d in ("allow", "deny")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(sorted(results), [200, 409])

    def test_decision_errors_are_400_401_404_409_with_error_bodies(self):
        self.start_approval_gateway([EXECUTE_REQUEST])
        self.client.send("codex.subagent", "job")
        (item,) = self.wait_pending(1)
        path = f"/admin/approvals/{item['id']}"
        status, body = self.admin("POST", path, {"decision": "allow"}, token=False)
        self.assertEqual(status, 401)
        self.assertIn("error", body)
        status, body = self.admin("GET", "/admin/approvals", token=False)
        self.assertEqual(status, 401)
        for raw in (b"not json", b"[1, 2]", b"\xff"):
            status, body = self.admin("POST", path, raw)
            self.assertEqual(status, 400, raw)
            self.assertIn("error", body)
        for payload in ({}, {"decision": "maybe"}, {"decision": True}):
            status, body = self.admin("POST", path, payload)
            self.assertEqual(status, 400, payload)
            self.assertIn("error", body)
        status, body = self.admin("POST", path, None, headers={"Content-Length": "abc"})
        self.assertEqual(status, 400)
        status, body = self.admin("POST", "/admin/approvals/does-not-exist", {"decision": "allow"})
        self.assertEqual((status, "error" in body), (404, True))
        self.assertEqual(self.pending()[0]["id"], item["id"])  # bad requests change nothing
        self.assertEqual(self.decide(item["id"], "allow")[0], 200)
        status, body = self.decide(item["id"], "allow")
        self.assertEqual((status, "error" in body), (409, True))

    def test_oversized_admin_body_is_413(self):
        self.start_approval_gateway([EXECUTE_REQUEST])
        status, body = self.admin("POST", "/admin/approvals/x", None,
                                  headers={"Content-Length": str(gw_mod.MAX_BODY_BYTES + 1)})
        self.assertEqual(status, 413)
        self.assertIn("error", body)

    def test_expired_approval_answers_409_and_is_no_longer_listed(self):
        self.start_approval_gateway([EXECUTE_REQUEST], approval_timeout=0.3)
        self.client.send("codex.subagent", "job")
        (item,) = self.wait_pending(1)
        self.assertTrue(wait_for(lambda: not self.pending(), 10))
        status, body = self.decide(item["id"], "allow")
        self.assertEqual((status, "error" in body), (409, True))

    def test_resolved_ids_are_remembered_only_up_to_the_bound(self):
        self.start_approval_gateway([EXECUTE_REQUEST])
        for _ in range(3):  # three tasks, one approval each (max_concurrent is 3)
            self.client.send("codex.subagent", "job")
        items = self.wait_pending(3)
        with mock.patch.object(gw_mod, "APPROVAL_MEMORY", 2):
            for item in items:
                self.assertEqual(self.decide(item["id"], "deny")[0], 200)
            self.assertEqual(self.decide(items[-1]["id"], "allow")[0], 409)  # remembered
            self.assertEqual(self.decide(items[0]["id"], "allow")[0], 404)  # forgotten past the bound

    def test_list_reports_timeout_and_root(self):
        self.start_approval_gateway([], approval_timeout=12.5)
        status, payload = self.admin("GET", "/admin/approvals")
        self.assertEqual(status, 200)
        self.assertEqual(payload["approvals"], [])
        self.assertEqual(payload["timeout_seconds"], 12.5)
        self.assertEqual(payload["root"], str(self.root.resolve()))

    def test_metadata_cannot_disable_approvals(self):
        executor = self.start_approval_gateway([EXECUTE_REQUEST])
        for key in ("approval_timeout", "approvals", "approval_timeout_seconds"):
            self.client.send("codex.subagent", "job", metadata={key: 0}, blocking=False)
        self.wait_pending(3)
        self.assertTrue(all(approver is not None for approver in executor.approver_seen))

    def test_zero_timeout_turns_approvals_off(self):
        executor = self.start_approval_gateway([EXECUTE_REQUEST], approval_timeout=0)
        task = self.client.send("codex.subagent", "job")
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertIsNone(executor.approver_seen[-1])
        self.assertIn("answers [False]", final["artifacts"][0]["parts"][0]["text"])
        self.assertEqual(self.pending(), [])

    def test_invalid_approval_timeouts_are_refused(self):
        for value in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=str(value)):
                Gateway(self.root, self.home, registry=self.registry, executor=self.executor,
                        approval_timeout=value)

    def test_serve_flag_sets_the_approval_timeout(self):
        self.assertEqual(gw_mod.build_parser().parse_args(["serve"]).approval_timeout, 300.0)
        self.assertEqual(gw_mod.build_parser().parse_args(["serve", "--approval-timeout", "0"]).approval_timeout, 0.0)
        out = io.StringIO()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            code = gw_mod.main(["serve", "--root", str(self.root), "--home", str(self.home),
                                "--approval-timeout", "-5"], out=out)
        self.assertEqual(code, 2)
        self.assertIn("approval_timeout", err.getvalue())

    def test_blocking_send_returns_on_input_required(self):
        self.start_approval_gateway([EXECUTE_REQUEST])
        task = self.client.send("codex.subagent", "job", blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_INPUT_REQUIRED)
        (item,) = self.pending()
        self.decide(item["id"], "allow")
        self.assertEqual(self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)["status"]["state"],
                         proto.TASK_STATE_COMPLETED)

    def test_stream_stays_open_through_input_required_until_terminal(self):
        self.start_approval_gateway([EXECUTE_REQUEST])
        task = self.client.send("codex.subagent", "job")
        self.wait_pending(1)
        rec = self.gw._tasks[task["id"]]
        states: list[str] = []

        def collect() -> None:
            for event in self.gw.iter_events(rec):
                if "statusUpdate" in event:
                    states.append(event["statusUpdate"]["status"]["state"])

        reader = threading.Thread(target=collect, daemon=True)
        reader.start()
        self.assertTrue(wait_for(lambda: proto.TASK_STATE_INPUT_REQUIRED in states))
        self.assertTrue(reader.is_alive(), "the stream ended while the task waited for approval")
        self.decide(self.pending()[0]["id"], "allow")
        reader.join(20)
        self.assertFalse(reader.is_alive())
        self.assertEqual(states[-1], proto.TASK_STATE_COMPLETED)
        self.assertIn(proto.TASK_STATE_WORKING, states[states.index(proto.TASK_STATE_INPUT_REQUIRED):])

    def test_decisions_are_logged_with_agent_kind_title_and_outcome(self):
        with mock.patch.object(Gateway, "_log", autospec=True) as log:
            self.start_approval_gateway([EXECUTE_REQUEST])
            self.client.send("codex.subagent", "job")
            (item,) = self.wait_pending(1)
            self.assertEqual(self.decide(item["id"], "deny")[0], 200)
        texts = [c.args[1] for c in log.call_args_list]
        matching = [t for t in texts if t.startswith("a2a approval deny")]
        self.assertTrue(matching, texts)
        self.assertIn("agent codex.subagent", matching[0])
        self.assertIn("kind execute", matching[0])
        self.assertIn("title run tests", matching[0])


class FakeAgentRegistry(FakeRegistry):
    """A verified codex role on model m1, the only model the fake ACP agent offers."""

    def __init__(self):
        super().__init__()
        self.rows = [{"platform": "codex", "role": "subagent", "model": "m1", "effort": None,
                      "status": "verified"}]


class GatewayApprovalAgentTests(GatewayTestCase):
    """End to end: gateway -> agent_runner.run_task -> ACP policy -> the fake ACP agent process."""

    def setUp(self):
        super().setUp()
        self.registry = FakeAgentRegistry()
        patcher = mock.patch.dict(acp_client.AGENT_COMMANDS, {"codex": fake_agent_argv()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_agent_gateway(self, **options):
        # executor=None: the gateway's default executor, i.e. agent_runner.run_task over the fake ACP agent
        opts = {"registry": self.registry, "executor": None, "task_timeout": 30.0, "timeout_grace": 5.0}
        opts.update(options)
        self.start(**opts)

    def perm_goal(self, **spec) -> str:
        return "PERMREQ " + json.dumps(spec)

    def wait_pending(self, count: int) -> list[dict]:
        found: list = []

        def ready() -> bool:
            found[:] = self.gw.list_approvals()["approvals"]
            return len(found) == count

        self.assertTrue(wait_for(ready, 30), f"never {count} pending approvals")
        return found

    def test_approve_lets_the_agent_run_the_command(self):
        self.start_agent_gateway(approval_timeout=20.0)
        task = self.client.send("codex.subagent", self.perm_goal(kind="execute", title="python3 -m unittest"))
        (item,) = self.wait_pending(1)
        self.assertEqual(item["command"], "python3 -m unittest")
        self.assertEqual(self.gw.decide_approval(item["id"], "allow")["status"], "resolved")
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertIn('"optionId": "allow-once"', final["artifacts"][0]["parts"][0]["text"])

    def test_deny_fails_the_task_with_the_permission_message(self):
        self.start_agent_gateway(approval_timeout=20.0)
        task = self.client.send("codex.subagent", self.perm_goal(kind="execute", title="python3 -m unittest"))
        (item,) = self.wait_pending(1)
        self.gw.decide_approval(item["id"], "deny")
        final = self.wait_state(task["id"], proto.TASK_STATE_FAILED)
        self.assertIn("agent was denied permission for: execute (python3 -m unittest)",
                      final["status"]["message"]["parts"][0]["text"])

    def test_timeout_fails_the_task_and_says_the_approval_timed_out(self):
        self.start_agent_gateway(approval_timeout=0.5)
        task = self.client.send("codex.subagent", self.perm_goal(kind="execute", title="python3 -m unittest"))
        final = self.wait_state(task["id"], proto.TASK_STATE_FAILED, timeout=30)
        text = final["status"]["message"]["parts"][0]["text"]
        self.assertIn("approval timed out for execute: python3 -m unittest", text)
        self.assertIn("agent was denied permission", text)

    def test_cancel_while_pending_releases_the_thread_and_the_process(self):
        before = {t for t in threading.enumerate() if t.name.startswith("acp-handler")}
        self.start_agent_gateway(approval_timeout=60.0)
        task = self.client.send("codex.subagent", self.perm_goal(kind="execute", title="sleep 99"))
        self.wait_pending(1)
        self.client.cancel("codex.subagent", task["id"])
        self.assertTrue(wait_for(lambda: not self.gw._running, 30), "run_task did not return after cancel")
        self.assertEqual(self.task_state(task["id"]), proto.TASK_STATE_CANCELED)
        busy = []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            busy = [t for t in threading.enumerate()
                    if t.name.startswith("acp-handler") and t.is_alive() and t not in before]
            if not busy:
                break
            time.sleep(0.05)
        self.assertEqual(busy, [], "an ACP worker thread stayed blocked on the approval")


class E2ELineParserTests(unittest.TestCase):
    def test_last_matching_line_wins_and_markup_is_ignored(self):
        self.assertEqual(gw_mod.parse_e2e_line("E2E: failed - old\nwork\nE2E: passed"), ("passed", ""))
        self.assertEqual(gw_mod.parse_e2e_line("E2E: passed\nthanks for reading"), ("passed", ""))
        self.assertEqual(gw_mod.parse_e2e_line("**E2E: passed**"), ("passed", ""))
        self.assertEqual(gw_mod.parse_e2e_line("  `E2E: failed - login 500`  "), ("failed", "login 500"))
        self.assertEqual(gw_mod.parse_e2e_line("- E2E : PASSED"), ("passed", ""))
        self.assertEqual(gw_mod.parse_e2e_line("> E2E: Not  Run - no browser"), ("not_run", "no browser"))

    def test_dash_variants_and_missing_reason(self):
        self.assertEqual(gw_mod.parse_e2e_line("E2E: failed \u2013 en dash"), ("failed", "en dash"))
        self.assertEqual(gw_mod.parse_e2e_line("E2E: failed \u2014 em dash"), ("failed", "em dash"))
        self.assertEqual(gw_mod.parse_e2e_line("E2E: failed"), ("failed", "no reason given"))
        self.assertEqual(gw_mod.parse_e2e_line("E2E: not run."), ("not_run", "no reason given"))

    def test_no_line_and_look_alikes_are_none(self):
        self.assertIsNone(gw_mod.parse_e2e_line(""))
        self.assertIsNone(gw_mod.parse_e2e_line("all tests passed"))
        self.assertIsNone(gw_mod.parse_e2e_line("E2E: passedish"))
        self.assertIsNone(gw_mod.parse_e2e_line("E2E: maybe"))

    def test_detail_is_bounded_to_one_short_line(self):
        status, detail = gw_mod.parse_e2e_line("E2E: failed - " + "x" * 900)
        self.assertEqual(status, "failed")
        self.assertLessEqual(len(detail), gw_mod.E2E_DETAIL_LIMIT)
        self.assertTrue(detail.endswith("..."))

    def test_verdict_for_none_scenario_and_scenario(self):
        self.assertEqual(gw_mod.e2e_verdict("", "none: no UI here"),
                         {"status": "not_required", "detail": "no UI here"})
        self.assertEqual(gw_mod.e2e_verdict("E2E: not run - no browser", "none: no UI here"),
                         {"status": "not_required", "detail": "no UI here"})
        self.assertEqual(gw_mod.e2e_verdict("E2E: failed - boom", "none: no UI here"),
                         {"status": "failed", "detail": "boom"})
        self.assertEqual(gw_mod.e2e_verdict("", "Click login"),
                         {"status": "not_reported", "detail": "the reply has no E2E line"})
        self.assertEqual(gw_mod.e2e_verdict("E2E: not run - no browser", "Click login"),
                         {"status": "not_run", "detail": "no browser"})
        self.assertEqual(gw_mod.e2e_verdict("E2E: passed", None), {"status": "passed", "detail": ""})


class GatewayE2ETests(GatewayTestCase):
    """metadata.docs / tests / acceptance / e2e reach the card; the E2E line decides the vault status."""

    def setUp(self):
        super().setUp()
        (self.root / "docs").mkdir()
        (self.root / "docs" / "notes.md").write_text("# notes\n", encoding="utf-8")

    def orchestrator_row(self) -> None:
        self.registry.rows.append({"platform": "codex", "role": "orchestrator", "model": "codex-o1",
                                   "effort": None, "status": "verified"})

    def send_subagent(self, reply: str, e2e: str | None = "Log in as a user", **metadata) -> dict:
        self.start()
        self.executor.next_result = {**passing_reply("x"), "text": reply}
        meta = {"docs": ["docs/notes.md"], "tests": ["python3 -m unittest"], "acceptance": ["Login works"]}
        meta.update(metadata)
        if e2e is not None:
            meta["e2e"] = e2e
        return self.client.send("codex.subagent", "fix login", metadata=meta, blocking=True)

    def vault_status(self, task: dict) -> str:
        return vault.get_note(self.root, task["metadata"]["vaultTaskId"])["meta"]["status"]

    def test_card_and_prompt_carry_docs_tests_acceptance_and_e2e(self):
        task = self.send_subagent("done\nE2E: passed")
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        prompt = self.executor.calls[-1]["prompt"]
        self.assertIn("## Read first\n- docs/notes.md", prompt)
        self.assertIn("## Tests\n- python3 -m unittest", prompt)
        self.assertIn("## E2E test\nLog in as a user", prompt)
        self.assertIn("Login works", prompt)
        self.assertIn("## Worker rules", prompt)
        self.assertTrue(prompt.rstrip().endswith("E2E: not run - <reason>"))
        note = vault.get_note(self.root, task["metadata"]["vaultTaskId"])
        self.assertIn("## Docs\n\n- docs/notes.md", note["body"])
        self.assertIn("## E2E\n\nLog in as a user", note["body"])
        self.assertEqual(task["metadata"]["e2e"], {"status": "passed", "detail": ""})
        self.assertEqual(self.vault_status(task), "done")

    def test_each_reply_status_sets_state_metadata_and_vault_status(self):
        cases = [
            ("done\nE2E: passed", "passed", "", "done"),
            ("done\n**E2E: passed**", "passed", "", "done"),
            ("done\nE2E: failed - login returns 500", "failed", "login returns 500", "blocked"),
            ("done\n`E2E: failed \u2014 em dash`", "failed", "em dash", "blocked"),
            ("done\nE2E: not run \u2013 no browser here", "not_run", "no browser here", "blocked"),
            ("done, no check run", "not_reported", "the reply has no E2E line", "blocked"),
        ]
        self.start()
        for reply, status, detail, vault_status in cases:
            with self.subTest(reply=reply):
                self.executor.next_result = {**passing_reply("x"), "text": reply}
                task = self.client.send("codex.subagent", "fix login",
                                        metadata={"e2e": "Log in as a user"}, blocking=True)
                self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
                self.assertEqual(task["metadata"]["e2e"], {"status": status, "detail": detail})
                self.assertEqual(self.vault_status(task), vault_status)
                message = task["status"].get("message", {}).get("parts", [{}])[0].get("text", "")
                if vault_status == "blocked":
                    self.assertTrue(message.startswith("WARNING: E2E "), message)
                    self.assertIn(status.replace("_", " "), message)
                    note = vault.get_note(self.root, task["metadata"]["vaultTaskId"])["body"]
                    self.assertIn(f"**blocked:** E2E {status.replace('_', ' ')}: {detail}", note)
                else:
                    self.assertNotIn("WARNING", message)

    def test_blocked_card_summary_begins_with_the_e2e_problem(self):
        self.start()
        self.executor.next_result = {**passing_reply("x"), "text": "done\nE2E: failed - boom"}
        task = self.client.send("codex.subagent", "fix login", metadata={"e2e": "Log in"}, blocking=True)
        body = vault.get_note(self.root, task["metadata"]["vaultTaskId"])["body"]
        self.assertIn("**blocked:** E2E failed: boom. Reply: done E2E: failed - boom", body)

    def test_none_scenario_is_not_required_and_done_without_a_line(self):
        self.start()
        self.executor.next_result = {**passing_reply("x"), "text": "pure refactor, nothing to run"}
        task = self.client.send("codex.subagent", "rename a helper",
                                metadata={"e2e": "none: refactor with no user-visible change"}, blocking=True)
        self.assertEqual(task["metadata"]["e2e"], {"status": "not_required",
                                                   "detail": "refactor with no user-visible change"})
        self.assertEqual(self.vault_status(task), "done")
        self.assertNotIn("WARNING", str(task["status"].get("message", "")))
        prompt = self.executor.calls[-1]["prompt"]
        self.assertIn("Not required: refactor with no user-visible change", prompt)
        self.assertNotIn("Exercise the changed behaviour", prompt)

    def test_none_scenario_with_a_failed_check_is_blocked(self):
        self.start()
        self.executor.next_result = {**passing_reply("x"), "text": "E2E: failed - crash on start"}
        task = self.client.send("codex.subagent", "rename a helper",
                                metadata={"e2e": "none: refactor"}, blocking=True)
        self.assertEqual(task["metadata"]["e2e"]["status"], "failed")
        self.assertEqual(self.vault_status(task), "blocked")

    def test_subagent_without_e2e_gets_the_default_scenario(self):
        self.start()
        self.executor.next_result = passing_reply("ok")
        task = self.client.send("codex.subagent", "small fix", blocking=True)
        self.assertIn("Exercise the changed behaviour end to end as a user would", self.executor.calls[-1]["prompt"])
        self.assertEqual(task["metadata"]["e2e"]["status"], "passed")  # the reply's own line decides
        self.assertEqual(self.vault_status(task), "done")

    def test_orchestrator_tasks_keep_todays_behaviour(self):
        self.orchestrator_row()
        self.start()
        self.executor.next_result = {**passing_reply("plan ready"), "text": "plan ready"}
        task = self.client.send("codex.orchestrator", "plan the release", metadata={"e2e": "Run the plan"},
                                blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertNotIn("e2e", task["metadata"])
        self.assertEqual(self.vault_status(task), "done")
        prompt = self.executor.calls[-1]["prompt"]
        self.assertIn("## E2E test\nRun the plan", prompt)
        self.assertNotIn("## Worker rules", prompt)

    def test_invalid_metadata_is_invalid_params_and_creates_nothing(self):
        self.start()
        bad = [
            {"docs": "docs/notes.md"},  # a string is not a list
            {"docs": [7]},
            {"docs": ["/etc/passwd.md"]},
            {"docs": ["../outside.md"]},
            {"docs": ["docs/missing.md"]},
            {"docs": ["docs/notes.txt"]},
            {"tests": [None]},
            {"acceptance": "one"},
            {"e2e": 5},
            {"e2e": "none"},
            {"e2e": "none:  "},
            {"docs": ["ADR-9999"]},
        ]
        for metadata in bad:
            with self.subTest(metadata=metadata):
                with self.assertRaises(A2AError) as ctx:
                    self.client.send("codex.subagent", "fix", metadata=metadata)
                self.assertEqual(ctx.exception.code, -32602)
        listed = self.client._rpc("codex.subagent", "ListTasks", {})
        self.assertEqual(listed["totalSize"], 0)
        self.assertEqual(vault.list_notes(self.root, kind="task"), [])

    def test_a_doc_path_that_escapes_through_a_symlink_is_refused(self):
        outside = self.home.parent / "outside-notes.md"  # inside the test's temp dir, outside the project
        outside.write_text("secret\n", encoding="utf-8")
        try:
            (self.root / "docs" / "link.md").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.start()
        with self.assertRaises(A2AError) as ctx:
            self.client.send("codex.subagent", "fix", metadata={"docs": ["docs/link.md"]})
        self.assertEqual(ctx.exception.code, -32602)

    def test_warning_goes_to_status_message_for_a_failed_check(self):
        self.start()
        self.executor.next_result = {**passing_reply("x"), "text": "E2E: failed - nope"}
        task = self.client.send("codex.subagent", "fix", metadata={"e2e": "Log in"}, blocking=True)
        self.assertEqual(task["status"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertIn("nope", task["status"]["message"]["parts"][0]["text"])


def fake_agent_argv() -> list[str]:
    return [sys.executable, str(ROOT / "tests" / "fake_acp_agent.py")]


if __name__ == "__main__":
    unittest.main()
