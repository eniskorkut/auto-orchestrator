"""Offline tests for the setup wizard and its launchers (no real CLI, no real home, no real install).

Every test injects fake which / CLI runner / install runner / MCP runner / popen / sleep and uses a
temporary project folder and home, so nothing reaches the real ~ or the real IDE configs.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import setup_wizard as wiz

ROOT = Path(__file__).resolve().parents[1]

CODEX_JSON = json.dumps({"models": [
    {
        "slug": "gpt-6-sol",
        "display_name": "GPT-6-Sol",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high")],
    },
]})
FAKE_WHICH_MAP = {"git": "/fake/bin/git", "codex": "/fake/bin/codex", "py": "/fake/bin/py"}


def _cp(argv, code, out="", err=""):
    return subprocess.CompletedProcess(argv, code, out, err)


def fake_model_runner(argv, timeout):
    """Stands in for every CLI model listing: codex answers, the rest are not called."""
    if argv[-1] == "--version":
        return _cp(argv, 0, "codex-cli 0.164.0\n")
    if argv[1:] == ["debug", "models"]:
        return _cp(argv, 0, CODEX_JSON)
    return _cp(argv, 127, "", "not available in tests")


def fake_which(name):
    return FAKE_WHICH_MAP.get(name)


class Recorder:
    """Records install/status child calls and returns a fixed code for install."""

    def __init__(self, install_code=0):
        self.calls = []
        self.install_code = install_code

    def __call__(self, argv, cwd, env, summarize=False):
        self.calls.append(list(argv))
        if len(argv) > 1 and str(argv[1]).endswith("install.py"):
            return self.install_code
        return 0

    def installs(self):
        return [c for c in self.calls if len(c) > 1 and str(c[1]).endswith("install.py")]


class WizardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "my project"  # a space in the path exercises the quoting
        self.root.mkdir()
        self.home = base / "home"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def run_wizard(self, *args, os_name="posix", sys_platform="darwin", version=(3, 11, 9),
                   recorder=None, mcp_calls=None, popen_calls=None, input_fn=None, which=None):
        out = io.StringIO()
        recorder = recorder or Recorder()
        mcp_calls = mcp_calls if mcp_calls is not None else []
        popen_calls = popen_calls if popen_calls is not None else []

        def mcp_runner(argv, cwd):
            mcp_calls.append(list(argv))
            return 0, "ok"

        def popen(argv, **kwargs):
            popen_calls.append((list(argv), kwargs))
            return SimpleNamespace(pid=4242)

        code = wiz.main(["--root", str(self.root), "--home", str(self.home), *args],
                        out=out, which=which or fake_which, model_runner=fake_model_runner,
                        cmd_runner=recorder, mcp_runner=mcp_runner, popen=popen,
                        sleep=lambda seconds: None, os_name=os_name, sys_platform=sys_platform,
                        python_version=version, input_fn=input_fn)
        return code, out.getvalue(), recorder

    def state_path(self):
        return self.home / ".auto-orchestrator" / "setup-state.json"


class PlanAndEnvironmentTests(WizardTestCase):
    def test_dry_run_prints_plan_and_writes_nothing(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes")
        self.assertEqual(code, 0, text)
        self.assertIn("== 1/5 Environment check", text)
        self.assertIn("Python 3.11.9", text)
        self.assertIn("codex", text)
        self.assertIn("ready", text)
        self.assertIn("claude: not installed (optional)", text)
        self.assertIn("cursor: not installed", text)  # not on the fake PATH
        self.assertIn("nothing is written or started", text)
        installs = rec.installs()
        self.assertEqual(len(installs), 1)
        argv = installs[0]
        self.assertIn("--dry-run", argv)
        self.assertIn("--skip-models", argv)
        self.assertEqual(argv[argv.index("--platform") + 1], "codex")
        self.assertIn("--vault", argv)
        self.assertEqual(list(self.root.iterdir()), [])  # nothing copied into the project
        self.assertFalse(self.state_path().exists())

    def test_python_too_old_stops_before_anything_else(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes", version=(3, 10, 12))
        self.assertEqual(code, 2)
        self.assertIn("TOO OLD", text)
        self.assertIn("https://www.python.org/downloads/", text)
        self.assertEqual(rec.calls, [])

    def test_windows_hints_use_py_launcher_and_quoted_paths(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes", os_name="nt", sys_platform="win32")
        self.assertEqual(code, 0, text)
        self.assertIn("py -3.11 tools\\mcp_bridge.py register", text)
        self.assertNotIn("python3 tools", text)
        # the path with a space is one quoted argument (the wizard prints the resolved path)
        self.assertIn('"' + str(self.root.resolve()) + '"', text)
        self.assertIn("py -3.11 tools\\doctor.py --models", text)
        self.assertIn("OS: windows (os.name=nt", text)

    def test_windows_hints_follow_running_python_version(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes", os_name="nt", sys_platform="win32",
                                          version=(3, 14, 1))
        self.assertEqual(code, 0, text)
        self.assertIn("py -3.14 tools\\doctor.py --models", text)
        self.assertNotIn("py -3.11 tools", text)

    def test_windows_hints_without_py_launcher_use_python(self):
        ctx = SimpleNamespace(family="windows", python_version=(3, 12, 0), which=lambda name: None)
        self.assertEqual(wiz.python_parts(ctx), ["python"])

    def test_show_cmd_quotes_per_os(self):
        posix = wiz.show_cmd(["python3", "/a b/x.py", "--root", "/a b"], "posix")
        self.assertEqual(posix, "python3 '/a b/x.py' --root '/a b'")
        windows = wiz.show_cmd(["py", "-3.11", "C:\\Program Files\\x.py", "--root", "C:\\my dir"], "nt")
        self.assertEqual(windows, 'py -3.11 "C:\\Program Files\\x.py" --root "C:\\my dir"')

    def test_os_family_and_detached_kwargs(self):
        self.assertEqual(wiz.os_family("nt", "darwin"), "windows")
        self.assertEqual(wiz.os_family("posix", "darwin"), "macos")
        self.assertEqual(wiz.os_family("posix", "linux"), "linux")
        win = wiz.detached_kwargs("nt")
        self.assertIn("creationflags", win)
        self.assertNotIn("start_new_session", win)
        posix = wiz.detached_kwargs("posix")
        self.assertTrue(posix["start_new_session"])
        self.assertNotIn("creationflags", posix)

    def test_parse_platforms(self):
        self.assertEqual(wiz.parse_platforms("all"), list(wiz.INSTALL_PLATFORMS))
        self.assertEqual(wiz.parse_platforms(" codex, cursor ,codex"), ["codex", "cursor"])
        self.assertEqual(wiz.parse_platforms("claude"), ["claude"])
        self.assertEqual(wiz.parse_platforms("codex,claude"), ["codex", "claude"])
        self.assertEqual(len(wiz.parse_platforms("all")), 5)
        with self.assertRaises(ValueError) as caught:
            wiz.parse_platforms("codex,bogus")
        self.assertIn("claude", str(caught.exception))
        with self.assertRaises(ValueError):
            wiz.parse_platforms("")

    def test_non_interactive_without_terminal_refuses(self):
        with mock.patch("sys.stdin", io.StringIO("")), redirect_stderr(io.StringIO()):
            code = wiz.main(["--root", str(self.root), "--home", str(self.home)],
                            out=io.StringIO(), which=fake_which, model_runner=fake_model_runner,
                            cmd_runner=Recorder(), python_version=(3, 11, 9))
        self.assertEqual(code, 2)


class InstallAndStateTests(WizardTestCase):
    def test_real_run_saves_state_and_resume_skips_install(self):
        rec = Recorder()
        code, text, rec = self.run_wizard("--yes", recorder=rec)
        self.assertEqual(code, 0, text)
        self.assertEqual(len(rec.installs()), 1)
        self.assertNotIn("--dry-run", rec.installs()[0])
        saved = json.loads(self.state_path().read_text(encoding="utf-8"))
        self.assertTrue(saved["steps"]["install"]["done"])
        self.assertEqual(saved["steps"]["install"]["platforms"], ["codex"])

        code, text, rec2 = self.run_wizard("--yes", recorder=rec)
        self.assertEqual(code, 0, text)
        self.assertIn("already done for", text)
        self.assertEqual(len(rec.installs()), 1, "a finished install must not run again")

        code, text, rec3 = self.run_wizard("--yes", "--restart", recorder=rec)
        self.assertEqual(len(rec.installs()), 2, "--restart must redo the install")

    def test_install_failure_stops_and_is_not_saved(self):
        code, text, rec = self.run_wizard("--yes", recorder=Recorder(install_code=1))
        self.assertEqual(code, 1)
        self.assertIn("install.py failed for codex", text)
        self.assertFalse(self.state_path().exists() and
                         json.loads(self.state_path().read_text(encoding="utf-8"))["steps"].get("install"))

    def test_declined_install_changes_nothing(self):
        answers = iter(["", "", "", "n"])  # platforms, vault, central, run install? -> no
        code, text, rec = self.run_wizard(input_fn=lambda prompt: next(answers))
        self.assertEqual(code, 0)
        self.assertIn("install skipped by you", text)
        self.assertEqual(rec.calls, [])

    def test_missing_target_folder_is_reported(self):
        self.root.rmdir()
        code, text, rec = self.run_wizard("--yes", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("target project folder does not exist", text)

    def test_install_argv_shapes(self):
        argv = wiz.install_argv("cursor", Path("/p"), vault=True, central=None, dry_run=True)
        self.assertEqual(argv[1].endswith("install.py"), True)
        self.assertEqual(argv[argv.index("--platform") + 1], "cursor")
        self.assertIn("--vault", argv)
        self.assertIn("--dry-run", argv)
        central = wiz.install_argv("all", Path("/p"), vault=False, central=Path("/obs"), dry_run=False)
        self.assertIn("--vault-central", central)
        self.assertNotIn("--vault", central)
        self.assertNotIn("--dry-run", central)


class McpAndGatewayTests(WizardTestCase):
    def test_mcp_dry_run_shows_plan_and_asks_nothing(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes")
        self.assertIn("auto-orchestrator MCP register (dry run", text)
        self.assertIn("re-run with --apply to execute", text)
        self.assertIn("dry-run: not applied.", text)

    def test_mcp_apply_only_with_flag(self):
        mcp_calls = []
        code, text, rec = self.run_wizard("--yes", mcp_calls=mcp_calls)
        self.assertEqual(mcp_calls, [], "without --register-mcp nothing is applied")
        self.assertIn("not applied. Later, run:", text)

        mcp_calls = []
        code, text, rec = self.run_wizard("--yes", "--register-mcp", mcp_calls=mcp_calls)
        self.assertEqual(mcp_calls[0][:3], ["codex", "mcp", "add"])
        saved = json.loads(self.state_path().read_text(encoding="utf-8"))
        self.assertTrue(saved["steps"]["mcp"]["done"])

    def test_gateway_is_off_by_default_and_starts_detached_with_flag(self):
        popen_calls = []
        code, text, rec = self.run_wizard("--yes", popen_calls=popen_calls)
        self.assertEqual(popen_calls, [])
        self.assertIn("not started.", text)

        popen_calls = []
        code, text, rec = self.run_wizard("--yes", "--start-gateway", popen_calls=popen_calls)
        self.assertEqual(len(popen_calls), 1)
        argv, kwargs = popen_calls[0]
        self.assertIn("serve", argv)
        self.assertIn("--home", argv)
        self.assertTrue(argv[1].endswith("a2a_gateway.py"))
        self.assertTrue(kwargs.get("start_new_session"))
        self.assertTrue(any("status" in call for call in rec.calls), "status is shown after start")
        self.assertTrue((self.home / ".auto-orchestrator" / "a2a" / "gateway.log").exists())

    def test_gateway_start_command_in_dry_run_is_not_started(self):
        popen_calls = []
        code, text, rec = self.run_wizard("--dry-run", "--start-gateway", popen_calls=popen_calls)
        self.assertEqual(popen_calls, [])
        self.assertIn("dry-run: not started.", text)
        self.assertIn("tools/a2a_gateway.py serve", text)


class ClaudePlatformTests(WizardTestCase):
    """Claude Code is the fifth installer platform (ADR-0004)."""

    def test_install_platforms_lists_five_with_claude(self):
        self.assertEqual(wiz.INSTALL_PLATFORMS, ("codex", "opencode", "antigravity", "cursor", "claude"))

    def test_platforms_claude_installs_only_claude(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes", "--platforms", "claude")
        self.assertEqual(code, 0, text)
        installs = rec.installs()
        self.assertEqual(len(installs), 1)
        self.assertEqual(installs[0][installs[0].index("--platform") + 1], "claude")
        self.assertIn("claude", text)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_codex_and_claude_run_one_install_each_not_all(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes", "--platforms", "codex,claude")
        self.assertEqual(code, 0, text)
        platforms = [c[c.index("--platform") + 1] for c in rec.installs()]
        self.assertEqual(platforms, ["codex", "claude"])
        self.assertNotIn("all", platforms)

    def test_all_five_runs_install_py_once_with_all(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes", "--platforms", "all")
        self.assertEqual(code, 0, text)
        installs = rec.installs()
        self.assertEqual(len(installs), 1)
        self.assertEqual(installs[0][installs[0].index("--platform") + 1], "all")

    def test_all_four_old_platforms_still_run_one_by_one(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes", "--platforms", "codex,opencode,antigravity,cursor")
        self.assertEqual(code, 0, text)
        platforms = [c[c.index("--platform") + 1] for c in rec.installs()]
        self.assertEqual(platforms, ["codex", "opencode", "antigravity", "cursor"])

    def test_claude_is_default_when_its_cli_is_found(self):
        def which_with_claude(name):
            return "/fake/bin/claude" if name == "claude" else fake_which(name)

        code, text, rec = self.run_wizard("--dry-run", "--yes", which=which_with_claude)
        self.assertEqual(code, 0, text)
        self.assertIn("IDE platforms to install (comma list of codex,opencode,antigravity,cursor,claude, or all): codex,claude", text)
        platforms = [c[c.index("--platform") + 1] for c in rec.installs()]
        self.assertEqual(platforms, ["codex", "claude"])

    def test_claude_not_default_when_cli_missing(self):
        code, text, rec = self.run_wizard("--dry-run", "--yes")
        self.assertIn("IDE platforms to install (comma list of codex,opencode,antigravity,cursor,claude, or all): codex", text)

    def test_interactive_question_lists_claude(self):
        prompts = []

        def input_fn(prompt):
            prompts.append(prompt)
            raise EOFError  # stop after the platform question

        code, text, rec = self.run_wizard(input_fn=input_fn)
        self.assertEqual(code, 2)
        self.assertTrue(any("cursor,claude" in p for p in prompts), prompts)

    def test_models_and_mcp_run_once_for_claude(self):
        mcp_calls = []
        code, text, rec = self.run_wizard("--yes", "--platforms", "claude", "--register-mcp", mcp_calls=mcp_calls)
        self.assertEqual(code, 0, text)
        self.assertEqual(text.count("auto-orchestrator MCP register"), 1)
        models_lines = [line for line in text.splitlines() if "model_setup.py" in line and "--platform" in line]
        self.assertEqual(len(models_lines), 1, models_lines)
        self.assertIn("claude", models_lines[0])
        self.assertEqual(len(rec.installs()), 1)

    def test_state_records_claude_platform(self):
        code, text, rec = self.run_wizard("--yes", "--platforms", "claude")
        self.assertEqual(code, 0, text)
        saved = json.loads(self.state_path().read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["install"]["platforms"], ["claude"])


class LauncherTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / name).read_text(encoding="utf-8")

    def test_setup_sh_checks_python_and_execs_wizard(self):
        text = self.read("setup.sh")
        self.assertIn("tools/setup_wizard.py", text)
        self.assertIn("python3.11", text)
        self.assertIn("version_info >= (3, 11)", text)
        self.assertIn("exec ", text)
        self.assertIn("https://www.python.org/downloads/", text)
        if os.name != "nt":
            self.assertTrue(os.access(ROOT / "setup.sh", os.X_OK), "setup.sh must be executable")

    def test_setup_ps1_checks_python_and_uses_strict_mode(self):
        text = self.read("setup.ps1")
        self.assertIn("tools\\setup_wizard.py", text)
        self.assertIn("'py'", text)
        self.assertIn("-3.11", text)
        self.assertIn("Set-StrictMode", text)
        self.assertIn("https://www.python.org/downloads/", text)
        self.assertIn("version_info >= (3, 11)", text)

    def test_setup_cmd_calls_ps1_with_bypass_and_noprofile(self):
        text = self.read("setup.cmd")
        self.assertIn("setup.ps1", text)
        self.assertIn("-ExecutionPolicy Bypass", text)
        self.assertIn("-NoProfile", text)
        self.assertIn("-File", text)

    def test_every_launcher_reaches_the_wizard(self):
        self.assertIn("tools/setup_wizard.py", self.read("setup.sh"))
        self.assertIn("tools\\setup_wizard.py", self.read("setup.ps1"))
        self.assertIn("setup.ps1", self.read("setup.cmd"))

    def test_wizard_help_runs_as_a_script(self):
        proc = subprocess.run([sys.executable, str(ROOT / "tools" / "setup_wizard.py"), "--help"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--dry-run", proc.stdout)


class AskHelperTests(unittest.TestCase):
    def _ctx(self, answers):
        ans = iter(answers)
        return wiz.Context(
            root=Path("/p"), home=Path("/h"), home_override=True, os_name="posix",
            sys_platform="darwin", python_version=(3, 11, 9), dry_run=False, yes=False,
            interactive=True, restart=False, verbose=False, register_mcp=False, start_gateway=False,
            out=io.StringIO(), input_fn=lambda prompt: next(ans), which=fake_which,
            model_runner=None, cmd_runner=Recorder(), mcp_runner=None, popen=None, sleep=lambda s: None,
            state_path=Path("/h/state.json"), state={"version": 1, "steps": {}})

    def test_ask_accepts_english_and_turkish_answers(self):
        self.assertTrue(wiz.ask(self._ctx(["evet"]), "q", False))
        self.assertFalse(wiz.ask(self._ctx(["h"]), "q", True))
        self.assertTrue(wiz.ask(self._ctx(["y"]), "q", False))
        self.assertTrue(wiz.ask(self._ctx([""]), "q", True))
        self.assertFalse(wiz.ask(self._ctx([""]), "q", False))

    def test_ask_reprompts_on_garbage(self):
        ctx = self._ctx(["maybe", "n"])
        self.assertFalse(wiz.ask(ctx, "q", True))
        self.assertIn("answer y (evet) or n (hayir)", ctx.out.getvalue())


class EndOfInputTests(WizardTestCase):
    def test_eof_at_prompt_exits_2_with_one_message_and_no_traceback(self):
        def ended(prompt):
            raise EOFError

        code, text, recorder = self.run_wizard(input_fn=ended)
        self.assertEqual(code, 2)
        self.assertIn("input ended before the wizard finished", text)
        self.assertIn("--yes / --dry-run", text)
        self.assertNotIn("Traceback", text)
        self.assertEqual(recorder.installs(), [])

    def _ctx(self, answers):
        ans = iter(answers)

        def input_fn(prompt):
            try:
                return next(ans)
            except StopIteration:
                raise EOFError

        out = io.StringIO()
        return wiz.Context(
            root=self.root, home=self.home, home_override=True, os_name="posix",
            sys_platform="darwin", python_version=(3, 11, 9), dry_run=False, yes=False,
            interactive=True, restart=False, verbose=False, register_mcp=False, start_gateway=False,
            out=out, input_fn=input_fn, which=fake_which, model_runner=fake_model_runner,
            cmd_runner=Recorder(), mcp_runner=None, popen=None, sleep=lambda s: None,
            state_path=self.state_path(), state={"version": 1, "steps": {}})

    def test_eof_inside_model_wizard_does_not_mark_models_done(self):
        ctx = self._ctx(["n"])  # project scope question answered, then input ends

        def fake_setup(**kwargs):
            # Mirrors model_setup.interactive_setup, which swallows EOFError and returns False.
            try:
                kwargs["input_fn"]("model? ")
            except EOFError:
                return False
            return True

        with mock.patch.object(wiz.model_setup, "interactive_setup", side_effect=fake_setup):
            changed = wiz.step_models(ctx, {"platforms": ["codex"]})
        self.assertFalse(changed)
        self.assertNotIn("models", ctx.state["steps"])
        self.assertFalse(self.state_path().exists())
        self.assertIn("models not saved", ctx.out.getvalue())

    def test_completed_model_wizard_still_marks_models_done(self):
        ctx = self._ctx(["n"])

        def fake_setup(**kwargs):
            return True

        with mock.patch.object(wiz.model_setup, "interactive_setup", side_effect=fake_setup):
            changed = wiz.step_models(ctx, {"platforms": ["codex"]})
        self.assertTrue(changed)
        self.assertTrue(wiz.step_done(ctx, "models"))


if __name__ == "__main__":
    unittest.main()
