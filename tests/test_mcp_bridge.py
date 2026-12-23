"""Offline tests for tools/mcp_bridge.py.

Protocol tests spawn the real stdio server. Gateway-backed tests run a real in-process
Gateway with a fake registry and executor. Registration tests always inject a fake runner and
use temp directories, so no real CLI or user config is touched and no model is called.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tools import a2a_protocol as proto
from tools import mcp_bridge as mb
from tools import vault
from tools.a2a_gateway import Gateway

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "tools" / "mcp_bridge.py"
PY = "/usr/bin/python3.11"
EXPECTED_TOOLS = {"list_agents", "delegate", "task_status", "cancel_task", "vault_search",
                  "vault_note", "inbox_add", "models_status", "code_grep", "code_graph"}
GATEWAY_HINT = "start: python tools/a2a_gateway.py serve --root"
E2E = "Open the app and use the changed screen as a user would"  # delegate to a subagent needs one

ROWS = [
    {"platform": "codex", "role": "subagent", "model": "codex-m1", "effort": "low", "status": "verified"},
    {"platform": "claude", "role": "subagent", "model": None, "effort": None, "status": "not set"},
]


class FakeRegistry:
    def __init__(self):
        self.rows = [dict(r) for r in ROWS]

    def status_rows(self):
        return [dict(r) for r in self.rows]

    def resolve(self, platform, role, root=None):
        for row in self.rows:
            if row["platform"] == platform and row["role"] == role and row["status"] == "verified":
                return {"model": row["model"], "effort": row["effort"], "status": "verified"}
        raise ValueError(f"platform not verified ({platform}.{role})")

    def resolve_override(self, platform, model, effort=None):
        return {"model": model, "effort": effort, "status": "verified"}


class FakeExecutor:
    def __init__(self):
        self.calls: list[dict] = []
        self.gate: threading.Event | None = None
        self._lock = threading.Lock()

    def __call__(self, platform, role, prompt, root, **kwargs):
        with self._lock:
            self.calls.append({"platform": platform, "role": role, "prompt": prompt, **kwargs})
        if self.gate is not None:
            self.gate.wait(10)
        return {"platform": platform, "role": role, "model": kwargs.get("model") or "codex-m1",
                "effort": kwargs.get("effort"), "transport": "fake", "session_id": None,
                "stop_reason": "end_turn", "text": f"fake result for {platform}.{role}",
                "usage": None, "exit_code": 0, "error": None, "warnings": []}


class FakeClock:
    """Injected clock: sleep advances time instantly (plus a tiny real pause for threads)."""

    def __init__(self):
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
        time.sleep(0.01)


# Generous deadline for CI: Windows runners are slow at file I/O and subprocess start-up.
def wait_until(predicate, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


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


# ----- stdio protocol (real subprocess) -----------------------------------------------------

class ProtocolSubprocessTests(unittest.TestCase):
    def run_server(self, messages: list) -> list[dict]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            home = Path(tmp) / "home"
            home.mkdir()
            payload = "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages)
            env = dict(os.environ)
            env.pop("AO_A2A_DEPTH", None)
            env["AO_PLATFORM"] = "codex"
            proc = subprocess.run(
                [sys.executable, str(MODULE), "serve", "--root", str(root), "--home", str(home)],
                input=payload.encode("utf-8"), capture_output=True, timeout=60, env=env, cwd=str(REPO))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        lines = proc.stdout.decode("utf-8").splitlines()
        for line in lines:
            json.loads(line)  # stdout must carry protocol JSON only
        return [json.loads(line) for line in lines if line.strip()]

    @staticmethod
    def init(version: str = "2025-11-25", req_id: int = 1) -> dict:
        return {"jsonrpc": "2.0", "id": req_id, "method": "initialize",
                "params": {"protocolVersion": version, "capabilities": {},
                           "clientInfo": {"name": "test", "version": "0"}}}

    def test_initialize_echoes_supported_and_falls_back_for_unknown(self):
        replies = self.run_server([self.init("2025-06-18", 1), self.init("1999-01-01", 2)])
        by_id = {r["id"]: r for r in replies}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(by_id[2]["result"]["protocolVersion"], mb.PROTOCOL_LATEST)
        result = by_id[1]["result"]
        self.assertIn("tools", result["capabilities"])
        self.assertEqual(result["serverInfo"]["name"], "auto-orchestrator")
        self.assertIsInstance(result["serverInfo"]["version"], str)

    def test_initialized_notification_is_not_answered(self):
        replies = self.run_server([
            self.init(),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ])
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[1]["result"], {})

    def test_tools_list_exposes_all_tools_with_valid_schemas(self):
        replies = self.run_server([self.init(), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
        tools = replies[1]["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, EXPECTED_TOOLS)
        allowed_types = {"object", "string", "integer", "boolean", "array"}
        for tool in tools:
            self.assertIsInstance(tool["description"], str)
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIsInstance(schema["properties"], dict)
            self.assertTrue(set(schema.get("required", [])) <= set(schema["properties"]), tool["name"])
            for prop in schema["properties"].values():
                self.assertIn(prop["type"], allowed_types, tool["name"])
                if "pattern" in prop:
                    re.compile(prop["pattern"])

    def test_unknown_method_returns_method_not_found(self):
        replies = self.run_server([self.init(), {"jsonrpc": "2.0", "id": 2, "method": "resources/nope"}])
        self.assertEqual(replies[1]["error"]["code"], -32601)

    def test_malformed_json_gets_parse_error_and_server_continues(self):
        replies = self.run_server(["{not json", {"jsonrpc": "2.0", "id": 3, "method": "ping"}])
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertIsNone(replies[0]["id"])
        self.assertEqual(replies[1]["id"], 3)

    def test_unknown_tool_is_protocol_error(self):
        replies = self.run_server([self.init(), {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                 "params": {"name": "rm_everything", "arguments": {}}}])
        self.assertEqual(replies[1]["error"]["code"], -32602)
        self.assertIn("Unknown tool", replies[1]["error"]["message"])

    def test_tool_failure_is_result_with_is_error(self):
        replies = self.run_server([self.init(), {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                 "params": {"name": "delegate", "arguments": {"to": "codex.subagent"}}}])
        self.assertNotIn("error", replies[1])
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertIn("goal is required", text_of(replies[1]["result"]))


# ----- in-process bridge without a gateway ---------------------------------------------------

class BridgeWithoutGatewayTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "home"
        self.home.mkdir()
        self.bridge = mb.Bridge(self.root, self.home, env={"AO_PLATFORM": "codex"})

    def tearDown(self):
        self._tmp.cleanup()

    def call(self, name, **arguments):
        return self.bridge.call_tool(name, arguments)

    def test_gateway_backed_tools_report_start_hint_when_down(self):
        cases = [("list_agents", {}), ("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "x"}),
                 ("task_status", {"to": "codex.subagent", "task_id": "t1"}),
                 ("cancel_task", {"to": "codex.subagent", "task_id": "t1"})]
        for name, arguments in cases:
            result = self.bridge.call_tool(name, arguments)
            self.assertTrue(result["isError"], name)
            self.assertIn(GATEWAY_HINT, text_of(result), name)

    def test_delegate_validation_errors(self):
        bad = [
            {"to": "codex", "goal": "x"},
            {"to": "codex.subagent", "e2e": E2E, "goal": "   "},
            {"to": "codex.subagent", "e2e": E2E, "goal": "x", "wait_seconds": 601},
            {"to": "codex.subagent", "e2e": E2E, "goal": "x", "wait": "yes"},
            {"to": "codex.subagent", "e2e": E2E, "goal": "x", "files": ["a"] * 51},
            {"to": "codex.subagent", "e2e": E2E, "goal": "x", "wait_seconds": True},
        ]
        for arguments in bad:
            result = self.bridge.call_tool("delegate", arguments)
            self.assertTrue(result["isError"], arguments)
            self.assertNotIn(GATEWAY_HINT, text_of(result), arguments)

    def test_invalid_depth_env_is_a_tool_error(self):
        bridge = mb.Bridge(self.root, self.home, env={"AO_A2A_DEPTH": "deep"})
        result = bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "x"})
        self.assertTrue(result["isError"])
        self.assertIn("AO_A2A_DEPTH", text_of(result))

    def test_models_status_renders_table_from_temp_home(self):
        result = self.call("models_status")
        self.assertFalse(result["isError"])
        self.assertIn("PLATFORM", text_of(result))
        self.assertIn("codex", text_of(result))

    def test_vault_tools_round_trip_on_temp_vault(self):
        vault.init_vault(self.root, project_name="mcp-test")
        vault.write_note(self.root, "decision", "Gateway binds loopback",
                         "The A2A gateway binds 127.0.0.1 only.", status="accepted")
        search = self.call("vault_search", query="loopback", kind="decision", limit=3)
        self.assertFalse(search["isError"])
        hit_id = text_of(search).split()[0]
        note = self.call("vault_note", id=hit_id)
        self.assertFalse(note["isError"])
        self.assertIn("binds 127.0.0.1 only", text_of(note))
        self.assertIn("Gateway binds loopback", text_of(note))

        self.assertEqual(text_of(self.call("vault_search", query="zzqqxx")), "no matches")
        self.assertTrue(self.call("vault_note", id="DEC-999999")["isError"])
        self.assertTrue(self.call("vault_search", query="x", kind="inbox")["isError"])

        self.bridge.env["AO_AGENT"] = "tester"
        added = self.call("inbox_add", title="Idea", body="Try caching the root card.",
                          proposed_kind="note")
        self.assertFalse(added["isError"])
        self.assertTrue(text_of(added).startswith("inbox: "))
        self.assertGreaterEqual(len(vault.inbox_list(self.root)), 1)


# ----- gateway-backed tools (real in-process Gateway) ----------------------------------------

class GatewayBackedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "home"
        self.home.mkdir()
        self.registry = FakeRegistry()
        self.executor = FakeExecutor()
        self.clock = FakeClock()
        self.gw = Gateway(self.root, self.home, executor=self.executor, registry=self.registry,
                          task_timeout=5.0, timeout_grace=0.5, max_depth=2)
        self.gw.start()
        self.client = proto.A2AClient(self.gw.url, self.gw.token, timeout=10)
        self.bridge = self.make_bridge(depth="1")

    def tearDown(self):
        if self.executor.gate is not None:
            self.executor.gate.set()
        self.gw.stop()
        join_gateway_threads()
        self._tmp.cleanup()

    def make_bridge(self, depth: str | None = None, *, real_time: bool = False) -> mb.Bridge:
        """``real_time`` uses the wall clock: a fake clock expires a wait_seconds budget after a
        dozen instant polls, so a slow gateway (Windows CI) would be reported unfinished."""
        env = {"AO_PLATFORM": "claude"}
        if depth is not None:
            env["AO_A2A_DEPTH"] = depth
        clock = {} if real_time else {"now": self.clock.now, "sleep": self.clock.sleep}
        return mb.Bridge(self.root, self.home, env=env, **clock)

    def wait_done(self, task_id: str, agent: str = "codex.subagent") -> dict:
        found: dict = {}

        def done() -> bool:
            found["task"] = self.client.get_task(agent, task_id)
            return proto.is_terminal(found["task"]["status"]["state"])

        self.assertTrue(wait_until(done), "task did not finish")
        return found["task"]

    def test_list_agents_shows_only_verified(self):
        result = self.bridge.call_tool("list_agents", {})
        self.assertFalse(result["isError"])
        text = text_of(result)
        self.assertIn("codex.subagent model=codex-m1 effort=low", text)
        self.assertNotIn("claude.subagent", text)

    def test_delegate_without_wait_returns_task_and_propagates_depth(self):
        result = self.bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "say hi",
                                                    "files": ["a.py"]})
        self.assertFalse(result["isError"])
        task_id = result["_meta"]["auto-orchestrator/data"]["taskId"]
        self.assertTrue(text_of(result).startswith(f"task {task_id} "))
        task = self.wait_done(task_id)
        self.assertEqual(task["metadata"]["depth"], 1)
        self.assertEqual(task["metadata"]["platform"], "codex")

    def test_delegate_wait_returns_final_text_and_state(self):
        bridge = self.make_bridge(depth="1", real_time=True)
        result = bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "say hi",
                                               "wait": True, "wait_seconds": 60})
        self.assertFalse(result["isError"])
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["state"], "TASK_STATE_COMPLETED")
        self.assertTrue(result["_meta"]["auto-orchestrator/data"]["finished"])
        self.assertIn("fake result for codex.subagent", text_of(result))

    def test_delegate_passes_model_and_effort_to_executor(self):
        bridge = self.make_bridge(depth="1", real_time=True)
        result = bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "x",
                                               "wait": True, "model": "codex-x", "effort": "high"})
        self.assertFalse(result["isError"])
        self.assertEqual(self.executor.calls[-1]["model"], "codex-x")
        self.assertEqual(self.executor.calls[-1]["effort"], "high")

    def test_wait_timeout_polls_with_capped_backoff_and_reports_unfinished(self):
        self.executor.gate = threading.Event()
        result = self.bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "slow",
                                                    "wait": True, "wait_seconds": 3})
        self.assertFalse(result["isError"])
        self.assertIn("not finished after 3s", text_of(result))
        self.assertFalse(result["_meta"]["auto-orchestrator/data"]["finished"])
        self.assertEqual(self.clock.sleeps, [0.5, 1.0, 1.5])
        self.executor.gate.set()

    def test_task_status_reports_state_and_result(self):
        task_id = self.bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "x"})[
            "_meta"]["auto-orchestrator/data"]["taskId"]
        self.wait_done(task_id)
        result = self.bridge.call_tool("task_status", {"to": "codex.subagent", "task_id": task_id})
        self.assertFalse(result["isError"])
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["state"], "TASK_STATE_COMPLETED")
        self.assertIn("fake result for codex.subagent", text_of(result))

    def test_cancel_running_task_then_cancel_again_is_error(self):
        self.executor.gate = threading.Event()
        task_id = self.bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "x"})[
            "_meta"]["auto-orchestrator/data"]["taskId"]
        self.assertTrue(wait_until(lambda: len(self.executor.calls) >= 1))
        cancelled = self.bridge.call_tool("cancel_task", {"to": "codex.subagent", "task_id": task_id})
        self.assertFalse(cancelled["isError"])
        self.assertEqual(cancelled["_meta"]["auto-orchestrator/data"]["state"], "TASK_STATE_CANCELED")
        again = self.bridge.call_tool("cancel_task", {"to": "codex.subagent", "task_id": task_id})
        self.assertTrue(again["isError"])
        self.assertIn("-32002", text_of(again))

    def test_unknown_task_and_unpublished_agent_are_tool_errors(self):
        missing = self.bridge.call_tool("task_status", {"to": "codex.subagent", "task_id": "nope"})
        self.assertTrue(missing["isError"])
        self.assertIn("-32001", text_of(missing))
        unpublished = self.bridge.call_tool("delegate", {"to": "claude.subagent", "e2e": E2E, "goal": "x"})
        self.assertTrue(unpublished["isError"])

    def test_depth_above_gateway_limit_is_refused(self):
        bridge = self.make_bridge(depth="3")
        result = bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "x"})
        self.assertTrue(result["isError"])
        self.assertIn("exceeds", text_of(result))


# ----- registration (dry run, fake runner, temp dirs) ----------------------------------------

class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "project"
        self.root.mkdir()
        self.out = io.StringIO()
        self.calls: list[tuple[list[str], str | None]] = []

    def tearDown(self):
        self._tmp.cleanup()

    def runner(self, argv, cwd):
        self.calls.append((list(argv), cwd))
        return 0, ""

    def cmd(self) -> list[str]:
        return [PY, str(mb.SCRIPT_PATH), "serve", "--root", str(self.root)]

    def entry(self, plat: str) -> dict:
        return {"command": PY, "args": [mb.SCRIPT_PATH.as_posix(), "serve", "--root", self.root.as_posix()],
                "env": {"AO_PLATFORM": plat}}

    def test_dry_run_all_platforms_exact_output_and_no_writes(self):
        mb.run_registration("register", list(mb.PLATFORMS), self.root, PY, False,
                            out=self.out, which=lambda name: None)
        cmd_text = " ".join(shlex.quote(p) for p in self.cmd())
        expected = [
            "auto-orchestrator MCP register (dry run; nothing written or executed)",
            f"server command: {cmd_text}",
            f"[codex] would run: codex mcp add --env AO_PLATFORM=codex auto-orchestrator -- {cmd_text}",
            f"[opencode] would run: opencode mcp add --env AO_PLATFORM=opencode auto-orchestrator -- "
            f"{cmd_text} (cwd {self.root})",
            f"[antigravity] would run: agy mcp add --env AO_PLATFORM=antigravity auto-orchestrator -- {cmd_text}",
            f"[cursor] would write {self.root / '.cursor' / 'mcp.json'}: mcpServers.auto-orchestrator = "
            f"{json.dumps(self.entry('cursor'), sort_keys=True)}",
            f"[claude] would write {self.root / '.mcp.json'}: mcpServers.auto-orchestrator = "
            f"{json.dumps(self.entry('claude'), sort_keys=True)} (claude CLI not on PATH)",
            "re-run with --apply to execute",
        ]
        self.assertEqual(self.out.getvalue().splitlines(), expected)
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_dry_run_uses_claude_cli_when_on_path(self):
        mb.run_registration("register", ["claude"], self.root, PY, False, out=self.out,
                            which=lambda name: "/opt/bin/claude" if name == "claude" else None)
        cmd_text = " ".join(shlex.quote(p) for p in self.cmd())
        self.assertIn(f"[claude] would run: claude mcp add --transport stdio --scope project "
                      f"auto-orchestrator --env AO_PLATFORM=claude -- {cmd_text} (cwd {self.root})",
                      self.out.getvalue())
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_apply_runs_cli_with_list_args_and_expected_cwd(self):
        rc = mb.run_registration("register", ["codex", "opencode", "antigravity"], self.root, PY, True,
                                 out=self.out, runner=self.runner, which=lambda name: None)
        self.assertEqual(rc, 0)
        self.assertEqual([argv for argv, _ in self.calls], [
            ["codex", "mcp", "add", "--env", "AO_PLATFORM=codex", "auto-orchestrator", "--", *self.cmd()],
            ["opencode", "mcp", "add", "--env", "AO_PLATFORM=opencode", "auto-orchestrator", "--", *self.cmd()],
            ["agy", "mcp", "add", "--env", "AO_PLATFORM=antigravity", "auto-orchestrator", "--", *self.cmd()],
        ])
        self.assertEqual([cwd for _, cwd in self.calls], [None, str(self.root), None])
        self.assertIn("[codex] ok", self.out.getvalue())

    def test_apply_claude_cli_argv_when_on_path(self):
        mb.run_registration("register", ["claude"], self.root, PY, True, out=self.out,
                            runner=self.runner, which=lambda name: "/opt/bin/claude")
        self.assertEqual(self.calls, [(["claude", "mcp", "add", "--transport", "stdio", "--scope", "project",
                                        "auto-orchestrator", "--env", "AO_PLATFORM=claude", "--", *self.cmd()],
                                       str(self.root))])

    def test_apply_failure_reports_stderr_tail_and_exit_1(self):
        def failing(argv, cwd):
            return 1, "error: already exists\nuse --force"

        rc = mb.run_registration("register", ["codex"], self.root, PY, True, out=self.out,
                                 runner=failing, which=lambda name: None)
        self.assertEqual(rc, 1)
        self.assertIn("[codex] failed (exit 1): error: already exists use --force", self.out.getvalue())

    def test_cursor_merge_preserves_other_servers_and_top_level_keys(self):
        path = self.root / ".cursor" / "mcp.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}),
                        encoding="utf-8")
        rc = mb.run_registration("register", ["cursor"], self.root, PY, True, out=self.out,
                                 runner=self.runner)
        self.assertEqual(rc, 0)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["mcpServers"]["other"], {"command": "x"})
        self.assertEqual(data["mcpServers"]["auto-orchestrator"], self.entry("cursor"))
        self.assertEqual(self.calls, [])  # JSON path never runs a command
        self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_invalid_existing_json_is_left_untouched(self):
        path = self.root / ".mcp.json"
        path.write_text("{not json", encoding="utf-8")
        rc = mb.run_registration("register", ["claude"], self.root, PY, True, out=self.out,
                                 runner=self.runner, which=lambda name: None)
        self.assertEqual(rc, 1)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_non_object_json_is_left_untouched(self):
        path = self.root / ".cursor" / "mcp.json"
        path.parent.mkdir(parents=True)
        path.write_text("[]", encoding="utf-8")
        rc = mb.run_registration("register", ["cursor"], self.root, PY, True, out=self.out, runner=self.runner)
        self.assertEqual(rc, 1)
        self.assertEqual(path.read_text(encoding="utf-8"), "[]")

    def test_unregister_json_removes_only_our_key(self):
        path = self.root / ".cursor" / "mcp.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"},
                                                   "auto-orchestrator": self.entry("cursor")}}),
                        encoding="utf-8")
        rc = mb.run_registration("unregister", ["cursor"], self.root, PY, True, out=self.out,
                                 runner=self.runner)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"mcpServers": {"other": {"command": "x"}}})

    def test_unregister_json_without_file_is_a_noop(self):
        rc = mb.run_registration("unregister", ["cursor"], self.root, PY, True, out=self.out,
                                 runner=self.runner)
        self.assertEqual(rc, 0)
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_unregister_cli_argv_and_opencode_manual_step(self):
        rc = mb.run_registration("unregister", ["codex", "antigravity", "opencode", "claude"], self.root, PY,
                                 True, out=self.out, runner=self.runner, which=lambda name: "/opt/bin/claude")
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [
            (["codex", "mcp", "remove", "auto-orchestrator"], None),
            (["agy", "mcp", "remove", "auto-orchestrator"], None),
            (["claude", "mcp", "remove", "auto-orchestrator", "--scope", "project"], str(self.root)),
        ])
        self.assertIn("[opencode] manual:", self.out.getvalue())

    def test_main_dry_run_default_and_missing_root(self):
        rc = mb.main(["register", "--platform", "codex", "--root", str(self.root), "--python", PY],
                     out=self.out, which=lambda name: None)
        self.assertEqual(rc, 0)
        self.assertIn("would run: codex mcp add", self.out.getvalue())
        self.assertEqual(list(self.root.rglob("*")), [])
        missing = self.root / "does-not-exist"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mb.main(["register", "--platform", "all", "--root", str(missing)], out=self.out), 2)


class ApprovalWaitExecutor:
    """Asks the approver for one command, then holds the run until ``proceed`` is set."""

    def __init__(self):
        self.proceed = threading.Event()

    def __call__(self, platform, role, prompt, root, *, approver=None, **kwargs):
        allowed = False
        if approver is not None:
            allowed = approver({"kind": "execute", "title": "run tests", "command": "python3 -m unittest",
                                "command_truncated": False, "paths": [], "reason": "command",
                                "outside_project": False, "diff": []}) is True
        self.proceed.wait(20)
        return {"platform": platform, "role": role, "model": "codex-m1", "effort": None, "transport": "fake",
                "session_id": None, "stop_reason": "end_turn", "text": f"approved={allowed}", "usage": None,
                "exit_code": 0, "error": None, "warnings": []}


class BridgeApprovalTests(unittest.TestCase):
    """delegate(wait) and task_status around a task that waits for a human approval (real clock)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.home = base / "home"
        self.home.mkdir()
        self.executor = ApprovalWaitExecutor()
        self.gw = Gateway(self.root, self.home, executor=self.executor, registry=FakeRegistry(),
                          task_timeout=30.0, timeout_grace=5.0, approval_timeout=30.0)
        self.gw.start()
        self.bridge = mb.Bridge(self.root, self.home, env={"AO_PLATFORM": "claude", "AO_A2A_DEPTH": "1"})

    def tearDown(self):
        self.executor.proceed.set()
        self.gw.stop()
        join_gateway_threads()
        self._tmp.cleanup()

    def pending(self) -> list[dict]:
        return self.gw.list_approvals()["approvals"]

    def test_wait_keeps_going_through_input_required_until_approved(self):
        outcome: dict = {}
        worker = threading.Thread(target=lambda: outcome.update(self.bridge.call_tool(
            "delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "run the suite", "wait": True, "wait_seconds": 20})),
            daemon=True)
        worker.start()
        self.assertTrue(wait_until(lambda: len(self.pending()) == 1), "no approval was requested")
        time.sleep(0.4)  # the INPUT_REQUIRED state must not end the wait
        self.assertTrue(worker.is_alive(), "delegate returned while the task waited for approval")
        self.gw.decide_approval(self.pending()[0]["id"], "allow")
        self.executor.proceed.set()
        worker.join(20)
        self.assertFalse(worker.is_alive())
        self.assertFalse(outcome["isError"])
        self.assertEqual(outcome["_meta"]["auto-orchestrator/data"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertTrue(outcome["_meta"]["auto-orchestrator/data"]["finished"])
        self.assertIn("approved=True", text_of(outcome))

    def test_wait_deadline_while_waiting_says_a_human_must_approve(self):
        result = self.bridge.call_tool("delegate", {"to": "codex.subagent", "e2e": E2E, "goal": "run the suite",
                                                    "wait": True, "wait_seconds": 1})
        self.assertFalse(result["isError"])
        data = result["_meta"]["auto-orchestrator/data"]
        self.assertEqual(data["state"], proto.TASK_STATE_INPUT_REQUIRED)
        self.assertFalse(data["finished"])
        text = text_of(result)
        self.assertIn("waiting for approval: execute (python3 -m unittest)", text)
        self.assertIn("dashboard", text)
        self.assertIn("cannot approve its own request", text)
        status = self.bridge.call_tool("task_status", {"to": "codex.subagent", "task_id": data["taskId"]})
        self.assertEqual(status["_meta"]["auto-orchestrator/data"]["state"], proto.TASK_STATE_INPUT_REQUIRED)
        self.assertIn("dashboard", text_of(status))
        self.gw.decide_approval(self.pending()[0]["id"], "deny")
        self.executor.proceed.set()
        self.assertTrue(wait_until(lambda: proto.is_terminal(
            self.gw._tasks[data["taskId"]]["state"])), "task did not finish after the decision")
        final = self.bridge.call_tool("task_status", {"to": "codex.subagent", "task_id": data["taskId"]})
        self.assertEqual(final["_meta"]["auto-orchestrator/data"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertIn("approved=False", text_of(final))


if __name__ == "__main__":
    unittest.main()
