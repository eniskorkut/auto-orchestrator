"""Offline tests for the A2A gateway and protocol client (temp root/home, fake registry, fake executor).

No real CLI or model runs here: every Gateway gets an injected registry and executor.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tools import a2a_gateway as gw_mod
from tools import a2a_protocol as proto
from tools import vault
from tools.a2a_gateway import Gateway
from tools.a2a_protocol import A2AClient, A2AError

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
        if self.executor.gate is not None:
            self.executor.gate.set()
        if self.gw is not None:
            self.gw.stop()
        self._tmp.cleanup()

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
        task = self.client.send("codex.subagent", "fix the parser", metadata={"files": ["src/parse.py"]})
        self.assertIn(task["status"]["state"], (proto.TASK_STATE_SUBMITTED, proto.TASK_STATE_WORKING,
                                                proto.TASK_STATE_COMPLETED))
        final = self.wait_state(task["id"], proto.TASK_STATE_COMPLETED)
        self.assertEqual(final["artifacts"][0]["parts"][0]["text"], "fake result for codex.subagent")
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


if __name__ == "__main__":
    unittest.main()
