"""Contract tests for the V7.3 managed execution adapters.

OpenCode tests use a fake ``opencode`` executable (a Python script) that emits
the verified JSONL shapes. Codex tests use a fake ``app-server`` speaking
bounded JSON-RPC over stdin/stdout. Neither claims live provider coverage; the
single live OpenCode test is skipped unless ``AO_LIVE_OPENCODE=1``.

Windows: the fake Codex is started through a real ``codex.cmd`` launcher (the
npm shape: cmd.exe with a Python child). A native ``opencode.exe`` cannot be
built with the standard library, so the OpenCode fake keeps its shebang file
and the test replaces ``argv[0]`` with ``[sys.executable, script]`` in a
``subprocess.Popen`` wrapper. That proves the adapter's Windows handling of the
process, pipes, environment and process tree. It does NOT prove that a real
``opencode.exe`` starts, reads its prompt from argv, or streams the same JSONL.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tools.managed_exec import (
    MAX_TEXT,
    CodexAdapter,
    ManagedError,
    OpenCodeAdapter,
    adapter_for,
    sanitized_environment,
)


_IS_WINDOWS = os.name == "nt"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_INJECTION_PROMPT = 'hello "& echo INJECTED>pwned.txt & rem "'


FAKE_OPENCODE = r'''#!{python}
import json
import os
import subprocess
import sys
import time


def emit(value):
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()


mode = os.environ.get("FAKE_OPENCODE_MODE", "success")
log_path = os.environ.get("FAKE_OPENCODE_ARGV_LOG")
argv = sys.argv[1:]
if log_path:
    with open(log_path, "w", encoding="utf-8") as handle:
        json.dump(argv, handle)
prompt = argv[-1] if argv else ""
session = "ses_fake_new"
if "--session" in argv:
    index = argv.index("--session")
    if index + 1 < len(argv):
        session = argv[index + 1]
if mode == "resume":
    session = "ses_fake_resumed"

# Deliberately echo the prompt to stderr: the adapter must redact it.
sys.stderr.write("fake stderr echo: " + prompt + "\n")
sys.stderr.flush()

if mode == "nonzero":
    emit({{"type": "step_start", "sessionID": session,
          "part": {{"type": "step-start", "sessionID": session}}}})
    emit({{"type": "text", "sessionID": session,
          "part": {{"type": "text", "text": "partial"}}}})
    emit({{"type": "step_finish", "sessionID": session,
          "part": {{"cost": 0.0001,
                    "tokens": {{"input": 1, "output": 1}}}}}})
    sys.exit(7)

if mode == "error":
    emit({{"type": "step_start", "sessionID": session,
          "part": {{"type": "step-start", "sessionID": session}}}})
    emit({{"type": "error", "sessionID": session,
          "error": {{"type": "provider_error",
                     "message": "provider rejected: " + prompt}}}})
    sys.exit(0)

if mode in ("cancel", "cancel_grand"):
    if mode == "cancel_grand":
        # A real grandchild that inherits the stdout pipe, like a tool process.
        grandchild = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"])
        with open(os.environ["FAKE_OPENCODE_PID_FILE"], "w", encoding="utf-8") as handle:
            handle.write(str(grandchild.pid))
    emit({{"type": "step_start", "sessionID": session,
          "part": {{"type": "step-start", "sessionID": session}}}})
    time.sleep(60)
    sys.exit(0)

emit({{"type": "step_start", "sessionID": session,
      "part": {{"type": "step-start", "sessionID": session}}}})
emit({{"type": "tool_use", "sessionID": session,
      "part": {{"id": "call_1", "sessionID": session, "type": "tool",
               "tool": "write",
               "state": {{"status": "completed",
                         "input": {{"path": "/tmp/secret", "content": prompt}},
                         "output": "wrote " + prompt,
                         "metadata": {{"rawInput": prompt}},
                         "time": {{"start": 1000, "end": 1250}}}}}}}})
emit({{"type": "tool_use", "sessionID": session,
      "part": {{"id": "call_2", "sessionID": session, "type": "tool",
               "tool": "read",
               "state": {{"status": "completed",
                         "input": {{"command": "cat SECRET_COMMAND"}},
                         "time": {{"start": 1300, "end": 1320}}}}}}}})
emit({{"type": "step_finish", "sessionID": session,
      "part": {{"cost": 0.0014,
                "tokens": {{"input": 100, "output": 20, "reasoning": 5,
                          "cache": {{"read": 10, "write": 2}}}}}}}})
emit({{"type": "step_finish", "sessionID": session,
      "part": {{"cost": 0.0006,
                "tokens": {{"input": 50, "output": 10, "reasoning": 0,
                          "cache": {{"read": 4, "write": 0}}}}}}}})
final_text = "FINAL_OK " + prompt if mode == "echo_text" else "FINAL_OK"
emit({{"type": "text", "sessionID": session,
      "part": {{"type": "text", "text": final_text}}}})
time.sleep(0.02)
'''


FAKE_CODEX = r'''#!{python}
import json
import os
import sys
import time


mode = os.environ.get("FAKE_CODEX_MODE", "success")
log_path = os.environ.get("FAKE_CODEX_METHOD_LOG")
pid_path = os.environ.get("FAKE_CODEX_PID_FILE")
thread_id = "th_fake_1"
turn_id = "tu_fake_1"

if pid_path:
    # Tests read this to find the fake's own process (the launcher's child).
    with open(pid_path, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))


def emit(value):
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def log_method(method):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(str(method) + "\n")


def respond(message_id, result):
    emit({{"jsonrpc": "2.0", "id": message_id, "result": result}})


def notify(method, params):
    emit({{"jsonrpc": "2.0", "method": method, "params": params}})


for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    message = json.loads(raw)
    method = message.get("method")
    message_id = message.get("id")
    if message_id is None:
        continue
    log_method(method)
    if method == "initialize":
        env_path = os.environ.get("FAKE_CODEX_ENV_LOG")
        if env_path:
            with open(env_path, "w", encoding="utf-8") as handle:
                json.dump(dict(os.environ), handle)
        if mode == "init_error":
            emit({{"jsonrpc": "2.0", "id": message_id,
                  "error": {{"code": -32000, "message": "init boom"}}}})
        else:
            respond(message_id, {{"userAgent": "fake-codex/0.0"}})
    elif method == "thread/start":
        if mode == "start_fail_hold":
            emit({{"jsonrpc": "2.0", "id": message_id,
                  "error": {{"code": -32000, "message": "thread boom"}}}})
        else:
            respond(message_id, {{"thread": {{"id": thread_id}}}})
    elif method == "thread/resume":
        params = message.get("params") or {{}}
        respond(message_id,
                {{"thread": {{"id": params.get("threadId", thread_id)}}}})
    elif method == "turn/start":
        respond(message_id, {{"turn": {{"id": turn_id}}}})
        if mode == "success":
            notify("item/started", {{
                "threadId": thread_id, "turnId": turn_id,
                "item": {{"id": "cmd_fake_1", "type": "commandExecution"}}}})
            notify("thread/tokenUsage/updated", {{
                "threadId": thread_id, "turnId": turn_id,
                "tokenUsage": {{"total": {{
                    "inputTokens": 100, "outputTokens": 20,
                    "reasoningOutputTokens": 5, "cachedInputTokens": 7,
                    "cacheWriteInputTokens": 3, "totalTokens": 135
                }}}}}})
            notify("turn/completed", {{
                "threadId": thread_id, "turnId": turn_id,
                "turn": {{"id": turn_id, "status": "completed",
                          "output": "DONE_CODEX"}}}})
        elif mode == "script":
            # Replays the notifications listed in a JSON file the test wrote.
            with open(os.environ["FAKE_CODEX_SCRIPT"], encoding="utf-8") as handle:
                for step_method, step_params in json.load(handle):
                    notify(step_method, step_params)
        elif mode == "unknown":
            notify("vendor/unknown", {{"note": "ignored"}})
            notify("turn/completed", {{
                "threadId": thread_id, "turnId": turn_id,
                "turn": {{"id": turn_id, "status": "completed",
                          "output": "DONE_CODEX"}}}})
        elif mode == "crash":
            sys.exit(9)
        elif mode == "huge":
            sys.stdout.write("X" * (1024 * 1024 + 2048) + "\n")
            sys.stdout.flush()
        elif mode in ("cancel", "cancel_hold", "silent_hold"):
            pass
    elif method == "turn/interrupt":
        if mode == "silent_hold":
            continue  # never answers the interrupt
        respond(message_id, {{"ok": True}})
        if mode in ("cancel", "cancel_hold"):
            notify("turn/completed", {{
                "threadId": thread_id, "turnId": turn_id,
                "turn": {{"id": turn_id, "status": "interrupted"}}}})
    else:
        emit({{"jsonrpc": "2.0", "id": message_id,
              "error": {{"code": -32601, "message": "unknown method"}}}})

if mode.endswith("_hold"):
    # Stay alive after stdin EOF, so only an explicit tree kill can end it.
    time.sleep(60)
'''


def _codex_note(method, **params):
    """One notification as the fake sends it, with the fake's thread and turn."""
    return [method, {"threadId": "th_fake_1", "turnId": "tu_fake_1", **params}]


def _codex_agent_started(item_id, text=""):
    return _codex_note("item/started", item={
        "type": "agentMessage", "id": item_id, "text": text,
        "phase": "final_answer"})


def _codex_agent_delta(item_id, delta):
    params = {"delta": delta}
    if item_id is not None:
        params["itemId"] = item_id
    return _codex_note("item/agentMessage/delta", **params)


def _codex_agent_completed(text, item_id="__unset__"):
    item = {"type": "agentMessage", "text": text, "phase": "final_answer"}
    if item_id != "__unset__":
        item["id"] = item_id
    return _codex_note("item/completed", item=item)


def _codex_turn_completed(items=None, **turn_fields):
    turn = {"id": "tu_fake_1", "status": "completed", **turn_fields}
    if items is not None:
        turn["items"] = items
    return _codex_note("turn/completed", turn=turn)


def _write_executable(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cmd_launcher(python: str, script: Path) -> str:
    """A npm-style .cmd launcher that runs the fake through the interpreter."""
    return "@echo off\n\"" + python + "\" \"" + str(script) + "\" %*\n"


def _pid_alive(pid: int) -> bool:
    if _IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # limited query
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_dead(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while _pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _kill_pid(pid: int) -> None:
    """Best-effort cleanup for a fake child a test left behind."""
    if not _pid_alive(pid):
        return
    if _IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            creationflags=_NO_WINDOW,
        )
        return
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except OSError:
        pass


def _popen_with_fake_opencode(fake_path: Path):
    """Popen wrapper for Windows: run the shebang fake through sys.executable.

    Only a call whose argv[0] is the fake path is changed. Every other call
    (taskkill, the fake's own grandchildren) passes through unchanged.
    """
    real_popen = subprocess.Popen
    target = os.path.normcase(str(fake_path))

    def popen(argv, *args, **kwargs):
        if (isinstance(argv, (list, tuple)) and argv
                and os.path.normcase(str(argv[0])) == target):
            argv = [sys.executable, str(fake_path), *argv[1:]]
        return real_popen(argv, *args, **kwargs)

    return popen


class ManagedExecTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.opencode = self.root / "bin" / "opencode"
        self.pid_file = self.root / "fake-child.pid"
        _write_executable(
            self.opencode, FAKE_OPENCODE.format(python=sys.executable)
        )
        if _IS_WINDOWS:
            # Real npm shape: codex.cmd -> cmd.exe -> python fake.
            self.codex_script = self.root / "bin" / "codex_app_server.py"
            _write_executable(
                self.codex_script, FAKE_CODEX.format(python=sys.executable)
            )
            self.codex = self.root / "bin" / "codex.cmd"
            _write_text(self.codex, _cmd_launcher(sys.executable, self.codex_script))
            patcher = mock.patch.object(
                subprocess, "Popen", _popen_with_fake_opencode(self.opencode)
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        else:
            self.codex = self.root / "bin" / "codex"
            self.codex_script = self.codex
            _write_executable(self.codex, FAKE_CODEX.format(python=sys.executable))
        self.argv_log = self.root / "opencode-argv.json"
        self.method_log = self.root / "codex-methods.txt"
        self.prompt = "PROMPT_SECRET_MARKER_93741 please do the thing"

    def _adapter(self, mode="success", *, extra_env=None):
        env = {
            "FAKE_OPENCODE_MODE": mode,
            "FAKE_OPENCODE_ARGV_LOG": str(self.argv_log),
            "FAKE_OPENCODE_PID_FILE": str(self.pid_file),
            "HARMLESS_TEST_ENV": "ENV_SECRET_MARKER_55221",
        }
        env.update(extra_env or {})
        adapter = OpenCodeAdapter(
            self.root,
            binary=str(self.opencode),
            model="fake/model",
            env=env,
        )
        self.addCleanup(adapter.close)
        return adapter

    def _codex_adapter(self, mode="success", *, binary=None, extra_env=None):
        env = {
            "FAKE_CODEX_MODE": mode,
            "FAKE_CODEX_METHOD_LOG": str(self.method_log),
            "FAKE_CODEX_PID_FILE": str(self.pid_file),
        }
        env.update(extra_env or {})
        adapter = CodexAdapter(
            self.root,
            binary=str(binary or self.codex),
            env=env,
        )
        self.addCleanup(adapter.close)
        return adapter

    def _child_pid(self) -> int:
        """Return the pid the fake wrote (waits up to 5 s), and clean it up."""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.pid_file.exists():
                text = self.pid_file.read_text(encoding="utf-8").strip()
                if text:
                    try:
                        pid = int(text)
                    except ValueError:
                        pid = None
                    if pid is not None:
                        self.addCleanup(_kill_pid, pid)
                        return pid
            time.sleep(0.05)
        self.fail("the fake child did not write its pid")

    # -- OpenCode ---------------------------------------------------------

    def test_opencode_capabilities_are_conservative(self):
        caps = self._adapter().capabilities()
        self.assertEqual(caps["provider"], "opencode")
        self.assertIs(caps["managed_session"], True)
        self.assertIs(caps["event_stream"], True)
        self.assertIs(caps["tool_activity"], True)
        self.assertIs(caps["completion"], True)
        self.assertIs(caps["resume"], True)
        self.assertIs(caps["native_cancel_ack"], False)
        self.assertIs(caps["exact_background_stop"], False)
        self.assertIs(caps["terminal_stream"], False)

    def test_available_requires_an_executable(self):
        self.assertTrue(self._adapter().available())
        missing = OpenCodeAdapter(
            self.root, binary=str(self.root / "missing" / "opencode")
        )
        self.assertFalse(missing.available())
        with self.assertRaises(ManagedError):
            missing.start(
                task_id="task", prompt=self.prompt, cwd=self.work
            )

    def test_success_streams_events_usage_and_session(self):
        adapter = self._adapter()
        handle = adapter.start(
            task_id="task-success",
            prompt=self.prompt,
            cwd=self.work,
            title="Success run",
            agent="build",
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(state["exit_code"], 0)
        self.assertEqual(state["session_id"], "ses_fake_new")
        self.assertEqual(state["text"], "FINAL_OK")
        self.assertEqual(state["tokens"]["input"], 150)
        self.assertEqual(state["tokens"]["output"], 30)
        self.assertEqual(state["tokens"]["reasoning"], 5)
        self.assertEqual(state["tokens"]["cache_read"], 14)
        self.assertEqual(state["tokens"]["cache_write"], 2)
        self.assertEqual(state["tokens"]["cache"], {"read": 14, "write": 2})
        self.assertAlmostEqual(state["cost"], 0.002, places=9)
        self.assertEqual(state["steps"], 2)
        self.assertEqual(state["tool_count"], 2)
        self.assertIs(state["native_cancel_ack"], False)
        self.assertIs(state["local_signal_only"], True)
        self.assertNotIn(self.prompt, json.dumps(handle))
        self.assertNotIn("ENV_SECRET_MARKER_55221", json.dumps(handle))

        args = json.loads(self.argv_log.read_text(encoding="utf-8"))
        self.assertEqual(args[0], "run")
        self.assertEqual(args[1:3], ["--format", "json"])
        self.assertIn("--standalone", args)
        self.assertEqual(args[args.index("--title") + 1], "Success run")
        self.assertEqual(args[args.index("--model") + 1], "fake/model")
        self.assertEqual(args[args.index("--agent") + 1], "build")
        self.assertNotIn("--session", args)
        self.assertEqual(args[-1], self.prompt)

    def test_tool_metadata_has_no_command_or_content(self):
        adapter = self._adapter()
        handle = adapter.start(
            task_id="task-tools", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(
            [(tool["name"], tool["status"]) for tool in state["tools"]],
            [("write", "completed"), ("read", "completed")],
        )
        self.assertEqual(state["tools"][0]["call_id"], "call_1")
        self.assertEqual(state["tools"][0]["duration_ms"], 250)
        for tool in state["tools"]:
            for forbidden in ("input", "output", "command", "content", "metadata"):
                self.assertNotIn(forbidden, tool)
        persisted = state["events_path"]
        payload = Path(persisted).read_text(encoding="utf-8")
        self.assertNotIn(self.prompt, payload)
        self.assertNotIn("ENV_SECRET_MARKER_55221", payload)
        self.assertNotIn("SECRET_COMMAND", payload)
        self.assertNotIn('"rawInput"', payload)
        self.assertNotIn('"metadata"', payload)
        for line in payload.splitlines():
            record = json.loads(line)
            if record.get("type") != "tool_use":
                continue
            state = record["part"].get("state", {})
            self.assertEqual(set(state), {"status"})
            self.assertNotIn("input", state)
            self.assertNotIn("output", state)

    def test_nonzero_exit_is_failed(self):
        adapter = self._adapter("nonzero")
        handle = adapter.start(
            task_id="task-nonzero", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["exit_code"], 7)
        self.assertEqual(state["text"], "partial")
        self.assertIn("exit code 7", state["error"])
        self.assertNotIn(self.prompt, json.dumps(state))

    def test_error_event_fails_even_with_zero_exit(self):
        adapter = self._adapter("error")
        handle = adapter.start(
            task_id="task-error", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["exit_code"], 0)
        self.assertEqual(state["errors"][0]["type"], "provider_error")
        self.assertNotIn(self.prompt, state["errors"][0]["message"])
        payload = Path(state["events_path"]).read_text(encoding="utf-8")
        self.assertNotIn(self.prompt, payload)
        self.assertNotIn(self.prompt, json.dumps(state))

    def test_resume_passes_session_flag_and_parses_new_session(self):
        adapter = self._adapter("resume")
        handle = adapter.start(
            task_id="task-resume",
            prompt=self.prompt,
            cwd=self.work,
            resume="ses_existing123",
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["resume_of"], "ses_existing123")
        self.assertEqual(state["session_id"], "ses_fake_resumed")
        args = json.loads(self.argv_log.read_text(encoding="utf-8"))
        self.assertEqual(args[args.index("--session") + 1], "ses_existing123")
        self.assertEqual(args[-1], self.prompt)

    def test_cancel_is_local_only_and_bounded(self):
        adapter = self._adapter("cancel")
        handle = adapter.start(
            task_id="task-cancel", prompt=self.prompt, cwd=self.work
        )
        started = time.monotonic()
        state = adapter.poll(handle, timeout=0.3)
        elapsed = time.monotonic() - started
        self.assertEqual(state["status"], "running")
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 5.0)
        result = adapter.cancel(handle, grace=2.0)
        self.assertEqual(
            set(result),
            {"requested", "terminated", "native_cancel_ack", "local_signal_only"},
        )
        self.assertIs(result["requested"], True)
        self.assertIs(result["terminated"], True)
        self.assertIs(result["native_cancel_ack"], False)
        self.assertIs(result["local_signal_only"], True)
        final = adapter.session_state(handle)
        self.assertEqual(final["status"], "cancelled")
        self.assertNotEqual(final["cancel_state"], "none")
        self.assertNotIn(self.prompt, json.dumps(final))
        self.assertNotIn(self.prompt, Path(final["events_path"]).read_text("utf-8"))

    def test_opencode_cancel_ends_child_and_grandchild(self):
        adapter = self._adapter("cancel_grand")
        handle = adapter.start(
            task_id="task-cancel-tree", prompt=self.prompt, cwd=self.work
        )
        grandchild = self._child_pid()
        state = adapter.poll(handle, timeout=0.3)
        self.assertEqual(state["status"], "running")
        started = time.monotonic()
        result = adapter.cancel(handle, grace=2.0)
        # Without the tree kill, cancel blocks on the pipe the grandchild holds.
        self.assertLess(time.monotonic() - started, 10.0, "cancel waited on the grandchild")
        self.assertIs(result["requested"], True)
        self.assertIs(result["terminated"], True)
        self.assertEqual(adapter.session_state(handle)["status"], "cancelled")
        self.assertTrue(_wait_dead(grandchild), "grandchild survived cancel")

    def test_evidence_file_is_private_jsonl_without_prompt(self):
        adapter = self._adapter()
        handle = adapter.start(
            task_id="task-evidence", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        path = Path(state["events_path"])
        self.assertTrue(path.is_file())
        self.assertIn(".auto-orchestrator", path.parts)
        self.assertIn("managed", path.parts)
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertGreater(len(lines), 0)
        for line in lines:
            record = json.loads(line)
            self.assertIsInstance(record, dict)
            if record.get("type") == "tool_use":
                self.assertEqual(set(record["part"].get("state", {})), {"status"})
        self.assertNotIn(self.prompt, json.dumps(state))
        self.assertNotIn("ENV_SECRET_MARKER_55221", json.dumps(state))

    def test_poll_zero_converges_without_busy_wait(self):
        adapter = self._adapter()
        handle = adapter.start(
            task_id="task-poll-zero", prompt=self.prompt, cwd=self.work
        )
        deadline = time.monotonic() + 5
        state = adapter.poll(handle, timeout=0)
        while state["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
            state = adapter.poll(handle, timeout=0)
        self.assertEqual(state["status"], "completed", state)

    def test_final_text_echoing_prompt_is_redacted(self):
        adapter = self._adapter("echo_text")
        handle = adapter.start(
            task_id="task-echo", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed")
        self.assertNotIn(self.prompt, state["text"])
        self.assertIn("[redacted-prompt]", state["text"])
        payload = Path(state["events_path"]).read_text(encoding="utf-8")
        self.assertNotIn(self.prompt, payload)

    def test_hostile_task_id_cannot_escape_managed_directory(self):
        adapter = self._adapter()
        handle = adapter.start(
            task_id="../../etc/passwd", prompt="tiny request", cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        path = Path(state["events_path"]).resolve()
        managed = (self.root / ".auto-orchestrator" / "managed").resolve()
        self.assertEqual(path.parent.parent, managed)
        self.assertNotIn("..", path.parts)

    def test_unknown_handle_is_rejected(self):
        adapter = self._adapter()
        with self.assertRaises(ManagedError):
            adapter.poll({"run_id": "run_missing"}, timeout=0)

    def test_adapter_factory(self):
        adapter = adapter_for(
            "opencode", self.root, binary=str(self.opencode)
        )
        self.assertIsInstance(adapter, OpenCodeAdapter)
        codex = adapter_for("codex", self.root, binary=str(self.codex))
        self.assertIsInstance(codex, CodexAdapter)
        with self.assertRaises(ManagedError):
            adapter_for("antigravity", self.root)

    def test_opencode_cmd_launcher_is_refused_before_any_process(self):
        # Windows .cmd/.bat launchers pass the prompt through cmd.exe. The
        # prompt below would create pwned.txt there. Nothing may run.
        for name in ("opencode.cmd", "opencode.CMD", "opencode.bat"):
            with self.subTest(launcher=name):
                launcher = self.root / "wrapper" / name
                _write_executable(launcher, "@echo off\n")
                with mock.patch("tools.managed_exec._is_windows", return_value=True), \
                        mock.patch.object(subprocess, "Popen") as popen:
                    adapter = OpenCodeAdapter(self.root, binary=str(launcher))
                    self.assertFalse(adapter.available())
                    with self.assertRaises(ManagedError) as caught:
                        adapter.start(
                            task_id="cmd-refused",
                            prompt=_INJECTION_PROMPT,
                            cwd=self.work,
                        )
                popen.assert_not_called()
                self.assertIn(".cmd/.bat", str(caught.exception))
                self.assertNotIn(_INJECTION_PROMPT, str(caught.exception))
                self.assertFalse((self.work / "pwned.txt").exists())
                self.assertFalse((self.root / "pwned.txt").exists())
                self.assertFalse((self.root / ".auto-orchestrator").exists())

    @unittest.skipUnless(_IS_WINDOWS, "Windows PATHEXT resolves .cmd launchers")
    def test_opencode_cmd_found_through_path_is_unavailable(self):
        folder = self.root / "npm bin"
        _write_executable(folder / "opencode.cmd", "@echo off\n")
        adapter = OpenCodeAdapter(self.root, env={"PATH": str(folder)})
        self.assertFalse(adapter.available())
        with self.assertRaises(ManagedError):
            adapter.start(task_id="path-cmd", prompt="tiny", cwd=self.work)
        self.assertFalse((self.root / ".auto-orchestrator").exists())

    # -- Codex ------------------------------------------------------------

    def test_codex_unavailable_without_binary(self):
        adapter = CodexAdapter(
            self.root, binary=str(self.root / "missing" / "codex")
        )
        self.assertFalse(adapter.available())
        with self.assertRaises(ManagedError):
            adapter.start(task_id="codex", prompt=self.prompt, cwd=self.work)

    def test_codex_rejects_invalid_sandbox_and_approval_values(self):
        with self.assertRaises(ManagedError):
            CodexAdapter(self.root, sandbox="write-everything")
        with self.assertRaises(ManagedError):
            CodexAdapter(self.root, sandbox="danger-full-access")
        with self.assertRaises(ManagedError):
            CodexAdapter(self.root, approval_policy="always")
        with self.assertRaises(ManagedError):
            CodexAdapter(self.root, approval_policy="on-request")

    def test_codex_capabilities_include_live_tool_activity(self):
        caps = self._codex_adapter().capabilities()
        self.assertEqual(caps["provider"], "codex")
        self.assertIs(caps["managed_session"], True)
        self.assertIs(caps["tool_activity"], True)
        self.assertIs(caps["completion"], True)
        self.assertIs(caps["resume"], True)
        self.assertIs(caps["native_cancel_ack"], False)
        self.assertIs(caps["exact_background_stop"], False)
        self.assertIs(caps["terminal_stream"], False)

    def test_codex_turn_completed_and_method_order(self):
        adapter = self._codex_adapter("success")
        handle = adapter.start(
            task_id="codex-success", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(state["exit_code"], 0)
        self.assertEqual(state["thread_id"], "th_fake_1")
        self.assertEqual(state["turn_id"], "tu_fake_1")
        self.assertEqual(state["session_id"], "th_fake_1")
        self.assertEqual(state["text"], "DONE_CODEX")
        self.assertEqual(state["tool_count"], 1)
        self.assertEqual(state["tokens"]["input"], 100)
        self.assertEqual(state["tokens"]["output"], 20)
        self.assertEqual(state["tokens"]["cache_read"], 7)
        self.assertEqual(state["tokens"]["cache"]["write"], 3)
        methods = self.method_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(methods[:3], ["initialize", "thread/start", "turn/start"])
        self.assertNotIn(self.prompt, json.dumps(state))
        self.assertNotIn(
            self.prompt, Path(state["events_path"]).read_text(encoding="utf-8")
        )

    def _codex_run_script(self, steps):
        script = self.root / f"script-{self._testMethodName}.json"
        script.write_text(json.dumps(steps), encoding="utf-8")
        adapter = self._codex_adapter(
            "script", extra_env={"FAKE_CODEX_SCRIPT": str(script)}
        )
        handle = adapter.start(
            task_id=self._testMethodName, prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed", state)
        return state

    def test_codex_real_sequence_is_not_doubled(self):
        # Captured from the real Codex CLI: the completed item and turn.items
        # both carry the message, which used to be appended twice.
        message = "The sky is blue today."
        state = self._codex_run_script([
            _codex_note("item/started", item={
                "type": "userMessage", "id": "u1",
                "content": [{"type": "text", "text": self.prompt}]}),
            _codex_note("item/completed", item={
                "type": "userMessage", "id": "u1",
                "content": [{"type": "text", "text": self.prompt}]}),
            _codex_agent_started("msg_1"),
            _codex_agent_delta("msg_1", "The"),
            _codex_agent_delta("msg_1", " sky"),
            _codex_agent_delta("msg_1", " is"),
            _codex_agent_delta("msg_1", " blue"),
            _codex_agent_delta("msg_1", " today."),
            _codex_agent_completed(message, "msg_1"),
            _codex_turn_completed(items=[
                {"type": "agentMessage", "id": "msg_1", "text": message,
                 "phase": "final_answer"}]),
        ])
        self.assertEqual(state["text"], message)
        self.assertNotIn(self.prompt, json.dumps(state))

    def test_codex_commentary_and_final_messages_are_kept_in_order(self):
        state = self._codex_run_script([
            _codex_agent_started("msg_c"),
            _codex_agent_delta("msg_c", "Checking"),
            _codex_agent_completed("Checking the files.", "msg_c"),
            _codex_agent_started("msg_f"),
            _codex_agent_delta("msg_f", "Final"),
            _codex_agent_completed("Final answer.", "msg_f"),
            _codex_turn_completed(),
        ])
        self.assertEqual(state["text"], "Checking the files.\n\nFinal answer.")

    def test_codex_identical_messages_are_both_kept(self):
        state = self._codex_run_script([
            _codex_agent_started("msg_a"),
            _codex_agent_completed("Done.", "msg_a"),
            _codex_agent_started("msg_b"),
            _codex_agent_completed("Done.", "msg_b"),
            _codex_turn_completed(),
        ])
        self.assertEqual(state["text"], "Done.\n\nDone.")

    def test_codex_id_less_deltas_are_replaced_by_id_less_completed_item(self):
        state = self._codex_run_script([
            _codex_agent_delta(None, "Hel"),
            _codex_agent_delta(None, "lo"),
            _codex_agent_completed("Hello"),
            _codex_turn_completed(),
        ])
        self.assertEqual(state["text"], "Hello")

    def test_codex_deltas_without_completed_item_are_kept(self):
        state = self._codex_run_script([
            _codex_agent_started("msg_x"),
            _codex_agent_delta("msg_x", "Partial "),
            _codex_agent_delta("msg_x", "answer"),
            _codex_turn_completed(),
        ])
        self.assertEqual(state["text"], "Partial answer")

    def test_codex_prompt_reasoning_plan_and_tool_items_stay_out_of_reply(self):
        state = self._codex_run_script([
            _codex_note("item/started", item={
                "type": "userMessage", "id": "u1",
                "content": [{"type": "text", "text": self.prompt}]}),
            _codex_note("item/completed", item={
                "type": "reasoning", "id": "r1", "text": "THINKING_ONLY"}),
            _codex_note("item/completed", item={
                "type": "plan", "id": "p1", "text": "PLAN_STEP_ONLY"}),
            _codex_note("item/completed", item={
                "type": "commandExecution", "id": "c1", "output": "CMD_OUT_ONLY"}),
            _codex_agent_started("msg_1"),
            _codex_agent_completed("Answer.", "msg_1"),
            _codex_turn_completed(items=[
                {"type": "reasoning", "id": "r1", "text": "THINKING_ONLY"},
                {"type": "plan", "id": "p1", "text": "PLAN_STEP_ONLY"},
                {"type": "agentMessage", "id": "msg_1", "text": "Answer."}]),
        ])
        self.assertEqual(state["text"], "Answer.")

    def test_codex_turn_text_is_ignored_when_agent_messages_exist(self):
        state = self._codex_run_script([
            _codex_agent_started("msg_1"),
            _codex_agent_completed("Answer.", "msg_1"),
            _codex_turn_completed(output="TURN_TEXT_ONLY"),
        ])
        self.assertEqual(state["text"], "Answer.")

    def test_codex_turn_text_is_used_without_agent_messages(self):
        state = self._codex_run_script([
            _codex_turn_completed(output="TURN_TEXT_ONLY"),
        ])
        self.assertEqual(state["text"], "TURN_TEXT_ONLY")

    def test_codex_turn_items_are_used_when_no_item_notification_arrived(self):
        state = self._codex_run_script([
            _codex_turn_completed(items=[
                {"type": "agentMessage", "id": "msg_1", "text": "From items."}]),
        ])
        self.assertEqual(state["text"], "From items.")

    def test_codex_long_turn_keeps_text_bounded(self):
        messages = [f"m{index:03d}" + "x" * 996 for index in range(200)]
        steps = []
        for index, text in enumerate(messages):
            steps.append(_codex_agent_started(f"msg_{index}"))
            steps.append(_codex_agent_completed(text, f"msg_{index}"))
        steps.append(_codex_turn_completed())
        state = self._codex_run_script(steps)
        full = "\n\n".join(messages)
        self.assertEqual(state["text"], full[-MAX_TEXT:])
        self.assertLessEqual(len(state["text"]), MAX_TEXT)

    def test_codex_resume_uses_thread_resume(self):
        adapter = self._codex_adapter("success")
        handle = adapter.start(
            task_id="codex-resume",
            prompt=self.prompt,
            cwd=self.work,
            resume="th_existing",
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["thread_id"], "th_existing")
        self.assertEqual(state["resume_of"], "th_existing")
        methods = self.method_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(methods[:3], ["initialize", "thread/resume", "turn/start"])
        self.assertNotIn("thread/start", methods)

    def test_codex_cancel_sends_interrupt_without_native_ack(self):
        adapter = self._codex_adapter("cancel")
        handle = adapter.start(
            task_id="codex-cancel", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=0.3)
        self.assertEqual(state["status"], "running")
        result = adapter.cancel(handle, grace=2.0)
        self.assertIs(result["requested"], True)
        self.assertIs(result["native_cancel_ack"], False)
        methods = self.method_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("turn/interrupt", methods)
        final = adapter.session_state(handle)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["turn_status"], "interrupted")
        self.assertNotIn(self.prompt, json.dumps(final))

    def test_codex_cancel_with_acknowledged_interrupt_ends_the_tree(self):
        adapter = self._codex_adapter("cancel_hold")
        handle = adapter.start(
            task_id="codex-cancel-ack-tree", prompt=self.prompt, cwd=self.work
        )
        child = self._child_pid()
        adapter.poll(handle, timeout=0.3)
        started = time.monotonic()
        result = adapter.cancel(handle, grace=2.0)
        self.assertLess(time.monotonic() - started, 10.0, "cancel waited on the child")
        self.assertIs(result["requested"], True)
        self.assertEqual(adapter.session_state(handle)["status"], "cancelled")
        self.assertTrue(_wait_dead(child), "codex child survived cancel")

    def test_codex_cancel_without_interrupt_ack_ends_the_tree(self):
        adapter = self._codex_adapter("silent_hold")
        handle = adapter.start(
            task_id="codex-cancel-silent-tree", prompt=self.prompt, cwd=self.work
        )
        child = self._child_pid()
        adapter.poll(handle, timeout=0.3)
        started = time.monotonic()
        adapter.cancel(handle, grace=1.0)
        self.assertLess(time.monotonic() - started, 10.0, "cancel waited on the child")
        final = adapter.session_state(handle)
        self.assertEqual(final["cancel_state"], "interrupt_no_ack")
        self.assertTrue(_wait_dead(child), "codex child survived cancel")

    def test_codex_close_ends_the_tree(self):
        adapter = self._codex_adapter("silent_hold")
        handle = adapter.start(
            task_id="codex-close-tree", prompt=self.prompt, cwd=self.work
        )
        child = self._child_pid()
        adapter.close(handle)
        self.assertTrue(_wait_dead(child), "codex child survived close")

    def test_codex_failed_start_ends_the_tree(self):
        adapter = self._codex_adapter("start_fail_hold")
        with self.assertRaises(ManagedError):
            adapter.start(
                task_id="codex-start-fail-tree", prompt=self.prompt, cwd=self.work
            )
        child = self._child_pid()
        self.assertTrue(_wait_dead(child), "codex child survived a failed start")

    def test_codex_unknown_notification_does_not_complete_early(self):
        adapter = self._codex_adapter("unknown")
        handle = adapter.start(
            task_id="codex-unknown", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["text"], "DONE_CODEX")
        self.assertTrue(
            any("vendor/unknown" in warning for warning in state["warnings"])
        )

    def test_codex_jsonrpc_error_on_initialize_is_managed_error(self):
        adapter = self._codex_adapter("init_error")
        with self.assertRaises(ManagedError) as caught:
            adapter.start(
                task_id="codex-init-error", prompt=self.prompt, cwd=self.work
            )
        self.assertIn("initialize failed", str(caught.exception))

    def test_codex_exit_without_completion_never_fabricates_success(self):
        adapter = self._codex_adapter("crash")
        handle = adapter.start(
            task_id="codex-crash", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "failed")
        self.assertIn("ended before turn/completed", state["error"])
        self.assertNotIn(self.prompt, json.dumps(state))

    def test_codex_oversized_message_is_bounded(self):
        adapter = self._codex_adapter("huge")
        handle = adapter.start(
            task_id="codex-huge", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "failed")
        self.assertIn("oversized JSON-RPC message", state["error"])

    @unittest.skipUnless(_IS_WINDOWS, "Windows .cmd launcher")
    def test_codex_cmd_launcher_in_folder_with_space_runs(self):
        launcher = self.root / "npm global" / "codex.cmd"
        _write_text(launcher, _cmd_launcher(sys.executable, self.codex_script))
        adapter = self._codex_adapter("success", binary=launcher)
        handle = adapter.start(
            task_id="codex-cmd-space", prompt=self.prompt, cwd=self.work
        )
        state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(state["text"], "DONE_CODEX")

    @unittest.skipUnless(_IS_WINDOWS, "Windows child environment")
    def test_codex_child_gets_windows_system_variables_only(self):
        env_log = self.root / "child-env.json"
        with mock.patch.dict(os.environ, {"AO_TEST_SECRET": "ENV_SECRET_AMBIENT_1"}):
            adapter = self._codex_adapter(
                "success", extra_env={"FAKE_CODEX_ENV_LOG": str(env_log)}
            )
            handle = adapter.start(
                task_id="codex-child-env", prompt=self.prompt, cwd=self.work
            )
            state = adapter.poll(handle, timeout=10)
        self.assertEqual(state["status"], "completed", state)
        child = {key.upper(): value for key, value in json.loads(
            env_log.read_text(encoding="utf-8")).items()}
        self.assertIn("SYSTEMROOT", child)
        self.assertIn("USERPROFILE", child)
        self.assertNotIn("AO_TEST_SECRET", child)
        self.assertNotIn("ENV_SECRET_AMBIENT_1", json.dumps(child))

    # -- Environment rules (platform independent) ------------------------

    def test_sanitized_environment_windows_keys_pass_and_secrets_stay_out(self):
        source = {
            "Path": r"C:\bin",
            "SYSTEMROOT": r"C:\Windows",
            "USERPROFILE": r"C:\Users\tester",
            "AO_TEST_SECRET": "ENV_SECRET_AMBIENT_2",
        }
        env = sanitized_environment({}, os_name="nt", source=source)
        self.assertEqual(env["PATH"], r"C:\bin")
        self.assertEqual(env["SYSTEMROOT"], r"C:\Windows")
        self.assertEqual(env["USERPROFILE"], r"C:\Users\tester")
        self.assertNotIn("AO_TEST_SECRET", env)
        self.assertNotIn("ENV_SECRET_AMBIENT_2", json.dumps(env))

    def test_windows_override_names_are_case_insensitive(self):
        source = {"PATH": r"C:\ambient"}
        env = sanitized_environment(
            {"Path": r"C:\override", "pythonpath": "x", "PYTHONPATH": "y"},
            os_name="nt",
            source=source,
        )
        self.assertEqual([key for key in env if key.upper() == "PATH"], ["PATH"])
        self.assertEqual(env["PATH"], r"C:\override")
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("pythonpath", env)

    def test_posix_override_names_stay_case_sensitive(self):
        env = sanitized_environment(
            {"Path": "x", "pythonpath": "y"},
            os_name="posix",
            source={"PATH": "/bin"},
        )
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(env["Path"], "x")
        self.assertEqual(env["pythonpath"], "y")

    # -- Live (opt-in only) ----------------------------------------------

    @unittest.skipUnless(
        os.environ.get("AO_LIVE_OPENCODE") == "1",
        "set AO_LIVE_OPENCODE=1 to run the real OpenCode CLI",
    )
    def test_live_opencode_reply_ok(self):
        binary = shutil.which("opencode")
        if not binary:
            self.skipTest("opencode binary not installed")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            work.mkdir()
            adapter = OpenCodeAdapter(root, binary=binary)
            if not adapter.available():
                self.skipTest("opencode launcher is a .cmd/.bat wrapper; install opencode.exe")
            model = os.environ.get(
                "AO_LIVE_OPENCODE_MODEL", "opencode-go/deepseek-v4.1-flash"
            )
            handle = adapter.start(
                task_id="live-opencode",
                prompt="Reply OK",
                cwd=work,
                title="AO live smoke",
                model=model,
            )
            state = adapter.poll(handle, timeout=120)
            self.assertEqual(state["status"], "completed", state)
            self.assertIn("OK", state["text"].upper())


if __name__ == "__main__":
    unittest.main()
