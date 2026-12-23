from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import git_memory_hook, graph_hook

STUB = (
    "import json, sys\n"
    "with open({log!r}, 'a', encoding='utf-8') as fh:\n"
    "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
)
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


class GraphHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        subprocess.run(["git", "-C", str(self.root), "init"],
                       check=True, capture_output=True)

    def hook(self, name):
        return graph_hook.hooks_dir(self.root) / name

    def states(self, result):
        return {hook["name"]: hook["state"] for hook in result["hooks"]}

    def write_stub(self, body=None):
        tools = self.root / "tools"
        tools.mkdir(exist_ok=True)
        log = self.root / "calls.log"
        code = body if body is not None else STUB.format(log=str(log))
        (tools / "code_graph.py").write_text(code, encoding="utf-8")
        return log

    def commit(self, name="a.txt"):
        (self.root / name).write_text(name, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", name], check=True)
        return subprocess.run(
            ["git", "-C", str(self.root), *GIT_ID, "commit", "-m", name],
            capture_output=True, text=True)

    def test_fresh_install_creates_both_hooks_with_lf_and_shebang(self):
        result = graph_hook.install(self.root)
        self.assertEqual(self.states(result),
                         {"post-commit": "installed", "post-merge": "installed"})
        for name in graph_hook.NAMES:
            raw = self.hook(name).read_bytes()
            self.assertTrue(raw.startswith(b"#!/bin/sh\n"))
            self.assertNotIn(b"\r", raw)
            self.assertIn(graph_hook.BEGIN.encode(), raw)

    def test_second_install_is_unchanged(self):
        graph_hook.install(self.root)
        before = {n: self.hook(n).read_bytes() for n in graph_hook.NAMES}
        result = graph_hook.install(self.root)
        self.assertEqual(self.states(result),
                         {"post-commit": "unchanged", "post-merge": "unchanged"})
        self.assertEqual(before, {n: self.hook(n).read_bytes()
                                  for n in graph_hook.NAMES})

    def test_user_content_before_and_after_is_kept(self):
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\necho before-user\n", encoding="utf-8")
        graph_hook.install(self.root)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("echo after-user\n")
        graph_hook.install(self.root)
        text = path.read_text(encoding="utf-8")
        self.assertIn("echo before-user", text)
        self.assertIn("echo after-user", text)
        self.assertEqual(text.count(graph_hook.BEGIN), 1)
        result = graph_hook.uninstall(self.root)
        self.assertEqual(self.states(result)["post-commit"], "updated")
        restored = path.read_text(encoding="utf-8")
        self.assertIn("echo before-user", restored)
        self.assertIn("echo after-user", restored)
        self.assertNotIn(graph_hook.BEGIN, restored)

    def test_crlf_user_content_is_kept_and_block_is_lf(self):
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"#!/bin/sh\r\necho win-user\r\n")
        graph_hook.install(self.root)
        raw = path.read_bytes()
        self.assertIn(b"echo win-user\r\n", raw)
        block = raw[raw.index(graph_hook.BEGIN.encode()):
                    raw.index(graph_hook.END.encode())]
        self.assertNotIn(b"\r", block)

    def test_coexists_with_memory_capture_hook(self):
        graph_hook.install(self.root)
        memory = git_memory_hook.install(self.root)
        self.assertEqual(memory["state"], "installed")
        text = self.hook("post-commit").read_text(encoding="utf-8")
        self.assertIn(graph_hook.BEGIN, text)
        self.assertIn(git_memory_hook.BEGIN, text)
        graph_hook.uninstall(self.root)
        text = self.hook("post-commit").read_text(encoding="utf-8")
        self.assertNotIn(graph_hook.BEGIN, text)
        self.assertIn(git_memory_hook.BEGIN, text)

    def test_uninstall_removes_file_that_held_only_our_block(self):
        graph_hook.install(self.root)
        result = graph_hook.uninstall(self.root)
        self.assertEqual(self.states(result),
                         {"post-commit": "removed", "post-merge": "removed"})
        self.assertFalse(self.hook("post-commit").exists())
        self.assertFalse(self.hook("post-merge").exists())
        self.assertEqual(self.states(graph_hook.uninstall(self.root)),
                         {"post-commit": "missing", "post-merge": "missing"})

    def test_unmanaged_hook_is_preserved_by_uninstall(self):
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\necho untouched\n", encoding="utf-8")
        result = graph_hook.uninstall(self.root)
        self.assertEqual(self.states(result)["post-commit"], "preserved")
        self.assertEqual(path.read_text(encoding="utf-8"),
                         "#!/bin/sh\necho untouched\n")

    def test_symlink_is_refused(self):
        target = self.root / "elsewhere.sh"
        target.write_text("#!/bin/sh\n", encoding="utf-8")
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(target, path)
        except (OSError, NotImplementedError):
            self.skipTest("OS cannot create symlinks")
        with self.assertRaises(graph_hook.HookError):
            graph_hook.install(self.root)
        self.assertEqual(target.read_text(encoding="utf-8"), "#!/bin/sh\n")
        self.assertFalse(self.hook("post-merge").exists())

    def test_inconsistent_markers_refused_and_nothing_written(self):
        path = self.hook("post-merge")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{graph_hook.BEGIN}\n{graph_hook.BEGIN}\n"
                        f"{graph_hook.END}\n", encoding="utf-8")
        with self.assertRaises(graph_hook.HookError):
            graph_hook.install(self.root)
        self.assertFalse(self.hook("post-commit").exists())
        with self.assertRaises(graph_hook.HookError):
            graph_hook.uninstall(self.root)

    def test_dry_run_writes_nothing(self):
        result = graph_hook.install(self.root, dry_run=True)
        self.assertEqual(self.states(result),
                         {"post-commit": "would-installed",
                          "post-merge": "would-installed"})
        self.assertFalse(self.hook("post-commit").exists())
        self.assertFalse(self.hook("post-merge").exists())
        graph_hook.install(self.root)
        before = self.hook("post-commit").read_bytes()
        result = graph_hook.uninstall(self.root, dry_run=True)
        self.assertEqual(self.states(result),
                         {"post-commit": "would-removed",
                          "post-merge": "would-removed"})
        self.assertEqual(self.hook("post-commit").read_bytes(), before)

    def test_status_reports_missing_installed_unmanaged(self):
        self.assertEqual(self.states(graph_hook.status(self.root)),
                         {"post-commit": "missing", "post-merge": "missing"})
        graph_hook.install(self.root)
        self.assertEqual(self.states(graph_hook.status(self.root)),
                         {"post-commit": "installed", "post-merge": "installed"})
        self.hook("post-merge").write_text("#!/bin/sh\n", encoding="utf-8")
        self.assertEqual(self.states(graph_hook.status(self.root))["post-merge"],
                         "unmanaged")

    def test_non_git_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(graph_hook.HookError):
                graph_hook.install(Path(temp))

    def test_commit_runs_update_with_consent_flag(self):
        log = self.write_stub()
        graph_hook.install(self.root)
        self.assertEqual(self.commit().returncode, 0)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]),
                         ["--root", ".", "update", "--if-consented"])

    def test_failing_stub_does_not_fail_commit(self):
        self.write_stub("import sys\nsys.exit(1)\n")
        graph_hook.install(self.root)
        self.assertEqual(self.commit().returncode, 0)

    def test_content_after_block_still_runs(self):
        marker = self.root / "after-marker.txt"
        self.write_stub()
        graph_hook.install(self.root)
        path = self.hook("post-commit")
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"echo ran > '{marker.as_posix()}'\n")
        self.assertEqual(self.commit().returncode, 0)
        self.assertTrue(marker.is_file())


    def test_python_shebang_hook_is_refused_and_nothing_written(self):
        original = b"#!/usr/bin/env python3\nprint('x')\n"
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(original)
        with self.assertRaises(graph_hook.HookError) as ctx:
            graph_hook.install(self.root)
        self.assertIn("post-commit", str(ctx.exception))
        self.assertIn("python3", str(ctx.exception))
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.hook("post-merge").exists())

    def test_python_refusal_on_second_hook_changes_neither_file(self):
        post_merge = b"#!/usr/bin/env python3\nprint('m')\n"
        path = self.hook("post-merge")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(post_merge)
        with self.assertRaises(graph_hook.HookError):
            graph_hook.install(self.root)
        self.assertFalse(self.hook("post-commit").exists())
        self.assertEqual(path.read_bytes(), post_merge)

    def test_latin1_bytes_survive_install_and_uninstall(self):
        original = b"#!/bin/sh\n# caf\xe9\necho ok\n"
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(original)
        graph_hook.install(self.root)
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(original))
        self.assertIn(b"# caf\xe9\n", raw)
        graph_hook.uninstall(self.root)
        self.assertEqual(path.read_bytes(), original)

    def test_bash_and_variant_shebangs_are_accepted(self):
        cases = {
            "post-commit": b"#!/usr/bin/env bash\necho a\n",
            "post-merge": b"#!/bin/bash -e\r\necho b\r\n",
        }
        for name, content in cases.items():
            path = self.hook(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        result = graph_hook.install(self.root)
        self.assertEqual(self.states(result),
                         {"post-commit": "installed", "post-merge": "installed"})

    def test_windows_sh_exe_shebang_is_accepted(self):
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"#!C:/Program Files/Git/usr/bin/sh.exe\necho w\n")
        self.assertEqual(self.states(graph_hook.install(self.root))["post-commit"],
                         "installed")

    def test_warning_present_when_user_code_ends_with_exit(self):
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\necho x\nexit 0\n", encoding="utf-8")
        result = graph_hook.install(self.root)
        by_name = {hook["name"]: hook for hook in result["hooks"]}
        self.assertIn("warning", by_name["post-commit"])
        self.assertIn("will not run", by_name["post-commit"]["warning"])
        self.assertNotIn("warning", by_name["post-merge"])
        self.assertEqual(path.read_text(encoding="utf-8").splitlines().count("exit 0"), 1)

    def test_block_starts_with_the_running_interpreter_path(self):
        odd = "/opt/my dir/it's/python3"
        with mock.patch.object(sys, "executable", odd):
            graph_hook.install(self.root)
            body = graph_hook.block_body()
        text = self.hook("post-commit").read_text(encoding="utf-8")
        self.assertIn("for c in '/opt/my dir/it'\"'\"'s/python3' python3.11", text)
        line = next(line for line in body.splitlines() if line.startswith("  for c in "))
        if os.name != "nt":
            script = line.strip()[:-len("; do")] + '; do printf "%s\\n" "$c"; break; done'
            out = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
            self.assertEqual(out.stdout, odd + "\n")

    def test_backslashes_become_forward_slashes_and_empty_executable_uses_fallbacks(self):
        with mock.patch.object(sys, "executable", "C:\\Python311\\python.exe"):
            self.assertIn("for c in C:/Python311/python.exe python3.11",
                          graph_hook.block_body())
        with mock.patch.object(sys, "executable", ""):
            self.assertIn("for c in python3.11 python3 python py;", graph_hook.block_body())

    def test_new_interpreter_updates_block_and_same_one_is_unchanged(self):
        with mock.patch.object(sys, "executable", "/opt/py-a/python3"):
            self.assertEqual(self.states(graph_hook.install(self.root)),
                             {"post-commit": "installed", "post-merge": "installed"})
        with mock.patch.object(sys, "executable", "/opt/py-b/python3"):
            self.assertEqual(self.states(graph_hook.install(self.root)),
                             {"post-commit": "updated", "post-merge": "updated"})
            text = self.hook("post-commit").read_text(encoding="utf-8")
            self.assertIn("/opt/py-b/python3", text)
            self.assertNotIn("/opt/py-a/python3", text)
            self.assertEqual(self.states(graph_hook.install(self.root)),
                             {"post-commit": "unchanged", "post-merge": "unchanged"})

    @unittest.skipIf(os.name == "nt", "POSIX sh only")
    def test_hook_runs_without_python_on_path(self):
        if sys.version_info < (3, 11):
            self.skipTest("the stub needs Python 3.11+ (sys.executable)")
        log = self.write_stub()
        graph_hook.install(self.root)
        bin_dir = Path(self.temp.name) / "bin"
        bin_dir.mkdir()
        for tool in ("git", "sh"):
            found = shutil.which(tool)
            self.assertIsNotNone(found)
            os.symlink(found, bin_dir / tool)
        self.assertIsNone(shutil.which("python3.11", path=str(bin_dir)))
        env = {"PATH": str(bin_dir), "HOME": self.temp.name}
        (self.root / "a.txt").write_text("a.txt", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "a.txt"], check=True,
                       env=env, capture_output=True)
        result = subprocess.run(
            ["git", "-C", str(self.root), *GIT_ID, "commit", "-m", "a.txt"],
            capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(log.read_text(encoding="utf-8").splitlines()[0]),
                         ["--root", ".", "update", "--if-consented"])

    def test_warning_absent_for_plain_hook_and_for_exit_after_block(self):
        result = graph_hook.install(self.root)
        self.assertFalse(any("warning" in hook for hook in result["hooks"]))
        path = self.hook("post-commit")
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("exit 0\n")
        result = graph_hook.install(self.root)
        self.assertFalse(any("warning" in hook for hook in result["hooks"]))


    def test_existing_hook_without_shebang_gets_one(self):
        path = self.hook("post-commit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"echo no-shebang\n")
        self.assertEqual(self.states(graph_hook.install(self.root))["post-commit"],
                         "installed")
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b"#!/bin/sh\necho no-shebang\n"))
        self.assertEqual(raw.count(graph_hook.BEGIN.encode()), 1)
        self.assertEqual(self.states(graph_hook.install(self.root))["post-commit"],
                         "unchanged")


MEMORY_STUB = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "root = Path(sys.argv[sys.argv.index('--root') + 1])\n"
    "(root / 'hook-ran.json').write_text(json.dumps(sys.argv[1:]))\n"
)


class BothHooksTests(unittest.TestCase):
    def test_both_hooks_in_either_order_run_on_one_commit(self):
        for order in (("graph", "memory"), ("memory", "graph")):
            with self.subTest(order=order):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                root = Path(temp.name) / "both hooks"
                root.mkdir()
                subprocess.run(["git", "-C", str(root), "init"],
                               check=True, capture_output=True)
                tools = root / "tools"
                tools.mkdir()
                log = root / "calls.log"
                (tools / "code_graph.py").write_text(
                    STUB.format(log=str(log)), encoding="utf-8")
                (tools / "universal_teamwork.py").write_text(
                    MEMORY_STUB, encoding="utf-8")
                for name in order:
                    if name == "graph":
                        graph_hook.install(root)
                    else:
                        git_memory_hook.install(root)
                (root / "a.txt").write_text("a\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(root), "add", "a.txt"],
                               check=True, capture_output=True)
                result = subprocess.run(
                    ["git", "-C", str(root), *GIT_ID, "commit", "-m", "both"],
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("cannot spawn", result.stderr)
                self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)
                self.assertTrue((root / "hook-ran.json").is_file())


if __name__ == "__main__":
    unittest.main()
