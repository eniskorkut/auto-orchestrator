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
    acp_command,
    default_permission_policy,
    resolve_argv,
)
from tools.agent_runner import (
    _default_cli_runner,
    _merge_env,
    cli_command,
    find_user_opencode_config,
    isolated_opencode_env,
    main,
    parse_jsonc,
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

    def test_cursor_requires_acp_in_help(self):
        found = lambda name: "/bin/agent"  # noqa: E731
        self.assertIsNone(acp_command("cursor", which=found, help_probe=lambda b: "Usage: agent [options]"))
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
        self.assertEqual(
            cli_command("codex", "M", "high", "P"),
            ["codex", "exec", "--json", "-m", "M", "-c", "model_reasoning_effort=high", "P"],
        )
        self.assertEqual(cli_command("codex", "M", None, "P"), ["codex", "exec", "--json", "-m", "M", "P"])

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


class RunTaskTests(IsolatedRunCase):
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
            {"$schema", "provider", "model", "small_model", "disabled_providers", "enabled_providers"},
        )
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
            self.assertEqual(json.load(handle), {})

    def test_source_that_is_not_an_object_raises(self):
        source = self.write_source("[1, 2]")
        with self.assertRaises(ValueError):
            isolated_opencode_env(home=self.tmp, source_config=source)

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


if __name__ == "__main__":
    unittest.main()
