"""MCP delegate with docs, tests, acceptance and an E2E scenario, end to end.

Validation tests need no gateway. Delegate tests run an in-process Gateway with a recording fake
executor. The end-to-end test starts the real stdio server (``tools/mcp_bridge.py serve``) as a
subprocess that talks to that gateway over HTTP. Root and home are temp dirs, so the user's
``~/.auto-orchestrator`` is never touched and no model runs.
"""
from __future__ import annotations

import json
import os
import re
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
GATEWAY_HINT = "start: python tools/a2a_gateway.py serve --root"
E2E = "Log in as a user and open the dashboard"


class FakeRegistry:
    def __init__(self, extra_rows=()):
        self.rows = [
            {"platform": "codex", "role": "subagent", "model": "codex-m1", "effort": "low", "status": "verified"},
            *extra_rows,
        ]

    def status_rows(self):
        return [dict(row) for row in self.rows]

    def resolve(self, platform, role, root=None):
        for row in self.rows:
            if row["platform"] == platform and row["role"] == role and row["status"] == "verified":
                return {"model": row["model"], "effort": row["effort"], "status": "verified"}
        raise ValueError(f"platform not verified ({platform}.{role})")

    def resolve_override(self, platform, model, effort=None):
        return {"model": model, "effort": effort, "status": "verified"}


class ReplyExecutor:
    """Records each prompt and answers with ``reply``; ``gate`` holds the run until set."""

    def __init__(self):
        self.reply = "done"
        self.calls: list[dict] = []
        self.gate: threading.Event | None = None
        self._lock = threading.Lock()

    def __call__(self, platform, role, prompt, root, **kwargs):
        with self._lock:
            self.calls.append({"platform": platform, "role": role, "prompt": prompt})
        if self.gate is not None:
            self.gate.wait(10)
        return {"platform": platform, "role": role, "model": "codex-m1", "effort": None,
                "transport": "fake", "session_id": None, "stop_reason": "end_turn", "text": self.reply,
                "usage": None, "exit_code": 0, "error": None, "warnings": []}


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def wait_until(predicate, timeout: float = 20.0) -> bool:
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


class DelegateValidationTests(unittest.TestCase):
    """Refusals happen in the bridge, before any gateway call (none is running here)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.bridge = mb.Bridge(self.root, base / "home", env={"AO_PLATFORM": "claude"})

    def delegate(self, **arguments):
        return self.bridge.call_tool("delegate", {"goal": "fix login", **arguments})

    def test_subagent_without_e2e_is_a_tool_error_that_names_both_ways_out(self):
        for to in ("codex.subagent", "claude.subagent"):
            with self.subTest(to=to):
                result = self.delegate(to=to)
                self.assertTrue(result["isError"])
                text = text_of(result)
                self.assertIn("e2e is required", text)
                self.assertIn("describe the end-to-end scenario", text)
                self.assertIn("expected result", text)
                self.assertIn("none: <reason>", text)
                self.assertNotIn(GATEWAY_HINT, text)

    def test_blank_or_whitespace_e2e_counts_as_missing(self):
        for e2e in ("", "   "):
            with self.subTest(e2e=e2e):
                result = self.delegate(to="codex.subagent", e2e=e2e)
                self.assertIn("e2e is required", text_of(result))

    def test_bare_none_is_refused_but_none_with_a_reason_passes_to_the_gateway(self):
        for e2e in ("none", "None:"):
            with self.subTest(e2e=e2e):
                result = self.delegate(to="codex.subagent", e2e=e2e)
                self.assertTrue(result["isError"])
                self.assertIn("needs a reason", text_of(result))
        result = self.delegate(to="codex.subagent", e2e="none: copy change only")
        self.assertTrue(result["isError"])
        self.assertIn(GATEWAY_HINT, text_of(result))  # validation passed; only the gateway is missing

    def test_orchestrator_needs_no_e2e(self):
        result = self.delegate(to="codex.orchestrator")
        self.assertIn(GATEWAY_HINT, text_of(result))

    def test_e2e_is_bounded_and_must_be_a_string(self):
        result = self.delegate(to="codex.subagent", e2e="x" * 601)
        self.assertTrue(result["isError"])
        self.assertIn("e2e is longer than 600 characters", text_of(result))
        result = self.delegate(to="codex.subagent", e2e=["a scenario"])
        self.assertIn("e2e must be a string", text_of(result))

    def test_docs_tests_and_acceptance_are_bounded_like_files(self):
        for key in ("docs", "tests", "acceptance"):
            with self.subTest(key=key):
                result = self.delegate(to="codex.subagent", e2e=E2E, **{key: ["a.md"] * 51})
                self.assertIn(f"{key} has more than 50 items", text_of(result))
                result = self.delegate(to="codex.subagent", e2e=E2E, **{key: "a.md"})
                self.assertIn(f"{key} must be a list of strings", text_of(result))

    def test_schema_describes_the_new_inputs_and_the_rule(self):
        tool = next(t for t in mb.TOOLS if t["name"] == "delegate")
        props = tool["inputSchema"]["properties"]
        for key in ("docs", "acceptance", "tests"):
            self.assertEqual(props[key]["type"], "array")
            self.assertEqual(props[key]["items"]["type"], "string")
        self.assertEqual(props["e2e"]["type"], "string")
        self.assertEqual(props["e2e"]["maxLength"], 600)
        self.assertIn(".subagent", props["e2e"]["description"])
        self.assertIn("none: <reason>", props["e2e"]["description"])
        self.assertIn("Markdown", props["docs"]["description"])
        self.assertIn("exact steps", props["e2e"]["description"])
        self.assertIn("expected result", props["e2e"]["description"])
        self.assertIn("exact steps", tool["description"])
        self.assertIn("expected result", tool["description"])
        self.assertIn("e2e is required", tool["description"])
        self.assertNotIn("e2e", tool["inputSchema"].get("required", []))  # enforced in code, not in JSON schema


class GatewayFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        (self.root / "docs").mkdir()
        (self.root / "docs" / "notes.md").write_text("# Notes\n", encoding="utf-8")
        self.home = base / "home"
        self.home.mkdir()
        self.executor = ReplyExecutor()
        self.gw = Gateway(self.root, self.home, executor=self.executor,
                          registry=FakeRegistry([{"platform": "codex", "role": "orchestrator",
                                                  "model": "codex-o1", "effort": None, "status": "verified"}]),
                          task_timeout=20.0, timeout_grace=1.0)
        self.gw.start()
        self.addCleanup(self.stop_gateway)  # runs before the temp folder is removed (LIFO)
        self.client = proto.A2AClient(self.gw.url, self.gw.token, timeout=10)

    def stop_gateway(self) -> None:
        self.gw.stop()
        join_gateway_threads()

    def bridge(self) -> mb.Bridge:
        return mb.Bridge(self.root, self.home, env={"AO_PLATFORM": "claude"})

    def vault_status(self, task_id: str, agent: str = "codex.subagent") -> str:
        task = self.client.get_task(agent, task_id)
        return vault.get_note(self.root, task["metadata"]["vaultTaskId"])["meta"]["status"]


class DelegateE2ETests(GatewayFixture):
    def delegate(self, **arguments):
        base = {"to": "codex.subagent", "goal": "fix the login page", "e2e": E2E, "wait": True,
                "wait_seconds": 60, "docs": ["docs/notes.md"], "tests": ["python3 -m unittest tests.test_login"],
                "acceptance": ["login returns 200"]}
        base.update(arguments)
        return self.bridge().call_tool("delegate", base)

    def test_everything_is_forwarded_and_a_passing_run_is_done(self):
        self.executor.reply = "fixed\nE2E: passed"
        result = self.delegate()
        self.assertFalse(result["isError"], text_of(result))
        self.assertIn("E2E: passed", text_of(result))
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["e2e"], {"status": "passed", "detail": ""})
        prompt = self.executor.calls[-1]["prompt"]
        self.assertIn("## Read first\n- docs/notes.md\n", prompt)
        self.assertIn("## Tests\n- python3 -m unittest tests.test_login\n", prompt)
        self.assertIn(f"## E2E test\n{E2E}\n", prompt)
        self.assertIn("login returns 200", prompt)
        self.assertEqual(self.vault_status(result["_meta"]["auto-orchestrator/data"]["taskId"]), "done")

    def test_each_reply_status_is_reported_in_text_structure_and_vault(self):
        cases = [
            ("fixed\nE2E: failed - login returns 500", "failed", "login returns 500", "blocked"),
            ("fixed\nE2E: not run - no browser", "not_run", "no browser", "blocked"),
            ("fixed, no check mentioned", "not_reported", "the reply has no E2E line", "blocked"),
            ("fixed\nE2E: passed", "passed", "", "done"),
        ]
        for reply, status, detail, vault_status in cases:
            with self.subTest(status=status):
                self.executor.reply = reply
                result = self.delegate()
                self.assertFalse(result["isError"])
                self.assertEqual(result["_meta"]["auto-orchestrator/data"]["state"], proto.TASK_STATE_COMPLETED)
                self.assertEqual(result["_meta"]["auto-orchestrator/data"]["e2e"], {"status": status, "detail": detail})
                line = f"E2E: {status} - {detail}" if detail else f"E2E: {status}"
                self.assertIn(line, text_of(result))
                self.assertEqual(self.vault_status(result["_meta"]["auto-orchestrator/data"]["taskId"]), vault_status)

    def test_none_scenario_reports_not_required_and_is_done(self):
        self.executor.reply = "renamed the helper"
        result = self.delegate(e2e="none: rename only, no user-visible change", docs=[], tests=[],
                               acceptance=[])
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["e2e"],
                         {"status": "not_required", "detail": "rename only, no user-visible change"})
        self.assertIn("E2E: not_required - rename only, no user-visible change", text_of(result))
        self.assertEqual(self.vault_status(result["_meta"]["auto-orchestrator/data"]["taskId"]), "done")
        self.assertIn("Not required: rename only, no user-visible change", self.executor.calls[-1]["prompt"])

    def test_wait_false_reports_pending_then_task_status_reports_the_verdict(self):
        self.executor.gate = threading.Event()
        self.executor.reply = "fixed\nE2E: passed"
        result = self.delegate(wait=False)
        self.assertFalse(result["isError"])
        self.assertIsNone(result["_meta"]["auto-orchestrator/data"]["e2e"])
        self.assertIn("E2E: pending", text_of(result))
        task_id = result["_meta"]["auto-orchestrator/data"]["taskId"]
        self.executor.gate.set()
        self.assertTrue(wait_until(lambda: proto.is_terminal(
            self.client.get_task("codex.subagent", task_id)["status"]["state"])))
        status = self.bridge().call_tool("task_status", {"to": "codex.subagent", "task_id": task_id})
        self.assertEqual(status["_meta"]["auto-orchestrator/data"]["e2e"], {"status": "passed", "detail": ""})
        self.assertIn("E2E: passed", text_of(status))

    def test_orchestrator_summary_has_no_e2e_line(self):
        self.executor.reply = "plan written"
        result = self.delegate(to="codex.orchestrator", e2e="Run the plan", docs=[], tests=[],
                               acceptance=[])
        self.assertFalse(result["isError"])
        self.assertIsNone(result["_meta"]["auto-orchestrator/data"]["e2e"])
        self.assertNotIn("E2E:", text_of(result))


class PermanentEndToEndTests(GatewayFixture):
    """The real stdio server as a subprocess, a real HTTP gateway, a real card in the vault."""

    def run_stdio(self, arguments: dict) -> dict:
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                        "clientInfo": {"name": "e2e", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "delegate", "arguments": arguments}},
        ]
        env = dict(os.environ)
        env.pop("AO_A2A_DEPTH", None)
        env["AO_PLATFORM"] = "claude"
        proc = subprocess.run(
            [sys.executable, str(MODULE), "serve", "--root", str(self.root), "--home", str(self.home)],
            input="".join(json.dumps(m) + "\n" for m in messages).encode("utf-8"),
            capture_output=True, timeout=120, env=env, cwd=str(REPO))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        replies = {}
        for line in proc.stdout.decode("utf-8").splitlines():
            if line.strip():
                reply = json.loads(line)
                replies[reply.get("id")] = reply
        self.assertIn(2, replies, proc.stderr.decode("utf-8", "replace"))
        return replies[2]["result"]

    def test_real_stdio_delegate_with_docs_and_e2e_reaches_the_card_and_the_vault(self):
        self.executor.reply = "login fixed\nE2E: passed"
        result = self.run_stdio({
            "to": "codex.subagent", "goal": "fix the login page", "e2e": E2E,
            "docs": ["docs/notes.md"], "tests": ["python3 -m unittest tests.test_login"],
            "wait": True, "wait_seconds": 60,
        })
        self.assertFalse(result["isError"], text_of(result))
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["state"], proto.TASK_STATE_COMPLETED)
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["e2e"], {"status": "passed", "detail": ""})
        self.assertIn("E2E: passed", text_of(result))
        self.assertEqual(len(self.executor.calls), 1)
        prompt = self.executor.calls[0]["prompt"]
        self.assertTrue(prompt.startswith("# T-0001 fix the login page\n"), prompt[:80])
        self.assertIn("## Read first\n- docs/notes.md\n", prompt)
        self.assertIn(f"## E2E test\n{E2E}\n", prompt)
        self.assertIn("## Worker rules", prompt)
        self.assertEqual(self.vault_status(result["_meta"]["auto-orchestrator/data"]["taskId"]), "done")
        self.assertEqual(vault.get_note(self.root, "T-0001")["meta"]["status"], "done")

    def test_real_stdio_run_without_an_e2e_line_leaves_the_card_blocked(self):
        self.executor.reply = "login fixed, I did not run the browser test"
        result = self.run_stdio({
            "to": "codex.subagent", "goal": "fix the login page", "e2e": E2E,
            "docs": ["docs/notes.md"], "wait": True, "wait_seconds": 60,
        })
        self.assertFalse(result["isError"], text_of(result))
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["e2e"],
                         {"status": "not_reported", "detail": "the reply has no E2E line"})
        self.assertIn("E2E: not_reported - the reply has no E2E line", text_of(result))
        self.assertEqual(vault.get_note(self.root, "T-0001")["meta"]["status"], "blocked")
        body = vault.get_note(self.root, "T-0001")["body"]
        self.assertIn("**blocked:** E2E not reported: the reply has no E2E line.", body)


class DecisionDocDelegateTests(GatewayFixture):
    """A decision in docs is refused by the gateway unless it is accepted; a refusal starts no task."""

    def setUp(self):
        super().setUp()
        vault.init_vault(self.root, project_name="Demo")

    def delegate(self, **arguments):
        base = {"to": "codex.subagent", "goal": "export the report", "e2e": E2E, "wait": True,
                "wait_seconds": 60}
        base.update(arguments)
        return self.bridge().call_tool("delegate", base)

    def make_decision(self, status: str) -> str:
        path = vault.write_note(self.root, "decision", "Export format", "## Decision\n\nCSV or JSON?",
                                status=status)
        return re.match(r"ADR-\d{4,}", path.name).group(0)

    def test_proposed_decision_is_refused_with_a_readable_error_and_no_task_is_created(self):
        adr = self.make_decision("proposed")
        result = self.delegate(docs=[adr])
        self.assertTrue(result["isError"])
        text = text_of(result)
        self.assertIn(f"decision {adr} is still open (status proposed): ask the user, then accept it "
                      "before delegating", text)
        self.assertNotIn(GATEWAY_HINT, text)
        self.assertEqual(vault.list_notes(self.root, kind="task"), [])
        self.assertEqual(self.executor.calls, [])

    def test_superseded_decision_is_refused_and_names_the_replacement_rule(self):
        adr = self.make_decision("superseded")
        result = self.delegate(docs=[adr])
        self.assertTrue(result["isError"])
        self.assertIn(f"decision {adr} is superseded, not accepted: reference the decision that replaced it",
                      text_of(result))
        self.assertEqual(vault.list_notes(self.root, kind="task"), [])

    def test_accepted_decision_is_delegated_and_the_task_is_done(self):
        adr = self.make_decision("proposed")
        self.assertTrue(self.delegate(docs=[adr])["isError"])
        vault.update_note(self.root, adr, status="accepted")
        self.executor.reply = "exported\nE2E: passed"
        result = self.delegate(docs=[adr])
        self.assertFalse(result["isError"], text_of(result))
        self.assertEqual(result["_meta"]["auto-orchestrator/data"]["e2e"], {"status": "passed", "detail": ""})
        self.assertIn(f"get {adr}", self.executor.calls[-1]["prompt"])
        self.assertEqual(self.vault_status(result["_meta"]["auto-orchestrator/data"]["taskId"]), "done")

    def test_task_id_in_docs_is_allowed_whatever_its_status(self):
        path = vault.write_note(self.root, "task", "Earlier export work", "## Goal\n\nEarlier export.",
                                platform="codex", role="subagent")
        earlier = re.match(r"T-\d{4,}", path.name).group(0)
        self.executor.reply = "exported\nE2E: passed"
        result = self.delegate(docs=[earlier])
        self.assertFalse(result["isError"], text_of(result))
        self.assertIn(f"get {earlier}", self.executor.calls[-1]["prompt"])

    def test_delegate_schema_and_server_instructions_state_the_decision_rule(self):
        tool = next(t for t in mb.TOOLS if t["name"] == "delegate")
        self.assertIn("Decisions must be accepted; an open (proposed) decision is refused.",
                      tool["inputSchema"]["properties"]["docs"]["description"])
        reply = self.bridge().handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        instructions = reply["result"]["instructions"]
        self.assertTrue(instructions.startswith(
            "Before delegating, plan the job and ask the user about every open point, one question at a "
            "time; do not delegate while an important question is open."), instructions)
        self.assertIn("Delegate coding work with delegate()", instructions)


if __name__ == "__main__":
    unittest.main()
