"""Tests for the ACP client and the hybrid agent runner.

Uses tests/fake_acp_agent.py as a real subprocess speaking ACP over stdio. No
real agent binary or prompt is ever contacted. Run from the repo root:
    python3.11 -m unittest tests.test_acp_client -v
"""
from __future__ import annotations

import inspect
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tools import acp_client
from tools.acp_client import (
    ACPClient,
    ACPError,
    ACPTimeoutError,
    APPROVAL_DIFF_LIMIT,
    APPROVAL_DIFF_TEXT_LIMIT,
    APPROVAL_TEXT_LIMIT,
    PERMISSION_MODES,
    acp_command,
    default_permission_policy,
    is_protected_path,
    make_permission_policy,
    resolve_argv,
)
from tools.agent_runner import (
    CODEX_ACP_MODE,
    _default_cli_runner,
    _judge_turn,
    _merge_env,
    cli_command,
    find_user_opencode_config,
    isolated_opencode_env,
    main,
    parse_jsonc,
    resolve_plan,
    run_task,
)

ROOT = Path(__file__).resolve().parents[1]
FAKE = str(ROOT / "tests" / "fake_acp_agent.py")

try:  # the registry module is created separately; tests run without it too
    from tools.model_registry import ModelConfigError as REAL_MODEL_CONFIG_ERROR
except ImportError:
    REAL_MODEL_CONFIG_ERROR = None


def fake_argv(mode: str | None = None) -> list[str]:
    return [sys.executable, FAKE] + ([mode] if mode else [])


class FakeRegistry:
    def __init__(self, model: str = "m1", effort: str | None = "high"):
        self.model = model
        self.effort = effort
        self.calls: list[tuple] = []

    def resolve(self, platform, role, *, root):
        self.calls.append((platform, role))
        return {"model": self.model, "effort": self.effort}


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="acp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def client(self, mode=None, **kwargs):
        client = ACPClient(fake_argv(mode), cwd=self.tmp, request_timeout=10, close_timeout=2, **kwargs)
        self.addCleanup(client.close)
        return client

    def ready_session(self, mode=None, **kwargs):
        client = self.client(mode, **kwargs)
        client.initialize()
        session = client.new_session(cwd=self.tmp)
        return client, session["sessionId"]


class HandshakeTests(TempDirCase):
    def test_initialize_new_and_load_session(self):
        client = self.client()
        init = client.initialize()
        self.assertEqual(init["protocolVersion"], 1)
        self.assertTrue(client.agent_capabilities["loadSession"])
        session = client.new_session(cwd=self.tmp)
        self.assertTrue(session["sessionId"].startswith("sess-"))
        model_option = session["configOptions"][0]
        self.assertEqual(model_option["category"], "model")
        self.assertEqual([o["value"] for o in model_option["options"]], ["m1", "m2"])
        loaded = client.load_session(session["sessionId"], self.tmp)
        self.assertIsInstance(loaded, dict)

    def test_load_session_requires_capability(self):
        client = self.client()
        with self.assertRaises(ACPError):
            client.load_session("sess-1", self.tmp)  # before initialize: no capability advertised

    def test_new_session_requires_absolute_cwd(self):
        client = self.client()
        client.initialize()
        with self.assertRaises(ACPError):
            client.new_session(cwd="relative/dir")

    def test_request_timeout_raises_timeout_error(self):
        client = ACPClient(fake_argv("hang"), cwd=self.tmp, request_timeout=0.3, close_timeout=0.5)
        self.addCleanup(client.close)
        with self.assertRaises(ACPTimeoutError):
            client.initialize()


class SetModelTests(TempDirCase):
    def test_valid_model_is_applied(self):
        client, sid = self.ready_session()
        self.assertTrue(client.set_model(sid, "m2"))
        result = client.set_config(sid, "model", "m1")
        self.assertEqual(result["configOptions"][0]["currentValue"], "m1")

    def test_invalid_model_lists_options(self):
        client, sid = self.ready_session()
        with self.assertRaises(ACPError) as ctx:
            client.set_model(sid, "nope")
        self.assertIn("m1", str(ctx.exception))
        self.assertIn("m2", str(ctx.exception))

    def test_no_model_option_returns_false(self):
        client, sid = self.ready_session(mode="nomodel")
        self.assertFalse(client.set_model(sid, "m1"))


class PromptTests(TempDirCase):
    def test_prompt_aggregates_chunks_usage_and_subagents(self):
        seen: list[str] = []
        client, sid = self.ready_session(on_update=lambda u: seen.append(u["sessionUpdate"]))
        outcome = client.prompt(sid, "hello")
        self.assertEqual(outcome["stopReason"], "end_turn")
        self.assertEqual(outcome["text"], "chunk-1 chunk-2")
        self.assertEqual(outcome["updates"], 4)
        self.assertEqual(outcome["usage"]["used"], 42)
        self.assertEqual([s["subagentId"] for s in outcome["subagents"]], ["sa-1"])
        self.assertEqual(seen, ["agent_message_chunk", "agent_message_chunk", "usage_update", "subagent_update"])

    def test_turn_counters_reset_between_prompts(self):
        client, sid = self.ready_session()
        client.prompt(sid, "one")
        second = client.prompt(sid, "two")
        self.assertEqual(second["updates"], 4)
        self.assertEqual(second["text"], "chunk-1 chunk-2")


class PermissionTests(TempDirCase):
    def test_default_policy_allows_read_and_rejects_edit(self):
        client, sid = self.ready_session()
        read = client.prompt(sid, "PERM_READ")
        edit = client.prompt(sid, "PERM_EDIT")
        self.assertIn('"optionId": "allow-once"', read["text"])
        self.assertIn('"optionId": "reject-once"', edit["text"])
        decisions = [(e["toolKind"], e["optionId"]) for e in client.permission_log]
        self.assertEqual(decisions, [("read", "allow-once"), ("edit", "reject-once")])

    def test_policy_returning_none_cancels(self):
        client, sid = self.ready_session(permission_policy=lambda params: None)
        outcome = client.prompt(sid, "PERM_EDIT")
        self.assertIn('"outcome": "cancelled"', outcome["text"])
        self.assertEqual(client.permission_log[-1]["outcome"], "cancelled")

    def test_policy_choosing_unoffered_option_is_cancelled(self):
        client, sid = self.ready_session(permission_policy=lambda params: "made-up")
        client.prompt(sid, "PERM_READ")
        entry = client.permission_log[-1]
        self.assertEqual(entry["outcome"], "cancelled")
        self.assertIn("did not offer", entry["error"])

    def test_default_policy_function(self):
        options = [
            {"optionId": "a", "kind": "allow_once"},
            {"optionId": "r", "kind": "reject_once"},
        ]
        self.assertEqual(default_permission_policy({"toolCall": {"kind": "read"}, "options": options}), "a")
        self.assertEqual(default_permission_policy({"toolCall": {"kind": "fetch"}, "options": options}), "a")
        self.assertEqual(default_permission_policy({"toolCall": {"kind": "edit"}, "options": options}), "r")
        self.assertEqual(default_permission_policy({"toolCall": {}, "options": options}), "r")
        self.assertIsNone(default_permission_policy({"toolCall": {"kind": "read"}, "options": [options[1]]}))


class FileSystemTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="acp-outside-"))
        self.addCleanup(shutil.rmtree, self.outside, ignore_errors=True)
        with open(os.path.join(self.outside, "secret.txt"), "w", encoding="utf-8") as h:
            h.write("secret")
        with open(os.path.join(self.tmp, "a.txt"), "w", encoding="utf-8", newline="\n") as h:
            h.write("line1\nline2\nline3\n")

    def test_read_inside_cwd_is_allowed(self):
        client, sid = self.ready_session()
        outcome = client.prompt(sid, f"READ {os.path.join(self.tmp, 'a.txt')}")
        self.assertIn("READ:line1\nline2\nline3\n", outcome["text"])

    def test_read_with_line_and_limit(self):
        client, sid = self.ready_session()
        result = client._on_read({"sessionId": sid, "path": os.path.join(self.tmp, "a.txt"), "line": 2, "limit": 1})
        self.assertEqual(result, {"content": "line2\n"})

    def test_traversal_is_rejected(self):
        client, sid = self.ready_session()
        traversal = os.path.join(self.tmp, "..", os.path.basename(self.outside), "secret.txt")
        outcome = client.prompt(sid, f"READ {traversal}")
        self.assertIn("READERR:-32602", outcome["text"])

    def test_symlink_escape_is_rejected(self):
        link = os.path.join(self.tmp, "link.txt")
        try:
            os.symlink(os.path.join(self.outside, "secret.txt"), link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        client, sid = self.ready_session()
        outcome = client.prompt(sid, f"READ {link}")
        self.assertIn("READERR:-32602", outcome["text"])

    def test_write_inside_cwd_is_atomic_lf(self):
        target = os.path.join(self.tmp, "out.txt")
        client, sid = self.ready_session()
        outcome = client.prompt(sid, f"WRITE {target}")
        self.assertIn("WRITEOK", outcome["text"])
        with open(target, "rb") as h:
            self.assertEqual(h.read(), b"written-by-agent")
        leftovers = [n for n in os.listdir(self.tmp) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_write_disabled(self):
        target = os.path.join(self.tmp, "blocked.txt")
        client, sid = self.ready_session(allow_writes=False)
        outcome = client.prompt(sid, f"WRITE {target}")
        self.assertIn("WRITEERR:-32001", outcome["text"])
        self.assertFalse(os.path.exists(target))

    def test_write_outside_cwd_is_rejected(self):
        target = os.path.join(self.outside, "pwned.txt")
        client, sid = self.ready_session()
        outcome = client.prompt(sid, f"WRITE {target}")
        self.assertIn("WRITEERR:-32602", outcome["text"])
        self.assertFalse(os.path.exists(target))


class CancelAndCloseTests(TempDirCase):
    def test_cancel_turns_slow_prompt_into_cancelled(self):
        started = threading.Event()

        def on_update(update):
            content = update.get("content") or {}
            if "slow-start" in str(content.get("text", "")):
                started.set()

        client, sid = self.ready_session(on_update=on_update)
        box: dict = {}
        worker = threading.Thread(target=lambda: box.setdefault("outcome", client.prompt(sid, "SLOW")))
        worker.start()
        self.assertTrue(started.wait(10), "agent never emitted the slow chunk")
        client.cancel(sid)
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(box["outcome"]["stopReason"], "cancelled")

    def test_prompt_timeout_cancels_and_raises(self):
        client, sid = self.ready_session()
        with self.assertRaises(ACPTimeoutError):
            client.prompt(sid, "SLOW", timeout=0.5)

    def test_clean_close_exits_agent(self):
        client = ACPClient(fake_argv(), cwd=self.tmp, close_timeout=5)
        client.initialize()
        client.close()
        self.assertEqual(client.returncode, 0)

    def test_close_kills_hung_process(self):
        client = ACPClient(fake_argv("hang"), cwd=self.tmp, close_timeout=0.5)
        started = time.monotonic()
        client.close()
        elapsed = time.monotonic() - started
        self.assertIsNotNone(client.returncode)
        self.assertLess(elapsed, 15)
        client.close()  # idempotent

    def test_spawn_failure_is_acp_error(self):
        with self.assertRaises(ACPError):
            ACPClient(["/nonexistent/definitely-not-an-agent-binary"], cwd=self.tmp)


class LaunchTests(unittest.TestCase):
    def test_acp_command_none_when_binary_missing(self):
        self.assertIsNone(acp_command("opencode", which=lambda name: None))

    def test_acp_command_returns_argv_when_present(self):
        self.assertEqual(acp_command("opencode", which=lambda name: "/bin/opencode"), ["opencode", "acp"])
        self.assertEqual(acp_command("antigravity", which=lambda name: "/bin/agy"), ["agy", "acp"])

    def test_npx_platforms_need_npx(self):
        self.assertIsNone(acp_command("codex", which=lambda name: None))
        self.assertEqual(
            acp_command("codex", which=lambda name: "/bin/npx"),
            ["npx", "-y", "@agentclientprotocol/codex-acp"],
        )

    def test_unknown_platform_is_none(self):
        self.assertIsNone(acp_command("unknown-platform", which=lambda name: "/bin/x"))

    def test_help_probe_runs_a_windows_cmd_launcher_through_cmd_exe(self):
        from tools import acp_client

        seen = []

        def fake_run(argv, **kwargs):
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "Commands:\n  acp  start ACP server", "")

        with mock.patch.object(acp_client.os, "name", "nt"), \
                mock.patch.object(acp_client.shutil, "which", lambda name: name), \
                mock.patch.object(acp_client.subprocess, "run", fake_run):
            text = acp_client._default_help_probe("C:\\Users\\u\\cursor-agent\\agent.CMD")
        self.assertEqual(seen, [["cmd.exe", "/c", "C:\\Users\\u\\cursor-agent\\agent.CMD", "--help"]])
        self.assertIn("acp", text)

    def test_set_model_falls_back_to_bare_name_without_effort_suffix(self):
        client = ACPClient.__new__(ACPClient)
        client._config_options = {"s": [{"id": "model", "category": "model", "options": [
            {"value": "grok-4.7[context=256k,reasoning_effort=high]"}, {"value": "gemini-helium"}]}]}
        client.applied_models = {}
        client._pending_lock = threading.Lock()
        sent = []
        client.set_config = lambda sid, cid, value: sent.append((cid, value)) or {}
        for name in ("grok-4.7-medium", "grok-4.7-high-fast", "grok-4.7"):
            self.assertTrue(client.set_model("s", name))
        self.assertEqual(sent, [("model", "grok-4.7[context=256k,reasoning_effort=high]")] * 3)
        with self.assertRaises(ACPError):
            client.set_model("s", "nope-medium")

    def test_cursor_requires_acp_in_help(self):
        found = lambda name: "/bin/agent"  # noqa: E731
        no_sub = lambda binary, sub: "Usage: agent [options] [command]"  # noqa: E731  unknown subcommand = top help
        self.assertIsNone(acp_command("cursor", which=found, help_probe=lambda b: "Usage: agent [options]",
                                      subcommand_probe=no_sub))
        # `agent acp` exists but the top-level help does not list it (Cursor 2026.12)
        self.assertEqual(
            acp_command("cursor", which=found, help_probe=lambda b: "Usage: agent [options]",
                        subcommand_probe=lambda binary, sub: "Start the Cursor Agent as an ACP (Agent Client Protocol) server"),
            ["agent", "acp"],
        )
        self.assertEqual(
            acp_command("cursor", which=found, help_probe=lambda b: "Commands:\n  acp  start ACP server"),
            ["agent", "acp"],
        )

    def test_resolve_argv_windows_cmd_wrapping(self):
        cmd_path = r"C:\npm\codex.cmd"
        self.assertEqual(
            resolve_argv(["codex", "-y"], os_name="nt", which=lambda n: cmd_path),
            ["cmd.exe", "/c", cmd_path, "-y"],
        )

    def test_resolve_argv_windows_exe_and_missing(self):
        exe_path = r"C:\bin\opencode.exe"
        self.assertEqual(resolve_argv(["opencode", "acp"], os_name="nt", which=lambda n: exe_path), [exe_path, "acp"])
        self.assertEqual(resolve_argv(["opencode", "acp"], os_name="nt", which=lambda n: None), ["opencode", "acp"])

    def test_resolve_argv_posix_is_untouched(self):
        self.assertEqual(
            resolve_argv(["codex", "-y"], os_name="posix", which=lambda n: "/x/codex.cmd"),
            ["codex", "-y"],
        )

    def test_resolve_argv_uses_shutil_which_at_call_time(self):
        with mock.patch("tools.acp_client.shutil.which", return_value=r"C:\npm\claude.bat"):
            self.assertEqual(resolve_argv(["claude"], os_name="nt"), ["cmd.exe", "/c", r"C:\npm\claude.bat"])


class CliCommandTests(unittest.TestCase):
    def test_claude(self):
        self.assertEqual(
            cli_command("claude", "M", "medium", "P"),
            ["claude", "-p", "P", "--output-format", "json", "--model", "M", "--effort", "medium"],
        )
        self.assertNotIn("--effort", cli_command("claude", "M", None, "P"))

    def test_codex(self):
        # full: no sandbox flags, the user's own Codex settings apply
        self.assertEqual(
            cli_command("codex", "M", "high", "P", "full"),
            ["codex", "exec", "--json", "-m", "M", "-c", "model_reasoning_effort=high", "P"],
        )
        self.assertEqual(cli_command("codex", "M", None, "P", "full"), ["codex", "exec", "--json", "-m", "M", "P"])

    def test_codex_sandbox_flags_per_mode(self):
        base = ["codex", "exec", "--json", "-m", "M", "-c", "model_reasoning_effort=high"]
        self.assertEqual(
            cli_command("codex", "M", "high", "P", "read"),
            base + ["--sandbox", "read-only", "-c", "approval_policy=never", "P"],
        )
        edit = base + ["--sandbox", "workspace-write", "-c", "approval_policy=never",
                       "-c", "sandbox_workspace_write.exclude_slash_tmp=true", "P"]
        self.assertEqual(cli_command("codex", "M", "high", "P", "edit"), edit)
        self.assertEqual(cli_command("codex", "M", "high", "P"), edit)  # edit is the default
        with self.assertRaises(ValueError):
            cli_command("codex", "M", None, "P", "bogus")

    def test_other_platforms_ignore_permission_mode(self):
        for platform in ("claude", "opencode", "antigravity", "cursor"):
            self.assertEqual(cli_command(platform, "M", None, "P", "read"), cli_command(platform, "M", None, "P"))

    def test_opencode(self):
        self.assertEqual(
            cli_command("opencode", "M", "high", "P"),
            ["opencode", "run", "--format", "json", "--model", "M", "P"],
        )

    def test_antigravity(self):
        self.assertEqual(
            cli_command("antigravity", "M", "low", "P"),
            ["agy", "-p", "P", "--output-format", "json", "--model", "M", "--effort", "low"],
        )

    def test_cursor(self):
        self.assertEqual(
            cli_command("cursor", "M", "high", "P"),
            ["agent", "-p", "P", "--output-format", "json", "--model", "M", "--force"],
        )

    def test_unknown_platform_raises(self):
        with self.assertRaises(ValueError):
            cli_command("nope", "M", None, "P")


SOURCE_OPENCODE_CONFIG = """{
  // user config with global MCP servers and plugins
  "$schema": "https://opencode.ai/config.json",
  "plugin": ["some-plugin"],
  "mcp": {
    "servers": {"x": {"type": "local", "command": ["npx", "x"]}},
    "remote": {"type": "remote", "url": "https://example.invalid/mcp"},
  },
  "agent": {"a": {}},
  "command": {"c": {}},
  "instructions": ["AGENTS.md"],
  "provider": {"opencode-go": {"models": {"gpt-6-luna": {"name": "a // not a comment"}}}},
  "model": "opencode-go/gpt-6-luna",
  "small_model": "opencode-go/small",
  "disabled_providers": ["x"],
  "enabled_providers": ["opencode-go"],
}
"""


class IsolatedRunCase(TempDirCase):
    """Keeps run_task hermetic: the isolated opencode config goes under tmp, never the real home."""

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.source = os.path.join(self.tmp, "user-opencode.jsonc")
        with open(self.source, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(SOURCE_OPENCODE_CONFIG)

        def scoped(home=None, *, source_config=None):
            return isolated_opencode_env(
                home=home if home is not None else self.home,
                source_config=source_config if source_config is not None else self.source,
            )

        patcher = mock.patch("tools.agent_runner.isolated_opencode_env", side_effect=scoped)
        patcher.start()
        self.addCleanup(patcher.stop)


class FakeLauncherCase(IsolatedRunCase):
    """These tests hand run_task a fake cli_runner, so the CLI binary must not be looked up.

    On a machine whose real ``codex`` is an npm ``.cmd`` wrapper (typical on Windows) the lookup
    resolves to ``cmd.exe /c ...`` and run_task refuses the run on purpose; that refusal is its own
    behaviour and is not what these tests are about.
    """

    def setUp(self):
        super().setUp()
        patcher = mock.patch("tools.agent_runner.resolve_argv", side_effect=lambda argv: list(argv))
        patcher.start()
        self.addCleanup(patcher.stop)


class RunTaskTests(FakeLauncherCase):
    def test_registry_refusal_propagates(self):
        class RegistryRefused(RuntimeError):
            pass

        class Refusing:
            def resolve(self, platform, role, *, root):
                raise RegistryRefused("platform not verified")

        with self.assertRaises(RegistryRefused):
            run_task("opencode", "subagent", "hi", root=self.tmp, registry=Refusing())

    @unittest.skipIf(REAL_MODEL_CONFIG_ERROR is None, "tools.model_registry not present yet")
    def test_real_model_config_error_propagates(self):
        class Refusing:
            def resolve(self, platform, role, *, root):
                raise REAL_MODEL_CONFIG_ERROR("unverified platform")

        with self.assertRaises(REAL_MODEL_CONFIG_ERROR):
            run_task("cursor", "subagent", "hi", root=self.tmp, registry=Refusing())

    def test_auto_chooses_acp_when_command_available(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            result = run_task("opencode", "subagent", "hello", root=self.tmp, registry=FakeRegistry())
        self.assertEqual(result["transport"], "acp")
        self.assertEqual(result["text"], "chunk-1 chunk-2")
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(result["model"], "m1")
        self.assertEqual(result["effort"], "high")
        self.assertTrue(result["session_id"].startswith("sess-"))
        self.assertIsNone(result["error"])

    def test_auto_falls_back_to_cli(self):
        calls = []

        def runner(argv, *, cwd, timeout):
            calls.append(list(argv))
            payload = {"type": "result", "result": "from cli", "session_id": "s9", "usage": {"input_tokens": 1}}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"claude": ["no-such-acp-binary-xyz"]}):
            result = run_task("claude", "subagent", "PROMPT", root=self.tmp, registry=FakeRegistry(), cli_runner=runner)
        self.assertEqual(result["transport"], "cli")
        self.assertEqual(result["text"], "from cli")
        self.assertEqual(result["session_id"], "s9")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(calls, [cli_command("claude", "m1", "high", "PROMPT")])

    def test_forced_acp_without_command_raises(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": ["no-such-acp-binary-xyz"]}):
            with self.assertRaises(ACPError):
                run_task("opencode", "subagent", "hi", root=self.tmp, transport="acp", registry=FakeRegistry())

    def test_model_not_applied_sends_no_prompt(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv("nomodel")}):
            result = run_task("opencode", "subagent", "hi", root=self.tmp, registry=FakeRegistry())
        self.assertIsNone(result["stop_reason"])
        self.assertIn("no model option", result["error"])

    def test_acp_timeout_returns_error(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            result = run_task("opencode", "subagent", "SLOW", root=self.tmp, registry=FakeRegistry(), timeout=0.5)
        self.assertIsNone(result["stop_reason"])
        self.assertIn("timed out", result["error"])

    def test_cli_binary_missing_returns_error(self):
        def runner(argv, *, cwd, timeout):
            raise FileNotFoundError(argv[0])

        result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli", registry=FakeRegistry(), cli_runner=runner)
        self.assertEqual(result["transport"], "cli")
        self.assertIsNone(result["exit_code"])
        self.assertIn("not found", result["error"])

    def test_cli_timeout_returns_error(self):
        def runner(argv, *, cwd, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli", registry=FakeRegistry(), cli_runner=runner, timeout=3)
        self.assertIn("timed out", result["error"])

    def test_cli_nonzero_exit_sets_error(self):
        def runner(argv, *, cwd, timeout):
            return subprocess.CompletedProcess(argv, 3, "not json", "boom")

        result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli", registry=FakeRegistry(), cli_runner=runner)
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(result["error"], "boom")
        self.assertEqual(result["text"], "not json")

    def test_cli_opencode_jsonl_text_is_extracted(self):
        lines = [
            {"type": "text", "sessionID": "ses_1", "part": {"text": "hello "}},
            {"type": "text", "sessionID": "ses_1", "part": {"text": "world"}},
            {"type": "step_finish", "part": {"tokens": {"input": 3, "output": 2}}},
        ]
        stdout = "\n".join(json.dumps(line) for line in lines)

        def runner(argv, *, cwd, timeout):
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli", registry=FakeRegistry(), cli_runner=runner)
        self.assertEqual(result["text"], "hello world")
        self.assertEqual(result["session_id"], "ses_1")
        self.assertEqual(result["usage"], {"input": 3, "output": 2})

    def test_windows_cmd_launcher_refused_for_cli(self):
        calls = []

        def runner(argv, *, cwd, timeout):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch("tools.agent_runner.resolve_argv", return_value=["cmd.exe", "/c", "C:\\x\\opencode.cmd", "run"]):
            result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli", registry=FakeRegistry(), cli_runner=runner)
        self.assertEqual(calls, [])
        self.assertIn("cmd.exe", result["error"])

    def test_empty_prompt_rejected(self):
        with self.assertRaises(ValueError):
            run_task("opencode", "subagent", "   ", root=self.tmp, registry=FakeRegistry())


class DryRunCliTests(TempDirCase):
    def test_dry_run_cli_prints_plan_without_running(self):
        out = io.StringIO()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            code = main(
                ["--platform", "opencode", "--role", "subagent", "--root", self.tmp, "--dry-run", "--transport", "cli", "hello"],
                registry=FakeRegistry(),
                stdout=out,
            )
        self.assertEqual(code, 0)
        plan = json.loads(out.getvalue())
        self.assertEqual(plan["transport"], "cli")
        self.assertEqual(plan["model"], "m1")
        self.assertEqual(plan["argv"], ["opencode", "run", "--format", "json", "--model", "m1", "hello"])

    def test_dry_run_auto_prefers_acp(self):
        out = io.StringIO()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            main(["--platform", "opencode", "--root", self.tmp, "--dry-run", "hello"], registry=FakeRegistry(), stdout=out)
        plan = json.loads(out.getvalue())
        self.assertEqual(plan["transport"], "acp")
        self.assertEqual(plan["argv"], fake_argv())


class EffortAndModelTests(TempDirCase):
    def test_set_effort_exact_value_applied(self):
        client, sid = self.ready_session()
        self.assertTrue(client.set_effort(sid, "max"))
        options = client._config_options[sid]
        effort = next(o for o in options if o.get("category") == "thought_level")
        self.assertEqual(effort["currentValue"], "max")

    def test_set_effort_without_option_returns_false(self):
        client, sid = self.ready_session(mode="noeffort")
        self.assertFalse(client.set_effort(sid, "high"))

    def test_set_effort_invalid_value_lists_options_without_mapping(self):
        client, sid = self.ready_session()
        with self.assertRaises(ACPError) as ctx:
            client.set_effort(sid, "xhigh")
        message = str(ctx.exception)
        self.assertIn("xhigh", message)
        for value in ("low", "high", "max", "default"):
            self.assertIn(value, message)

    def test_set_model_strips_variant_when_exact_missing(self):
        client, sid = self.ready_session()
        self.assertTrue(client.set_model(sid, "m2#high"))
        self.assertEqual(client.applied_models[sid], "m2")

    def test_set_model_exact_match_wins(self):
        client, sid = self.ready_session()
        self.assertTrue(client.set_model(sid, "m1"))
        self.assertEqual(client.applied_models[sid], "m1")

    def test_set_model_unknown_base_lists_options(self):
        client, sid = self.ready_session()
        with self.assertRaises(ACPError) as ctx:
            client.set_model(sid, "zzz#high")
        self.assertIn("m1", str(ctx.exception))
        self.assertIn("m2", str(ctx.exception))

    def test_session_new_default_timeout_is_30_seconds(self):
        default = inspect.signature(ACPClient.new_session).parameters["timeout"].default
        self.assertEqual(default, 30.0)

    def test_session_new_timeout_hint(self):
        client = self.client("nosession")
        client.initialize()
        with self.assertRaises(ACPTimeoutError) as ctx:
            client.new_session(cwd=self.tmp, timeout=0.3)
        message = str(ctx.exception)
        self.assertIn("session/new", message)
        self.assertIn("isolation is on by default", message)


class OpencodeIsolationTests(TempDirCase):
    def write_source(self, text: str) -> str:
        path = os.path.join(self.tmp, "opencode.jsonc")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def test_comments_inside_strings_are_preserved(self):
        text = '{\n  // leading comment\n  "provider": {"x": {"name": "a // b /* c */"}},\n  /* block */ "model": "p/m",\n}\n'
        data = parse_jsonc(text)
        self.assertEqual(data["provider"]["x"]["name"], "a // b /* c */")
        self.assertEqual(data["model"], "p/m")

    def test_trailing_commas_removed_and_escaped_quotes_handled(self):
        data = parse_jsonc(r'{"enabled_providers": ["a", "b",], "model": "x\"//y",}')
        self.assertEqual(data["enabled_providers"], ["a", "b"])
        self.assertEqual(data["model"], 'x"//y')

    def test_comma_inside_string_is_kept(self):
        data = parse_jsonc('{"a": "x,]", "b": [1,]}')
        self.assertEqual(data["a"], "x,]")
        self.assertEqual(data["b"], [1])

    def test_unterminated_block_comment_raises(self):
        with self.assertRaises(ValueError):
            parse_jsonc('{"a": 1 /* oops')

    def test_only_allowed_keys_are_kept(self):
        source = self.write_source(SOURCE_OPENCODE_CONFIG)
        env = isolated_opencode_env(home=self.tmp, source_config=source)
        target = os.path.join(env["XDG_CONFIG_HOME"], "opencode", "opencode.json")
        with open(target, encoding="utf-8") as handle:
            written = json.load(handle)
        self.assertEqual(
            set(written),
            {"$schema", "provider", "model", "small_model", "disabled_providers", "enabled_providers",
             "permission"},
        )
        self.assertEqual(written["permission"], {"edit": "ask", "bash": "ask", "external_directory": "ask"})
        self.assertEqual(written["provider"]["opencode-go"]["models"]["gpt-6-luna"]["name"], "a // not a comment")

    def test_env_points_xdg_config_home_at_isolated_root(self):
        source = self.write_source("{}")
        env = isolated_opencode_env(home=self.tmp, source_config=source)
        expected = os.path.join(self.tmp, ".auto-orchestrator", "opencode-acp")
        self.assertEqual(env["XDG_CONFIG_HOME"], expected)
        self.assertTrue(os.path.isfile(os.path.join(expected, "opencode", "opencode.json")))
        for key, value in os.environ.items():
            if key != "XDG_CONFIG_HOME":
                self.assertEqual(env.get(key), value)

    def test_written_file_uses_lf_and_private_mode(self):
        source = self.write_source("{}")
        env = isolated_opencode_env(home=self.tmp, source_config=source)
        target = os.path.join(env["XDG_CONFIG_HOME"], "opencode", "opencode.json")
        with open(target, "rb") as handle:
            self.assertNotIn(b"\r\n", handle.read())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)

    def test_no_user_config_still_writes_empty_isolated_config(self):
        with mock.patch("tools.agent_runner.find_user_opencode_config", return_value=None):
            env = isolated_opencode_env(home=self.tmp)
        with open(os.path.join(env["XDG_CONFIG_HOME"], "opencode", "opencode.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"permission": {"edit": "ask", "bash": "ask",
                                                                "external_directory": "ask"}})

    def test_source_that_is_not_an_object_raises(self):
        source = self.write_source("[1, 2]")
        with self.assertRaises(ValueError):
            isolated_opencode_env(home=self.tmp, source_config=source)

    def test_user_permission_block_is_never_copied(self):
        source = self.write_source('{"permission": {"edit": "allow", "bash": "allow", "*": "allow"}}')
        env = isolated_opencode_env(home=self.tmp, source_config=source)
        with open(os.path.join(env["XDG_CONFIG_HOME"], "opencode", "opencode.json"), encoding="utf-8") as handle:
            written = json.load(handle)
        self.assertEqual(written["permission"], {"edit": "ask", "bash": "ask", "external_directory": "ask"})

    def test_source_config_is_not_modified(self):
        source = self.write_source(SOURCE_OPENCODE_CONFIG)
        before = Path(source).read_bytes()
        isolated_opencode_env(home=self.tmp, source_config=source)
        self.assertEqual(Path(source).read_bytes(), before)

    def test_find_user_config_prefers_jsonc_and_uses_xdg(self):
        home = os.path.join(self.tmp, "fakehome")
        base = os.path.join(home, ".config", "opencode")
        os.makedirs(base)
        Path(base, "opencode.json").write_text("{}", encoding="utf-8")
        Path(base, "opencode.jsonc").write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": ""}):
            self.assertEqual(find_user_opencode_config(home), Path(base, "opencode.jsonc"))
        xdg = os.path.join(self.tmp, "xdg")
        os.makedirs(os.path.join(xdg, "opencode"))
        Path(xdg, "opencode", "opencode.json").write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg}):
            self.assertEqual(find_user_opencode_config(home), Path(xdg, "opencode", "opencode.json"))
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": ""}):
            self.assertIsNone(find_user_opencode_config(os.path.join(self.tmp, "empty")))


class RunTaskOptionsTests(IsolatedRunCase):
    def spy_client(self):
        calls: list[dict] = []
        real = ACPClient

        def spy(argv, **kwargs):
            calls.append(kwargs)
            return real(argv, **kwargs)

        patcher = mock.patch("tools.agent_runner.ACPClient", side_effect=spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_opencode_acp_child_gets_isolated_env(self):
        calls = self.spy_client()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            result = run_task("opencode", "subagent", "hello", root=self.tmp, registry=FakeRegistry())
        self.assertIsNone(result["error"])
        self.assertEqual(result["stop_reason"], "end_turn")
        expected_root = os.path.join(self.home, ".auto-orchestrator", "opencode-acp")
        self.assertEqual(calls[0]["env"]["XDG_CONFIG_HOME"], expected_root)
        with open(os.path.join(expected_root, "opencode", "opencode.json"), encoding="utf-8") as handle:
            self.assertNotIn("plugin", json.load(handle))

    def test_extra_env_is_merged_over_isolated_env(self):
        calls = self.spy_client()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            result = run_task("opencode", "subagent", "hello", root=self.tmp, registry=FakeRegistry(),
                              env={"AO_A2A_DEPTH": "2", "AO_TASK_ID": "t-1"})
        self.assertIsNone(result["error"])
        self.assertEqual(calls[0]["env"]["AO_A2A_DEPTH"], "2")
        self.assertEqual(calls[0]["env"]["AO_TASK_ID"], "t-1")
        self.assertEqual(calls[0]["env"]["XDG_CONFIG_HOME"],
                         os.path.join(self.home, ".auto-orchestrator", "opencode-acp"))

    def test_isolate_false_passes_no_env(self):
        calls = self.spy_client()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            run_task("opencode", "subagent", "hello", root=self.tmp, registry=FakeRegistry(), isolate=False)
        self.assertIsNone(calls[0]["env"])

    def test_other_platforms_are_not_isolated(self):
        calls = self.spy_client()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"claude": fake_argv()}):
            run_task("claude", "subagent", "hello", root=self.tmp, registry=FakeRegistry())
        self.assertIsNone(calls[0]["env"])

    def test_effort_applied_without_warning(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            result = run_task("opencode", "subagent", "hello", root=self.tmp, registry=FakeRegistry(effort="high"))
        self.assertEqual(result["warnings"], [])
        self.assertIsNone(result["error"])

    def test_missing_effort_option_is_a_warning_not_a_failure(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv("noeffort")}):
            result = run_task("opencode", "subagent", "hello", root=self.tmp, registry=FakeRegistry(effort="high"))
        self.assertIsNone(result["error"])
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertTrue(any("no effort option" in w for w in result["warnings"]))

    def test_invalid_effort_value_is_an_error(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            result = run_task("opencode", "subagent", "hi", root=self.tmp, registry=FakeRegistry(effort="xhigh"))
        self.assertIsNone(result["stop_reason"])
        self.assertIn("not offered", result["error"])

    def test_model_variant_fallback_is_reported(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            result = run_task("opencode", "subagent", "hi", root=self.tmp, registry=FakeRegistry(model="m2#high"))
        self.assertIsNone(result["error"])
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertTrue(any("applied 'm2'" in w for w in result["warnings"]))

    def test_session_new_timeout_surfaces_hint(self):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv("nosession")}):
            result = run_task(
                "opencode", "subagent", "hi", root=self.tmp, registry=FakeRegistry(), session_timeout=0.3
            )
        self.assertIsNone(result["stop_reason"])
        self.assertIn("session/new", result["error"])
        self.assertIn("isolation is on by default", result["error"])


class OverrideCliTests(unittest.TestCase):
    """agent_runner --model/--effort: validated per run, reported as model_source."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    class Registry:
        def __init__(self):
            self.overrides = []

        def resolve(self, platform, role, *, root):
            return {"model": "gpt-6-sol", "effort": "low"}

        def resolve_override(self, platform, model, effort=None):
            if model == "bogus":
                raise RuntimeError("codex override 'bogus' refused (invalid)")
            self.overrides.append((platform, model, effort))
            return {"model": model, "effort": effort, "status": "verified"}

    def test_dry_run_prints_override_source(self):
        import tools.agent_runner as agent_runner
        registry = self.Registry()
        out = io.StringIO()
        code = agent_runner.main(
            ["--platform", "codex", "--root", str(self.root), "--transport", "cli", "--dry-run",
             "--model", "gpt-6-luna", "--effort", "max", "hi"],
            registry=registry, stdout=out)
        self.assertEqual(code, 0)
        plan = json.loads(out.getvalue())
        self.assertEqual((plan["model"], plan["effort"], plan["model_source"]),
                         ("gpt-6-luna", "max", "override"))
        self.assertEqual(registry.overrides, [("codex", "gpt-6-luna", "max")])

    def test_no_override_uses_config_gate(self):
        import tools.agent_runner as agent_runner
        out = io.StringIO()
        code = agent_runner.main(
            ["--platform", "codex", "--root", str(self.root), "--transport", "cli", "--dry-run", "hi"],
            registry=self.Registry(), stdout=out)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["model_source"], "config")

    def test_refused_override_exits_nonzero_and_runs_nothing(self):
        import tools.agent_runner as agent_runner
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            code = agent_runner.main(
                ["--platform", "codex", "--root", str(self.root), "--transport", "cli", "--dry-run",
                 "--model", "bogus", "hi"],
                registry=self.Registry(), stdout=io.StringIO())
        self.assertEqual(code, 2)
        self.assertIn("refused", err.getvalue())


PID_SCRIPT = (
    "import os, sys, time\n"
    "open(sys.argv[1], 'w', encoding='utf-8').write(str(os.getpid()))\n"
    "time.sleep(60)\n"
)
IGNORE_TERM_SCRIPT = (
    "import os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "open(sys.argv[1], 'w', encoding='utf-8').write(str(os.getpid()))\n"
    "time.sleep(60)\n"
)


def _wait_for_pidfile(path: str, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                text = handle.read().strip()
            if text:
                return int(text)
        time.sleep(0.02)
    raise AssertionError("child never wrote its pid")


ERROR_ACCESS_DENIED = 5
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259  # GetExitCodeProcess value of a process that has not exited


def _windows_kernel32():
    """kernel32 with the argtypes/restypes needed for 64-bit handles (Windows only)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _windows_pid_alive(pid: int, kernel32) -> bool:
    """Ask the process handle, never signal. Exited processes are reported by GetExitCodeProcess."""
    import ctypes

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # ERROR_INVALID_PARAMETER means no such pid (gone). ERROR_ACCESS_DENIED means it exists.
        return getattr(ctypes, "get_last_error", lambda: 0)() == ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.pointer(code)):
            return True  # cannot tell: report alive so the caller fails instead of passing silently
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int, *, os_name: str | None = None, kernel32=None) -> bool:
    """Whether ``pid`` names a running process on POSIX and on Windows.

    ``os.kill(pid, 0)`` is not a liveness probe on Windows: signal 0 is CTRL_C_EVENT, and for an
    exited pid it raises OSError (WinError 87), not ProcessLookupError.
    """
    if (os.name if os_name is None else os_name) == "nt":
        return _windows_pid_alive(pid, kernel32 if kernel32 is not None else _windows_kernel32())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid_gone(pid: int) -> bool:
    return not _pid_alive(pid)


class _FakeKernel32:
    """Stands in for kernel32 so the Windows liveness branch runs on any OS. ``exit_codes`` maps
    live pids to the value GetExitCodeProcess reports for them."""

    def __init__(self, exit_codes: dict[int, int], *, get_exit_ok: bool = True):
        self.exit_codes = exit_codes
        self.get_exit_ok = get_exit_ok
        self.closed: list[int] = []

    def OpenProcess(self, access, inherit, pid):
        return 1000 + pid if pid in self.exit_codes else 0

    def GetExitCodeProcess(self, handle, pointer):
        pointer.contents.value = self.exit_codes[handle - 1000]
        return 1 if self.get_exit_ok else 0

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return 1


class PidLivenessTests(unittest.TestCase):
    def test_windows_running_process_is_alive_and_handle_closed(self):
        fake = _FakeKernel32({42: STILL_ACTIVE})
        self.assertTrue(_pid_alive(42, os_name="nt", kernel32=fake))
        self.assertEqual(fake.closed, [1042])

    def test_windows_exited_process_is_gone(self):
        fake = _FakeKernel32({42: 1})  # TerminateProcess exit code
        self.assertFalse(_pid_alive(42, os_name="nt", kernel32=fake))
        self.assertEqual(fake.closed, [1042])

    def test_windows_unknown_pid_is_gone(self):
        fake = _FakeKernel32({})
        with mock.patch("ctypes.get_last_error", return_value=87, create=True):  # ERROR_INVALID_PARAMETER
            self.assertFalse(_pid_alive(42, os_name="nt", kernel32=fake))

    def test_windows_access_denied_means_alive(self):
        fake = _FakeKernel32({})
        with mock.patch("ctypes.get_last_error", return_value=ERROR_ACCESS_DENIED, create=True):
            self.assertTrue(_pid_alive(42, os_name="nt", kernel32=fake))

    def test_windows_query_failure_reports_alive(self):
        fake = _FakeKernel32({42: 0}, get_exit_ok=False)
        self.assertTrue(_pid_alive(42, os_name="nt", kernel32=fake))

    def test_real_child_is_alive_then_gone(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            self.assertTrue(_pid_alive(child.pid))
        finally:
            child.kill()
            child.wait(timeout=10)
        self.assertTrue(_pid_gone(child.pid))


class CancelRunTests(IsolatedRunCase):
    """cancel_event on both transports: ACP sends session/cancel, CLI terminates the process."""

    def test_acp_cancel_stops_slow_prompt_within_seconds(self):
        cancel = threading.Event()
        seen = threading.Event()

        def on_update(update):
            if "slow-start" in json.dumps(update):
                seen.set()

        def canceller():  # another thread, once the agent is mid-prompt
            if seen.wait(10):
                cancel.set()

        threading.Thread(target=canceller, daemon=True).start()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            started = time.monotonic()
            result = run_task("opencode", "subagent", "SLOW", root=self.tmp, registry=FakeRegistry(),
                              timeout=20, cancel_event=cancel, on_update=on_update)
            elapsed = time.monotonic() - started
        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertIsNone(result["error"])
        self.assertIn("slow-start", result["text"])
        self.assertLess(elapsed, 5)

    def test_cancel_set_before_start_runs_nothing(self):
        cancel = threading.Event()
        cancel.set()
        calls = []

        def runner(argv, *, cwd, timeout):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                          registry=FakeRegistry(), cli_runner=runner, cancel_event=cancel)
        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertIsNone(result["error"])
        self.assertEqual(calls, [])

    def _cli_child(self, script: str):
        pidfile = os.path.join(self.tmp, "child.pid")
        argv = [sys.executable, "-c", script, pidfile]
        return pidfile, mock.patch("tools.agent_runner.cli_command", return_value=argv)

    def test_cli_cancel_terminates_running_child(self):
        pidfile, patcher = self._cli_child(PID_SCRIPT)
        cancel = threading.Event()
        with patcher:
            threading.Thread(target=lambda: (_wait_for_pidfile(pidfile), cancel.set()), daemon=True).start()
            started = time.monotonic()
            result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                              registry=FakeRegistry(), timeout=30, cancel_event=cancel)
            elapsed = time.monotonic() - started
        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertIsNone(result["error"])
        # Elapsed time includes starting the child Python, which is slow on Windows runners;
        # the bound only has to show the cancel did not wait for the 30 s timeout.
        self.assertLess(elapsed, 15 if os.name == "nt" else 5)
        self.assertTrue(_pid_gone(_wait_for_pidfile(pidfile)), "child is still running after cancel")

    @unittest.skipIf(os.name == "nt", "SIGTERM is not ignorable-by-script on Windows")
    def test_cli_cancel_escalates_to_sigkill_when_term_is_ignored(self):
        pidfile, patcher = self._cli_child(IGNORE_TERM_SCRIPT)
        cancel = threading.Event()
        with patcher, mock.patch("tools.agent_runner.CLI_KILL_GRACE_SECONDS", 0.5):
            threading.Thread(target=lambda: (_wait_for_pidfile(pidfile), cancel.set()), daemon=True).start()
            started = time.monotonic()
            result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                              registry=FakeRegistry(), timeout=30, cancel_event=cancel)
            elapsed = time.monotonic() - started
        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertLess(elapsed, 5)
        self.assertTrue(_pid_gone(_wait_for_pidfile(pidfile)), "SIGTERM-ignoring child was not killed")

    def test_cli_timeout_returns_error_and_stops_the_child(self):
        pidfile, patcher = self._cli_child(PID_SCRIPT)
        with patcher:
            started = time.monotonic()
            result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                              registry=FakeRegistry(), timeout=1.0)
            elapsed = time.monotonic() - started
        self.assertIn("timed out", result["error"])
        self.assertLess(elapsed, 10)

    def test_default_cli_runner_uses_own_session_and_env(self):
        calls = []

        def factory(argv, **kwargs):
            calls.append(kwargs)
            return subprocess.Popen(argv, **kwargs)

        completed = _default_cli_runner(
            [sys.executable, "-c", "import os; print(os.environ['AO_MARK'])"],
            cwd=self.tmp, timeout=20, env=_merge_env(None, {"AO_MARK": "from-factory"}),
            popen_factory=factory,
        )
        self.assertEqual(completed.stdout.strip(), "from-factory")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(calls[0]["env"]["AO_MARK"], "from-factory")
        self.assertIs(calls[0]["shell"], False)
        if os.name != "nt":
            self.assertTrue(calls[0]["start_new_session"])

    def test_cli_env_is_merged_into_child(self):
        argv = [sys.executable, "-c", "import os; print(os.environ.get('AO_MARK'), 'PATH' in os.environ)"]
        with mock.patch("tools.agent_runner.cli_command", return_value=argv):
            result = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                              registry=FakeRegistry(), env={"AO_MARK": "marker-7"})
        self.assertIsNone(result["error"])
        self.assertEqual(result["text"], "marker-7 True")

    def test_cli_runner_receives_env_and_cancel_event_when_it_accepts_them(self):
        seen = {}
        cancel = threading.Event()

        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            seen.update(env=env, cancel_event=cancel_event)
            return subprocess.CompletedProcess(argv, 0, "", "")

        run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli", registry=FakeRegistry(),
                 cli_runner=runner, env={"AO_X": "1"}, cancel_event=cancel)
        self.assertEqual(seen["env"]["AO_X"], "1")
        self.assertIs(seen["cancel_event"], cancel)

    def test_invalid_env_value_is_rejected_before_running(self):
        with self.assertRaises(ValueError):
            run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                     registry=FakeRegistry(), env={"AO_N": 3})

    def test_merge_env_layers_extra_over_environ(self):
        self.assertIsNone(_merge_env(None, None))
        merged = _merge_env(None, {"AO_TEST_LAYER": "x"})
        self.assertEqual(merged["AO_TEST_LAYER"], "x")
        self.assertEqual(merged["PATH"], os.environ["PATH"])
        self.assertEqual(_merge_env({"BASE": "1"}, {"EXTRA": "2"}), {"BASE": "1", "EXTRA": "2"})

PERM_OPTIONS = [
    {"optionId": "allow-once", "kind": "allow_once"},
    {"optionId": "allow-always", "kind": "allow_always"},
    {"optionId": "reject-once", "kind": "reject_once"},
    {"optionId": "reject-always", "kind": "reject_always"},
]
READ_ALL = ("read", "search", "fetch", "think")


def perm_request(**spec) -> str:
    return "PERMREQ " + json.dumps(spec)


class PermissionPolicyUnitTests(unittest.TestCase):
    """Policy decisions on synthetic requests: no agent process is started."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="acp-policy-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for sub in (".git", os.path.join(".vault", "decisions"), os.path.join(".vault", "tasks"),
                    ".auto-orchestrator", "src", os.path.join(".vault", "notes")):
            os.makedirs(os.path.join(self.tmp, sub))
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="acp-policy-out-"))
        self.addCleanup(shutil.rmtree, self.outside, ignore_errors=True)

    def decide(self, mode, kind, paths=None, options=PERM_OPTIONS, **extra):
        tool_call = {"toolCallId": "tc", "title": "T", "kind": kind}
        if paths is not None:
            tool_call["locations"] = [{"path": p} for p in paths]
            tool_call["content"] = [{"type": "diff", "path": p, "newText": "n", "oldText": "o"} for p in paths]
        tool_call.update(extra)
        return make_permission_policy(mode, self.tmp)({"toolCall": tool_call, "options": options})

    def inside(self, rel):
        return os.path.join(self.tmp, *rel.split("/"))

    def test_factory_rejects_unknown_mode_and_relative_cwd(self):
        with self.assertRaises(ValueError):
            make_permission_policy("admin", self.tmp)
        with self.assertRaises(ACPError):
            make_permission_policy("edit", "relative/dir")

    def test_read_mode_allows_only_read_kinds(self):
        for kind in READ_ALL:
            self.assertEqual(self.decide("read", kind), "allow-once", kind)
        for kind in ("edit", "move", "delete", "execute", "other-thing", None):
            self.assertEqual(self.decide("read", kind, [self.inside("src/a.py")]), "reject-once", kind)

    def test_edit_mode_kinds_with_inside_paths(self):
        for kind in READ_ALL:
            self.assertEqual(self.decide("edit", kind), "allow-once", kind)
        for kind in ("edit", "move"):
            self.assertEqual(self.decide("edit", kind, [self.inside("src/a.py")]), "allow-once", kind)
        for kind in ("delete", "execute", "other-thing", None):
            self.assertEqual(self.decide("edit", kind, [self.inside("src/a.py")]), "reject-once", kind)

    def test_edit_mode_denies_path_outside_cwd_and_missing_paths(self):
        outside_file = os.path.join(self.outside, "x.py")
        self.assertEqual(self.decide("edit", "edit", [outside_file]), "reject-once")
        self.assertEqual(self.decide("edit", "move", [self.inside("src/a.py"), outside_file]), "reject-once")
        self.assertEqual(self.decide("edit", "edit"), "reject-once")  # no path at all
        self.assertEqual(self.decide("edit", "edit", []), "reject-once")
        self.assertEqual(self.decide("edit", "edit", [None]), "reject-once")
        self.assertEqual(self.decide("edit", "edit", [""]), "reject-once")
        self.assertEqual(self.decide("edit", "edit", ["src/a.py", None]), "reject-once")  # one bad entry fails all

    def test_relative_paths_resolve_against_cwd(self):
        self.assertEqual(self.decide("edit", "edit", ["src/a.py"]), "allow-once")
        self.assertEqual(self.decide("edit", "edit", ["../" + os.path.basename(self.outside) + "/x.py"]),
                         "reject-once")  # traversal
        self.assertEqual(self.decide("edit", "edit", ["src/../../" + os.path.basename(self.outside) + "/x.py"]),
                         "reject-once")

    def test_raw_input_path_must_also_be_inside(self):
        outside_file = os.path.join(self.outside, "x.py")
        self.assertEqual(self.decide("edit", "edit", [self.inside("src/a.py")], rawInput={"Path": outside_file}),
                         "reject-once")
        self.assertEqual(self.decide("edit", "edit", [self.inside("src/a.py")],
                                     rawInput={"Path": self.inside("src/a.py")}), "allow-once")

    def test_symlink_escape_is_denied(self):
        link = self.inside("src/link.py")
        target = os.path.join(self.outside, "secret.py")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("x")
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        self.assertEqual(self.decide("edit", "edit", [link]), "reject-once")

    def test_protected_targets_are_denied_case_insensitively(self):
        for rel in (".git/config", ".GIT/config", "src/.git/hooks/pre-commit", ".vault/decisions/d.md",
                    ".Vault/Decisions/d.md", ".vault/tasks/t.md", ".VAULT/TASKS/t.md",
                    ".auto-orchestrator/state.json", "Auto/.Auto-Orchestrator/x"):
            self.assertEqual(self.decide("edit", "edit", [self.inside(rel)]), "reject-once", rel)
            self.assertEqual(self.decide("full", "move", [self.inside(rel)]), "reject-once", rel)

    def test_protected_targets_reached_through_symlink_are_denied(self):
        link = self.inside("src/git-link")
        try:
            os.symlink(self.inside(".git"), link, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        self.assertEqual(self.decide("edit", "edit", [os.path.join(link, "config")]), "reject-once")

    def test_unprotected_lookalikes_are_allowed(self):
        for rel in (".vault/notes/n.md", "src/.gitignore", "src/git/config", "src/vault/decisions.md"):
            self.assertEqual(self.decide("edit", "edit", [self.inside(rel)]), "allow-once", rel)

    def test_full_mode_kinds(self):
        inside = [self.inside("src/a.py")]
        self.assertEqual(self.decide("full", "execute"), "allow-once")
        self.assertEqual(self.decide("full", "execute", [os.path.join(self.outside, "x")]), "allow-once")
        self.assertEqual(self.decide("full", "other-thing"), "allow-once")
        self.assertEqual(self.decide("full", "delete", inside), "allow-once")
        self.assertEqual(self.decide("full", "delete", [os.path.join(self.outside, "x")]), "reject-once")
        self.assertEqual(self.decide("full", "delete"), "reject-once")  # delete without a path
        self.assertEqual(self.decide("full", "edit", [os.path.join(self.outside, "x")]), "reject-once")
        self.assertEqual(self.decide("full", "edit", [self.inside(".git/config")]), "reject-once")
        self.assertEqual(self.decide("full", "move", inside), "allow-once")
        self.assertEqual(self.decide("full", None), "reject-once")  # missing kind is never allowed

    def test_allow_always_and_reject_always_are_never_chosen(self):
        for mode, kind, paths in (("full", "execute", None), ("edit", "read", None),
                                  ("edit", "edit", [os.path.join(self.outside, "x")]), ("read", "edit", None)):
            self.assertIn(self.decide(mode, kind, paths), ("allow-once", "reject-once"))
        only_always = [{"optionId": "allow-always", "kind": "allow_always"},
                       {"optionId": "reject-always", "kind": "reject_always"}]
        self.assertIsNone(self.decide("edit", "edit", [os.path.join(self.outside, "x")], options=only_always))
        self.assertIsNone(self.decide("read", "edit", None, options=only_always))

    def test_is_protected_path_compares_components(self):
        self.assertTrue(is_protected_path(self.inside(".git"), self.tmp))
        self.assertFalse(is_protected_path(self.tmp, self.tmp))
        self.assertFalse(is_protected_path(self.inside("src/a.py"), self.tmp))


class PermissionModeAgentTests(TempDirCase):
    """The policy against the real fake agent subprocess (permission request, client reply, log)."""

    def setUp(self):
        super().setUp()
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="acp-perm-out-"))
        self.addCleanup(shutil.rmtree, self.outside, ignore_errors=True)
        os.makedirs(os.path.join(self.tmp, "src"))
        self.inside_file = os.path.join(self.tmp, "src", "calc.py")

    def test_edit_mode_allows_inside_edit_once(self):
        client, sid = self.ready_session(permission_policy=make_permission_policy("edit", self.tmp))
        outcome = client.prompt(sid, perm_request(kind="edit", paths=[self.inside_file]))
        self.assertIn('"optionId": "allow-once"', outcome["text"])
        entry = client.permission_log[-1]
        self.assertEqual((entry["outcome"], entry["optionId"], entry["optionKind"]),
                         ("selected", "allow-once", "allow_once"))

    def test_edit_mode_rejects_outside_edit_and_never_picks_always(self):
        client, sid = self.ready_session(permission_policy=make_permission_policy("edit", self.tmp))
        outcome = client.prompt(sid, perm_request(kind="edit", paths=[os.path.join(self.outside, "x.py")]))
        self.assertEqual(outcome["text"], "")
        entry = client.permission_log[-1]
        self.assertEqual((entry["optionId"], entry["optionKind"]), ("reject-once", "reject_once"))

    def test_full_mode_execute_is_allowed_once(self):
        client, sid = self.ready_session(permission_policy=make_permission_policy("full", self.tmp))
        outcome = client.prompt(sid, perm_request(kind="execute", title="run tests"))
        self.assertIn('"optionId": "allow-once"', outcome["text"])
        self.assertEqual(client.permission_log[-1]["title"], "run tests")

    def test_default_client_policy_still_rejects_edit(self):
        client, sid = self.ready_session()
        outcome = client.prompt(sid, perm_request(kind="edit", paths=[self.inside_file]))
        self.assertEqual(outcome["text"], "")
        self.assertEqual(client.permission_log[-1]["optionId"], "reject-once")

    def test_protected_write_through_fs_handler_is_refused(self):
        os.makedirs(os.path.join(self.tmp, ".git", "hooks"))
        target = os.path.join(self.tmp, ".git", "hooks", "pre-commit")
        client, sid = self.ready_session()
        outcome = client.prompt(sid, f"WRITE {target}")
        self.assertIn("WRITEERR:-32602", outcome["text"])
        self.assertFalse(os.path.exists(target))

    def test_protected_write_refused_with_writes_enabled(self):
        target = os.path.join(self.tmp, ".vault", "decisions", "d.md")
        os.makedirs(os.path.dirname(target))
        client, sid = self.ready_session(allow_writes=True)
        outcome = client.prompt(sid, f"WRITE {target}")
        self.assertIn("WRITEERR:-32602", outcome["text"])
        self.assertFalse(os.path.exists(target))


class PermissionRunTaskTests(FakeLauncherCase):
    """run_task / main: permission_denials, warnings, errors and exit codes."""

    def setUp(self):
        super().setUp()
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="acp-run-out-"))
        self.addCleanup(shutil.rmtree, self.outside, ignore_errors=True)
        os.makedirs(os.path.join(self.tmp, "src"))
        self.inside_file = os.path.join(self.tmp, "src", "calc.py")
        self.outside_file = os.path.join(self.outside, "calc.py")

    def run_fake(self, prompt, **kwargs):
        kwargs.setdefault("registry", FakeRegistry())
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            return run_task("opencode", "subagent", prompt, root=self.tmp, **kwargs)

    def test_denial_with_empty_text_is_an_error_and_exit_1(self):
        result = self.run_fake(perm_request(kind="edit", paths=[self.outside_file]))
        self.assertEqual(result["text"], "")
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(result["permission_denials"], [{"kind": "edit", "title": "demo tool"}])
        self.assertTrue(result["error"].startswith("agent was denied permission for: "), result["error"])
        self.assertIn("edit (demo tool)", result["error"])
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(any(w.startswith("permission denied for:") for w in result["warnings"]))

    def test_denial_with_text_keeps_text_and_only_warns(self):
        result = self.run_fake(perm_request(kind="edit", paths=[self.outside_file], speak=True))
        self.assertIn("PERM_RESULT:", result["text"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(result["permission_denials"]), 1)
        self.assertTrue(any(w.startswith("permission denied for:") for w in result["warnings"]))

    def test_read_mode_denies_in_cwd_edit(self):
        result = self.run_fake(perm_request(kind="edit", paths=[self.inside_file]), permission_mode="read")
        self.assertEqual(result["permission_denials"], [{"kind": "edit", "title": "demo tool"}])
        self.assertIn("agent was denied permission", result["error"])
        self.assertEqual(result["exit_code"], 1)

    def test_read_mode_allows_read_kind_without_denials(self):
        result = self.run_fake(perm_request(kind="read"), permission_mode="read")
        self.assertIn("PERM_RESULT:", result["text"])
        self.assertEqual(result["permission_denials"], [])
        self.assertIsNone(result["error"])

    def test_read_mode_disables_fs_writes(self):
        target = os.path.join(self.tmp, "written.txt")
        result = self.run_fake(f"WRITE {target}", permission_mode="read")
        self.assertIn("WRITEERR:-32001", result["text"])
        self.assertFalse(os.path.exists(target))

    def test_edit_mode_allows_fs_write_inside_cwd(self):
        target = os.path.join(self.tmp, "written.txt")
        result = self.run_fake(f"WRITE {target}")
        self.assertIn("WRITEOK", result["text"])
        self.assertTrue(os.path.exists(target))

    def test_permission_denials_always_present_and_empty_without_denial(self):
        result = self.run_fake("hello")
        self.assertEqual(result["permission_denials"], [])
        self.assertEqual(result["warnings"], [])
        self.assertIsNone(result["error"])

    def test_end_turn_without_text_or_denial_warns(self):
        result = self.run_fake(perm_request(kind="read", silent=True))
        self.assertEqual(result["text"], "")
        self.assertEqual(result["permission_denials"], [])
        self.assertIsNone(result["error"])
        self.assertIn("agent returned no text", result["warnings"])

    def test_cancelled_turn_with_denial_warns_but_is_not_an_error(self):
        result = {"text": "", "error": None, "exit_code": 0, "stop_reason": "cancelled", "warnings": []}
        _judge_turn(result, [{"kind": "edit", "title": "T"}])
        self.assertIsNone(result["error"])
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(any("permission denied" in w for w in result["warnings"]))

    def test_invalid_permission_mode_raises_before_spawning(self):
        with mock.patch("tools.agent_runner._run_acp") as run_acp, mock.patch("tools.agent_runner._run_cli") as run_cli:
            with self.assertRaises(ValueError):
                self.run_fake("hi", permission_mode="admin")
        run_acp.assert_not_called()
        run_cli.assert_not_called()

    def test_cli_warns_only_for_non_default_mode_and_keeps_argv(self):
        calls = []

        def runner(argv, *, cwd, timeout):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "ok", "")

        default = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                           registry=FakeRegistry(), cli_runner=runner)
        full = run_task("opencode", "subagent", "hi", root=self.tmp, transport="cli",
                        registry=FakeRegistry(), cli_runner=runner, permission_mode="full")
        self.assertEqual(default["warnings"], [])
        self.assertEqual(default["permission_denials"], [])
        self.assertEqual(len(full["warnings"]), 1)
        self.assertIn("not enforced on the CLI transport", full["warnings"][0])
        self.assertEqual(calls, [cli_command("opencode", "m1", "high", "hi")] * 2)

    def test_main_exit_code_follows_denial_error(self):
        buffer = io.StringIO()
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            code = main(["--platform", "opencode", "--root", self.tmp, "--permissions", "edit",
                         perm_request(kind="edit", paths=[self.outside_file])],
                        registry=FakeRegistry(), stdout=buffer)
        self.assertEqual(code, 1)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["exit_code"], 1)
        self.assertEqual(payload["permission_denials"], [{"kind": "edit", "title": "demo tool"}])

    def test_main_rejects_unknown_permission_mode(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit):
                main(["--platform", "opencode", "--permissions", "admin", "hi"], registry=FakeRegistry())


class ApprovalPolicyTests(unittest.TestCase):
    """Approver decisions on synthetic requests: no agent process is started."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="acp-approval-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for sub in (".git", os.path.join(".vault", "decisions"), "src"):
            os.makedirs(os.path.join(self.tmp, sub))
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="acp-approval-out-"))
        self.addCleanup(shutil.rmtree, self.outside, ignore_errors=True)
        self.asked: list[dict] = []

    def approver(self, answer):
        def ask(request):
            self.asked.append(request)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        return ask

    def decide(self, mode, kind, paths=None, approver=None, options=PERM_OPTIONS, **extra):
        tool_call = {"toolCallId": "tc", "title": "T", "kind": kind}
        if paths is not None:
            tool_call["locations"] = [{"path": p} for p in paths]
            tool_call["content"] = [{"type": "diff", "path": p, "newText": "n", "oldText": "o"} for p in paths]
        tool_call.update(extra)
        policy = make_permission_policy(mode, self.tmp, approver=approver)
        return policy({"toolCall": tool_call, "options": options})

    def inside(self, rel):
        return os.path.join(self.tmp, *rel.split("/"))

    def test_ask_without_approver_is_denied(self):
        self.assertEqual(self.decide("edit", "execute"), "reject-once")
        self.assertEqual(self.decide("edit", "edit", [os.path.join(self.outside, "x.py")]), "reject-once")
        self.assertEqual(self.decide("full", "delete"), "reject-once")

    def test_approver_true_allows_once_and_gets_the_request(self):
        outside_file = os.path.join(self.outside, "x.py")
        choice = self.decide("edit", "edit", [outside_file], approver=self.approver(True))
        self.assertEqual(choice, "allow-once")
        self.assertEqual(len(self.asked), 1)
        request = self.asked[0]
        self.assertEqual(request["kind"], "edit")
        self.assertEqual(request["reason"], "outside_project")
        self.assertTrue(request["outside_project"])
        self.assertEqual(request["paths"], [outside_file])

    def test_only_literal_true_allows(self):
        for answer in (False, None, 1, "yes", "true", 0):
            self.assertEqual(self.decide("edit", "execute", approver=self.approver(answer)), "reject-once", repr(answer))

    def test_approver_exception_denies(self):
        self.assertEqual(self.decide("edit", "execute", approver=self.approver(RuntimeError("boom"))), "reject-once")
        self.assertEqual(len(self.asked), 1)

    def test_protected_targets_never_ask(self):
        git_file = self.inside(".git/config")
        decisions_file = self.inside(".vault/decisions/d.md")
        for mode, kind, path in (("edit", "edit", git_file), ("full", "move", decisions_file),
                                 ("full", "delete", git_file), ("read", "edit", git_file),
                                 ("edit", "execute", git_file)):
            choice = self.decide(mode, kind, [path], approver=self.approver(True))
            self.assertEqual(choice, "reject-once", (mode, kind))
        self.assertEqual(self.asked, [], "a protected target was offered for approval")

    def test_protected_targets_can_be_read_without_asking(self):
        for mode in ("read", "edit", "full"):
            choice = self.decide(mode, "read", [self.inside(".vault/decisions/d.md")], approver=self.approver(False))
            self.assertEqual(choice, "allow-once", mode)
        self.assertEqual(self.asked, [])

    def test_read_mode_never_asks(self):
        self.assertEqual(self.decide("read", "edit", [os.path.join(self.outside, "x")], approver=self.approver(True)),
                         "reject-once")
        self.assertEqual(self.decide("read", "execute", approver=self.approver(True)), "reject-once")
        self.assertEqual(self.asked, [])

    def test_edit_mode_asks_for_execute_delete_pathless_unknown_and_missing(self):
        approver = self.approver(True)
        self.assertEqual(self.decide("edit", "execute", approver=approver), "allow-once")
        self.assertEqual(self.decide("edit", "delete", [self.inside("src/a.py")], approver=approver), "allow-once")
        self.assertEqual(self.decide("edit", "edit", approver=approver), "allow-once")  # pathless
        self.assertEqual(self.decide("edit", "other-thing", approver=approver), "allow-once")
        self.assertEqual(self.decide("edit", None, approver=approver), "allow-once")
        self.assertEqual([r["reason"] for r in self.asked],
                         ["command", "delete", "other", "other", "other"])

    def test_edit_mode_inside_edit_does_not_ask(self):
        approver = self.approver(False)
        self.assertEqual(self.decide("edit", "edit", [self.inside("src/a.py")], approver=approver), "allow-once")
        self.assertEqual(self.decide("edit", "move", [self.inside("src/a.py")], approver=approver), "allow-once")
        self.assertEqual(self.asked, [])

    def test_full_mode_asks_only_for_outside_or_pathless_path_changes(self):
        approver = self.approver(True)
        self.assertEqual(self.decide("full", "execute", approver=approver), "allow-once")  # as before: no ask
        self.assertEqual(self.decide("full", "other-thing", approver=approver), "allow-once")
        self.assertEqual(self.decide("full", "delete", [self.inside("src/a.py")], approver=approver), "allow-once")
        self.assertEqual(self.asked, [])
        self.assertEqual(self.decide("full", "delete", [os.path.join(self.outside, "x")], approver=approver),
                         "allow-once")
        self.assertEqual(self.decide("full", "edit", approver=approver), "allow-once")  # pathless
        self.assertEqual([r["reason"] for r in self.asked], ["delete", "other"])
        self.assertEqual(self.decide("full", None, approver=approver), "reject-once")  # missing kind: never asks
        self.assertEqual(len(self.asked), 2)

    def test_request_dict_has_every_key_and_reasons(self):
        self.decide("edit", "execute", approver=self.approver(False), title="python3 -m unittest")
        request = self.asked[-1]
        self.assertEqual(set(request), {"kind", "title", "command", "command_truncated", "paths", "reason",
                                        "outside_project", "diff"})
        self.assertEqual(request["command"], "python3 -m unittest")  # title used when kind is execute
        self.assertFalse(request["command_truncated"])
        self.assertEqual(request["reason"], "command")
        self.assertFalse(request["outside_project"])

    def test_command_from_raw_input_and_truncation(self):
        long_command = "x" * (APPROVAL_TEXT_LIMIT + 50)
        self.decide("edit", "execute", approver=self.approver(False), title="short title",
                    rawInput={"command": long_command})
        request = self.asked[-1]
        self.assertEqual(len(request["command"]), APPROVAL_TEXT_LIMIT)
        self.assertTrue(request["command_truncated"])
        self.decide("edit", "execute", approver=self.approver(False), title="t", rawInput={"command": "ls"})
        self.assertEqual(self.asked[-1]["command"], "ls")
        self.assertFalse(self.asked[-1]["command_truncated"])

    def test_non_execute_request_has_no_command_and_long_title_is_capped(self):
        self.decide("edit", "edit", [os.path.join(self.outside, "x")], approver=self.approver(False),
                    title="T" * (APPROVAL_TEXT_LIMIT + 10))
        request = self.asked[-1]
        self.assertIsNone(request["command"])
        self.assertFalse(request["command_truncated"])
        self.assertEqual(len(request["title"]), APPROVAL_TEXT_LIMIT)

    def test_diffs_are_capped_in_size_and_count(self):
        big = "y" * (APPROVAL_DIFF_TEXT_LIMIT + 5)
        tool_call_content = [{"type": "diff", "path": self.inside("src/a.py"), "oldText": None, "newText": big}]
        tool_call_content += [{"type": "diff", "path": self.inside("src/a.py"), "newText": "n", "oldText": "o"}
                              for _ in range(APPROVAL_DIFF_LIMIT + 5)]
        policy = make_permission_policy("edit", self.tmp, approver=self.approver(False))
        policy({"toolCall": {"toolCallId": "tc", "title": "T", "kind": "edit",
                             "locations": [{"path": os.path.join(self.outside, "x")}],
                             "content": tool_call_content},
                "options": PERM_OPTIONS})
        diffs = self.asked[-1]["diff"]
        self.assertEqual(len(diffs), APPROVAL_DIFF_LIMIT)
        self.assertEqual(diffs[0]["old_text"], "")
        self.assertEqual(len(diffs[0]["new_text"]), APPROVAL_DIFF_TEXT_LIMIT)
        self.assertTrue(diffs[0]["truncated"])
        self.assertEqual(diffs[1]["new_text"], "n")
        self.assertFalse(diffs[1]["truncated"])
        self.assertEqual(set(diffs[1]), {"path", "old_text", "new_text", "truncated"})

    def test_only_allow_once_or_reject_once_are_ever_chosen(self):
        self.assertEqual(self.decide("edit", "execute", approver=self.approver(True)), "allow-once")
        only_always = [{"optionId": "allow-always", "kind": "allow_always"},
                       {"optionId": "reject-always", "kind": "reject_always"}]
        self.assertIsNone(self.decide("edit", "execute", approver=self.approver(True), options=only_always))
        self.assertIsNone(self.decide("edit", "execute", approver=self.approver(False), options=only_always))


class ApprovalAgentTests(TempDirCase):
    """An approver answering permission requests from the real fake agent process."""

    def test_approver_allow_completes_execute_request(self):
        asked: list[dict] = []

        def approver(request):
            asked.append(request)
            return True

        client, sid = self.ready_session(permission_policy=make_permission_policy("edit", self.tmp, approver=approver))
        outcome = client.prompt(sid, perm_request(kind="execute", title="python3 -m unittest"))
        self.assertIn('"optionId": "allow-once"', outcome["text"])
        self.assertEqual(asked[0]["command"], "python3 -m unittest")
        self.assertEqual(client.permission_log[-1]["optionKind"], "allow_once")

    def test_approver_deny_leaves_no_text(self):
        client, sid = self.ready_session(
            permission_policy=make_permission_policy("edit", self.tmp, approver=lambda request: False))
        outcome = client.prompt(sid, perm_request(kind="execute", title="rm -rf /tmp/x"))
        self.assertEqual(outcome["text"], "")
        self.assertEqual(client.permission_log[-1]["optionKind"], "reject_once")


class ApprovalRunTaskTests(IsolatedRunCase):
    """run_task passes the approver to the ACP policy, and a pending approver never outlives the run."""

    def run_fake(self, prompt, **kwargs):
        kwargs.setdefault("registry", FakeRegistry())
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"opencode": fake_argv()}):
            return run_task("opencode", "subagent", prompt, root=self.tmp, **kwargs)

    def test_run_task_approver_allows_execute(self):
        asked: list[dict] = []
        result = self.run_fake(perm_request(kind="execute", title="run tests"),
                               approver=lambda request: asked.append(request) or True)
        self.assertIn('"optionId": "allow-once"', result["text"])
        self.assertEqual(result["permission_denials"], [])
        self.assertEqual(asked[0]["command"], "run tests")

    def test_run_task_without_approver_still_denies(self):
        result = self.run_fake(perm_request(kind="execute", title="run tests"))
        self.assertEqual(result["text"], "")
        self.assertIsNotNone(result["error"])

    def test_run_task_approver_exception_denies(self):
        def broken(request):
            raise RuntimeError("approval store down")
        result = self.run_fake(perm_request(kind="execute", title="run tests"), approver=broken)
        self.assertEqual(result["text"], "")

    def test_pending_approver_is_released_when_the_run_ends(self):
        hold = threading.Event()
        self.addCleanup(hold.set)
        started = threading.Event()

        def blocking(request):
            started.set()
            hold.wait(30)
            return True

        before = {t for t in threading.enumerate() if t.name.startswith("acp-handler")}
        result = self.run_fake(perm_request(kind="execute", title="sleep"), approver=blocking, timeout=1.0)
        self.assertTrue(started.is_set(), "the approver was never asked")
        self.assertEqual(result["text"], "")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            busy = [t for t in threading.enumerate()
                    if t.name.startswith("acp-handler") and t.is_alive() and t not in before]
            if not busy:
                break
            time.sleep(0.05)
        self.assertEqual(busy, [], "a pool thread stayed blocked on a pending approver")


class CodexPermissionArgvTests(FakeLauncherCase):
    """The codex sandbox flags reach resolve_plan, --dry-run and the real CLI run alike."""

    def test_resolve_plan_and_dry_run_share_argv(self):
        for mode in PERMISSION_MODES:
            plan = resolve_plan("codex", "subagent", "P", root=self.tmp, transport="cli",
                                registry=FakeRegistry(), permission_mode=mode)
            self.assertEqual(plan["argv"], cli_command("codex", "m1", "high", "P", mode))
        out = io.StringIO()
        main(["--platform", "codex", "--root", self.tmp, "--transport", "cli", "--dry-run",
              "--permissions", "read", "P"], registry=FakeRegistry(), stdout=out)
        self.assertEqual(json.loads(out.getvalue())["argv"], cli_command("codex", "m1", "high", "P", "read"))

    def test_real_run_passes_the_same_argv(self):
        calls = []

        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        run_task("codex", "subagent", "P", root=self.tmp, transport="cli", registry=FakeRegistry(),
                 cli_runner=runner, permission_mode="read")
        self.assertEqual(calls, [cli_command("codex", "m1", "high", "P", "read")])

    def test_warning_only_where_mode_is_not_enforced(self):
        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            return subprocess.CompletedProcess(argv, 0, "", "")

        cases = [("codex", "read", False), ("codex", "edit", False), ("codex", "full", True),
                 ("claude", "read", True), ("claude", "edit", False)]
        for platform, mode, warned in cases:
            result = run_task(platform, "subagent", "P", root=self.tmp, transport="cli",
                              registry=FakeRegistry(), cli_runner=runner, permission_mode=mode)
            has_warning = any("not enforced on the CLI transport" in w for w in result["warnings"])
            self.assertEqual(has_warning, warned, (platform, mode))


class CodexScratchTests(FakeLauncherCase):
    """codex + edit: a private temp dir for the run, removed on every path."""

    def run_codex(self, mode, runner, **kwargs):
        return run_task("codex", "subagent", "P", root=self.tmp, transport="cli", registry=FakeRegistry(),
                        cli_runner=runner, permission_mode=mode, **kwargs)

    def test_edit_gets_private_temp_dir_removed_after_success(self):
        seen = {}

        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            seen["env"] = dict(env)
            seen["existed"] = os.path.isdir(env["TMPDIR"])
            return subprocess.CompletedProcess(argv, 0, "", "")

        result = self.run_codex("edit", runner)
        self.assertIsNone(result["error"])
        self.assertTrue(seen["existed"])
        scratch = seen["env"]["TMPDIR"]
        self.assertEqual(seen["env"]["TMP"], scratch)
        self.assertEqual(seen["env"]["TEMP"], scratch)
        self.assertEqual(seen["env"]["TMPPREFIX"], os.path.join(scratch, "zsh"))
        self.assertEqual(scratch, os.path.realpath(scratch))
        self.assertTrue(os.path.basename(scratch).startswith("ao-codex-"))
        self.assertIn("PATH", seen["env"])  # os.environ is the base
        self.assertFalse(os.path.exists(scratch))

    def test_temp_dir_removed_on_nonzero_exit(self):
        seen = {}

        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            seen["scratch"] = env["TMPDIR"]
            return subprocess.CompletedProcess(argv, 3, "", "boom")

        result = self.run_codex("edit", runner)
        self.assertEqual(result["error"], "boom")
        self.assertFalse(os.path.exists(seen["scratch"]))

    def test_temp_dir_removed_when_runner_times_out(self):
        seen = {}

        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            seen["scratch"] = env["TMPDIR"]
            self.assertTrue(os.path.isdir(seen["scratch"]))
            raise subprocess.TimeoutExpired(argv, timeout)

        result = self.run_codex("edit", runner, timeout=3)
        self.assertIn("timed out", result["error"])
        self.assertFalse(os.path.exists(seen["scratch"]))

    def test_caller_env_kept_but_temp_names_overridden(self):
        seen = {}

        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            seen["env"] = dict(env)
            return subprocess.CompletedProcess(argv, 0, "", "")

        self.run_codex("edit", runner, env={"TMPDIR": "/caller-tmp", "AO_KEEP": "1"})
        self.assertEqual(seen["env"]["AO_KEEP"], "1")
        self.assertNotEqual(seen["env"]["TMPDIR"], "/caller-tmp")
        self.assertTrue(os.path.basename(seen["env"]["TMPDIR"]).startswith("ao-codex-"))

    def test_env_stays_none_for_other_modes_and_platforms(self):
        seen = []

        def runner(argv, *, cwd, timeout, env=None, cancel_event=None):
            seen.append(env)
            return subprocess.CompletedProcess(argv, 0, "", "")

        for platform, mode in (("codex", "read"), ("codex", "full"), ("claude", "edit"), ("opencode", "edit")):
            run_task(platform, "subagent", "P", root=self.tmp, transport="cli", registry=FakeRegistry(),
                     cli_runner=runner, permission_mode=mode)
        self.assertEqual(seen, [None, None, None, None])


class StubACP:
    """Stands in for ACPClient inside run_task: records env, argv, prompts and ordered calls.

    session/new answers from ``session``; set_config answers with ``set_config_reply(stub, config_id, value)``
    when that is set, else echoes the value back as the option's currentValue.
    """

    instances: list = []
    session: dict = {}
    on_prompt = None  # optional callable(stub, text) -> outcome dict
    set_config_reply = None  # optional callable(stub, config_id, value) -> dict (may raise ACPError)

    def __init__(self, argv, *, cwd, env=None, on_update=None, permission_policy=None, allow_writes=True):
        self.argv = list(argv)
        self.env = env
        self.returncode = 0
        self.permission_log: list[dict] = []
        self.applied_models: dict = {}
        self.prompts: list[str] = []
        self.prompt_dir_existed = None
        self.events: list = []  # ("model", v) | ("effort", v) | ("config", id, v) | ("prompt", text)
        type(self).instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def initialize(self):
        return {}

    def new_session(self, cwd, timeout=None):
        return dict(type(self).session)

    def set_model(self, session_id, model):
        self.events.append(("model", model))
        self.applied_models[session_id] = model
        return True

    def set_effort(self, session_id, effort):
        self.events.append(("effort", effort))
        return True

    def set_config(self, session_id, config_id, value):
        self.events.append(("config", config_id, value))
        if type(self).set_config_reply is not None:
            return type(self).set_config_reply(self, config_id, value)
        return {"configOptions": [{"id": config_id, "currentValue": value}]}

    def cancel(self, session_id):
        pass

    def prompt(self, session_id, text, timeout=None):
        self.prompts.append(text)
        self.events.append(("prompt", text))
        scratch = (self.env or {}).get("TMPDIR")
        self.prompt_dir_existed = bool(scratch) and os.path.isdir(scratch)
        if type(self).on_prompt is not None:
            return type(self).on_prompt(self, text)
        return {"stopReason": "end_turn", "text": "done", "usage": None}


class CodexAcpSandboxTests(IsolatedRunCase):
    """codex over ACP: sandbox env per mode, CODEX_CONFIG, session mode check, denial vs cancel."""

    def setUp(self):
        super().setUp()
        StubACP.instances = []
        StubACP.session = {}
        StubACP.on_prompt = None
        for patcher in (
            mock.patch("tools.agent_runner.ACPClient", StubACP),
            mock.patch("tools.agent_runner.acp_command", side_effect=lambda platform, **kw: ["stub-acp", platform]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_codex(self, mode, session=None, platform="codex", **kwargs):
        if session is None:
            session = {"sessionId": "sess-1", "modes": {"currentModeId": CODEX_ACP_MODE.get(mode, "agent")}}
        StubACP.session = session
        return run_task(platform, "subagent", "P", root=self.tmp, registry=FakeRegistry(),
                        permission_mode=mode, **kwargs)

    def test_edit_env_and_temp_dir_gone_after_success(self):
        result = self.run_codex("edit")
        self.assertIsNone(result["error"])
        self.assertEqual(result["transport"], "acp")
        stub = StubACP.instances[0]
        self.assertEqual(stub.env["INITIAL_AGENT_MODE"], "workspace-write")
        config = json.loads(stub.env["CODEX_CONFIG"])
        self.assertIs(config["sandbox_workspace_write"]["exclude_slash_tmp"], True)
        scratch = stub.env["TMPDIR"]
        self.assertTrue(os.path.basename(scratch).startswith("ao-codex-"))
        self.assertEqual(scratch, os.path.realpath(scratch))
        self.assertEqual(stub.env["TMP"], scratch)
        self.assertEqual(stub.env["TEMP"], scratch)
        self.assertEqual(stub.env["TMPPREFIX"], os.path.join(scratch, "zsh"))
        self.assertTrue(stub.prompt_dir_existed)
        self.assertEqual(stub.prompts, ["P"])
        self.assertFalse(os.path.exists(scratch))

    def test_read_is_read_only_and_has_no_temp_dir(self):
        result = self.run_codex("read")
        self.assertIsNone(result["error"])
        stub = StubACP.instances[0]
        self.assertEqual(stub.env["INITIAL_AGENT_MODE"], "read-only")
        self.assertEqual(stub.env.get("TMPDIR"), os.environ.get("TMPDIR"))
        self.assertEqual(stub.env.get("CODEX_CONFIG"), os.environ.get("CODEX_CONFIG"))
        self.assertEqual(stub.prompts, ["P"])

    def test_full_leaves_env_unchanged(self):
        result = self.run_codex("full")
        self.assertIsNone(result["error"])
        self.assertIsNone(StubACP.instances[0].env)
        self.assertEqual(StubACP.instances[0].prompts, ["P"])

    def test_caller_codex_config_is_merged_not_replaced(self):
        caller = json.dumps({"model": "x",
                             "sandbox_workspace_write": {"writable_roots": ["extra"], "exclude_slash_tmp": False}})
        self.run_codex("edit", env={"CODEX_CONFIG": caller})
        config = json.loads(StubACP.instances[0].env["CODEX_CONFIG"])
        self.assertEqual(config["model"], "x")
        self.assertEqual(config["sandbox_workspace_write"], {"writable_roots": ["extra"], "exclude_slash_tmp": True})

    def test_codex_config_from_os_environ_when_caller_has_none(self):
        with mock.patch.dict(os.environ, {"CODEX_CONFIG": json.dumps({"keep": 1})}):
            self.run_codex("edit")
        config = json.loads(StubACP.instances[0].env["CODEX_CONFIG"])
        self.assertEqual(config["keep"], 1)
        self.assertIs(config["sandbox_workspace_write"]["exclude_slash_tmp"], True)

    def test_invalid_codex_config_is_an_error_and_nothing_starts(self):
        for raw in ("[1, 2]", "not json", json.dumps({"sandbox_workspace_write": "x"})):
            StubACP.instances = []
            result = self.run_codex("edit", env={"CODEX_CONFIG": raw})
            self.assertIn("CODEX_CONFIG", result["error"], raw)
            self.assertEqual(StubACP.instances, [], raw)

    def test_temp_dir_gone_after_agent_error_and_after_cancel(self):
        def crash(stub, text):
            raise ACPError("agent crashed")

        StubACP.on_prompt = crash
        result = self.run_codex("edit")
        self.assertEqual(result["error"], "agent crashed")
        self.assertFalse(os.path.exists(StubACP.instances[0].env["TMPDIR"]))

        cancel = threading.Event()

        def cancelled(stub, text):
            cancel.set()
            return {"stopReason": "cancelled", "text": "", "usage": None}

        StubACP.on_prompt = cancelled
        StubACP.instances = []
        result = self.run_codex("edit", cancel_event=cancel)
        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertIsNone(result["error"])
        self.assertFalse(os.path.exists(StubACP.instances[0].env["TMPDIR"]))

    def test_mode_mismatch_or_missing_mode_never_sends_the_prompt(self):
        cases = [
            {"sessionId": "sess-1", "modes": {"currentModeId": "agent"}},
            {"sessionId": "sess-1"},
            {"sessionId": "sess-1", "configOptions": [{"id": "mode", "category": "mode", "currentValue": "agent"}]},
            {"sessionId": "sess-1", "modes": {"currentModeId": "workspace-write"},
             "configOptions": [{"id": "mode", "currentValue": "read-only"}]},
        ]
        for session in cases:
            StubACP.instances = []
            result = self.run_codex("edit", session=session)
            self.assertIn("did not apply the sandbox mode 'workspace-write'", result["error"], session)
            self.assertEqual(StubACP.instances[0].prompts, [], session)
            self.assertFalse(os.path.exists(StubACP.instances[0].env["TMPDIR"]))

    def test_config_option_reporting_the_mode_is_accepted(self):
        session = {"sessionId": "sess-1",
                   "configOptions": [{"id": "mode", "category": "mode", "currentValue": "workspace-write"}]}
        result = self.run_codex("edit", session=session)
        self.assertIsNone(result["error"])
        self.assertEqual(StubACP.instances[0].prompts, ["P"])

    def test_denied_turn_ended_as_cancelled_is_an_error_not_a_cancel(self):
        def denied(stub, text):
            stub.permission_log.append({"optionKind": "reject_once", "outcome": "selected",
                                        "toolKind": "edit", "title": "write /outside"})
            return {"stopReason": "cancelled", "text": "", "usage": None}

        StubACP.on_prompt = denied
        result = self.run_codex("edit")
        self.assertEqual(result["stop_reason"], "denied")
        self.assertEqual(result["error"], "agent was denied permission for: edit (write /outside)")
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(result["permission_denials"]), 1)

    def test_genuine_cancel_with_a_denial_stays_cancelled(self):
        cancel = threading.Event()

        def cancelled(stub, text):
            stub.permission_log.append({"optionKind": "reject_once", "outcome": "selected",
                                        "toolKind": "edit", "title": "write /outside"})
            cancel.set()
            return {"stopReason": "cancelled", "text": "", "usage": None}

        StubACP.on_prompt = cancelled
        result = self.run_codex("edit", cancel_event=cancel)
        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertIsNone(result["error"])

    def test_cancelled_without_denial_or_cancel_is_unchanged(self):
        StubACP.on_prompt = lambda stub, text: {"stopReason": "cancelled", "text": "", "usage": None}
        result = self.run_codex("edit")
        self.assertEqual(result["stop_reason"], "cancelled")
        self.assertIsNone(result["error"])

    def test_other_platforms_over_acp_keep_env_none(self):
        for platform in ("opencode", "claude"):
            StubACP.instances = []
            result = self.run_codex("edit", platform=platform, isolate=False)
            self.assertIsNone(result["error"], platform)
            self.assertIsNone(StubACP.instances[0].env, platform)


class ClaudeAcpModeTests(IsolatedRunCase):
    """claude over ACP: switched to manual ("default") mode after model and effort, before the prompt."""

    def setUp(self):
        super().setUp()
        StubACP.instances = []
        StubACP.session = {"sessionId": "sess-1", "modes": {"currentModeId": "auto"}}
        StubACP.on_prompt = None
        StubACP.set_config_reply = None
        for patcher in (
            mock.patch("tools.agent_runner.ACPClient", StubACP),
            mock.patch("tools.agent_runner.acp_command", side_effect=lambda platform, **kw: ["stub-acp", platform]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_task_stub(self, platform, mode, effort="high", **kwargs):
        return run_task(platform, "subagent", "P", root=self.tmp, registry=FakeRegistry(effort=effort),
                        permission_mode=mode, **kwargs)

    def test_switched_after_model_and_effort_and_before_prompt_in_every_mode(self):
        for mode in ("read", "edit", "full"):
            StubACP.instances = []
            result = self.run_task_stub("claude", mode)
            self.assertIsNone(result["error"], mode)
            self.assertEqual(result["transport"], "acp", mode)
            self.assertEqual(StubACP.instances[0].events, [
                ("model", "m1"), ("effort", "high"), ("config", "mode", "default"), ("prompt", "P"),
            ], mode)
            self.assertEqual(StubACP.instances[0].prompts, ["P"], mode)

    def test_switch_follows_model_when_no_effort_is_requested(self):
        result = self.run_task_stub("claude", "edit", effort=None)
        self.assertIsNone(result["error"])
        self.assertEqual(StubACP.instances[0].events, [
            ("model", "m1"), ("config", "mode", "default"), ("prompt", "P"),
        ])

    def test_set_config_error_means_no_prompt(self):
        def refused(stub, config_id, value):
            raise ACPError("unknown config option")

        StubACP.set_config_reply = refused
        result = self.run_task_stub("claude", "edit")
        self.assertIn("Claude ACP adapter did not switch to manual permission mode", result["error"])
        self.assertIn("unknown config option", result["error"])
        self.assertIn("prompt not sent", result["error"])
        self.assertEqual(StubACP.instances[0].prompts, [])

    def test_answer_not_reporting_default_means_no_prompt(self):
        replies = [
            {"configOptions": []},
            {"configOptions": [{"id": "mode", "category": "mode", "currentValue": "auto"}]},
            {"configOptions": [{"id": "mode", "currentValue": "acceptEdits"}, {"id": "model", "currentValue": "m1"}]},
            {"modes": {"currentModeId": "auto"}},
            {},
        ]
        for reply in replies:
            StubACP.instances = []
            StubACP.set_config_reply = lambda stub, config_id, value, reply=reply: dict(reply)
            result = self.run_task_stub("claude", "full")
            self.assertIn("did not switch to manual permission mode", result["error"], reply)
            self.assertIn("prompt not sent", result["error"], reply)
            self.assertEqual(StubACP.instances[0].prompts, [], reply)

    def test_answer_reporting_default_is_accepted(self):
        StubACP.set_config_reply = lambda stub, config_id, value: {
            "configOptions": [{"id": "mode", "category": "mode", "currentValue": "default"}]}
        result = self.run_task_stub("claude", "edit")
        self.assertIsNone(result["error"])
        self.assertEqual(StubACP.instances[0].prompts, ["P"])

    def test_codex_opencode_antigravity_never_switch_the_mode(self):
        for platform in ("codex", "opencode", "antigravity"):
            StubACP.instances = []
            StubACP.session = {"sessionId": "sess-1", "modes": {"currentModeId": CODEX_ACP_MODE["edit"]}}
            result = self.run_task_stub(platform, "edit", isolate=False)
            self.assertEqual(result["transport"], "acp", platform)
            self.assertIsNone(result["error"], platform)
            self.assertEqual(StubACP.instances[0].prompts, ["P"], platform)
            self.assertNotIn("config", [event[0] for event in StubACP.instances[0].events], platform)


class ClaudeAcpFakeAgentTests(IsolatedRunCase):
    """The fake agent in ``claude`` mode starts in auto; the switch makes its requests reach the policy."""

    def setUp(self):
        super().setUp()
        self.outside = os.path.realpath(tempfile.mkdtemp(prefix="acp-claude-out-"))
        self.addCleanup(shutil.rmtree, self.outside, ignore_errors=True)

    def run_claude(self, prompt, mode):
        with mock.patch.dict(acp_client.AGENT_COMMANDS, {"claude": fake_argv("claude")}):
            return run_task("claude", "subagent", prompt, root=self.tmp, registry=FakeRegistry(), permission_mode=mode)

    def test_outside_edit_is_asked_and_denied_in_every_mode(self):
        target = os.path.join(self.outside, "x.txt")
        prompt = "PERMREQ " + json.dumps({"kind": "edit", "paths": [target], "rawPath": target})
        for mode in ("read", "edit", "full"):
            result = self.run_claude(prompt, mode)
            self.assertNotIn("AUTO_APPROVED", result["text"], mode)
            self.assertEqual(len(result["permission_denials"]), 1, mode)

    def test_inside_edit_is_allowed_by_the_policy_in_edit_mode(self):
        target = os.path.join(self.tmp, "inside.txt")
        prompt = "PERMREQ " + json.dumps({"kind": "edit", "paths": [target], "rawPath": target})
        result = self.run_claude(prompt, "edit")
        self.assertIsNone(result["error"])
        self.assertIn("PERM_RESULT:", result["text"])
        self.assertNotIn("AUTO_APPROVED", result["text"])
        self.assertEqual(result["permission_denials"], [])

    def test_plain_prompt_completes_after_the_switch(self):
        result = self.run_claude("hello", "edit")
        self.assertIsNone(result["error"])
        self.assertEqual(result["text"], "chunk-1 chunk-2")


if __name__ == "__main__":
    unittest.main()
