from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import git_memory_hook

GIT_ID = ["-c", "user.name=T", "-c", "user.email=t@example.invalid"]
REPO = Path(__file__).resolve().parents[1]
REAL_PYTHON = sys.executable
STUB = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "root = Path(sys.argv[sys.argv.index('--root') + 1])\n"
    "(root / 'hook-ran.json').write_text(json.dumps(sys.argv[1:]))\n"
)
# The block as written by the first version of this module (CRLF on Windows).
OLD_BLOCK_LINES = [
    "# auto-orchestrator:memory-capture:begin",
    "if command -v git >/dev/null 2>&1; then",
    "  ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0",
    "  cd \"$ROOT\" || exit 0",
    "  if [ -f \"$ROOT/tools/universal_teamwork.py\" ]; then",
    "    if command -v python3.11 >/dev/null 2>&1; then",
    "      PY=python3.11",
    "    elif command -v python3 >/dev/null 2>&1; then",
    "      PY=python3",
    "    else",
    "      exit 0",
    "    fi",
    "    \"$PY\" \"$ROOT/tools/universal_teamwork.py\" --root \"$ROOT\" \\",
    "      --platform \"${AO_PLATFORM:-unknown}\" memory capture >/dev/null 2>&1 || true",
    "  fi",
    "fi",
    "# auto-orchestrator:memory-capture:end",
]
BEGIN = git_memory_hook.BEGIN.encode()
END = git_memory_hook.END.encode()


class GitMemoryHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        subprocess.run(["git", "-C", str(self.root), "init"],
                       check=True, capture_output=True)

    def tool_path(self, *extra):
        """PATH with Git's own directories (Git runs hooks through sh from
        PATH) plus the given extra directories and no Python of its own."""
        git = shutil.which("git")
        sh = shutil.which("sh")
        if not git or not sh:
            self.skipTest("git and sh are required")
        dirs = [str(extra_dir) for extra_dir in extra]
        dirs += [str(Path(git).parent), str(Path(sh).parent)]
        for name in ("python3.11", "python3", "python", "py"):
            if shutil.which(name, path=os.pathsep.join(dirs[len(extra):])):
                self.skipTest(f"{name} is on the Git directories PATH")
        return os.pathsep.join(dirs)

    def hook(self) -> Path:
        return git_memory_hook.hook_path(self.root)

    def write_hook(self, data: bytes) -> Path:
        path = self.hook()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def write_stub(self, root=None):
        root = root or self.root
        tools = root / "tools"
        tools.mkdir(exist_ok=True)
        (tools / "universal_teamwork.py").write_text(STUB, encoding="utf-8")

    def commit(self, root=None, env=None):
        root = root or self.root
        (root / "README.md").write_text("hook\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "."], check=True,
                       capture_output=True, env=env)
        return subprocess.run(
            ["git", "-C", str(root), *GIT_ID, "commit", "-m", "hook"],
            capture_output=True, text=True, env=env)

    def test_install_preserves_existing_hook_and_uninstall_restores_it(self):
        path = self.write_hook(b"#!/bin/sh\necho user-hook\n")
        installed = git_memory_hook.install(self.root)
        self.assertEqual(installed["state"], "installed")
        text = path.read_text(encoding="utf-8")
        self.assertIn("echo user-hook", text)
        self.assertIn(git_memory_hook.BEGIN, text)
        if os.name != "nt":
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR)
        self.assertTrue(git_memory_hook.status(self.root)["managed"])
        removed = git_memory_hook.uninstall(self.root)
        self.assertEqual(removed["state"], "updated")
        restored = path.read_text(encoding="utf-8")
        self.assertIn("echo user-hook", restored)
        self.assertNotIn(git_memory_hook.BEGIN, restored)

    def test_hook_is_idempotent_and_does_not_touch_unmanaged_hook(self):
        path = self.write_hook(b"#!/bin/sh\necho untouched\n")
        self.assertEqual(git_memory_hook.uninstall(self.root)["state"],
                         "preserved")
        self.assertIn("echo untouched", path.read_text(encoding="utf-8"))
        first = git_memory_hook.install(self.root)
        second = git_memory_hook.install(self.root)
        self.assertEqual(first["state"], "installed")
        self.assertEqual(second["state"], "unchanged")
        self.assertEqual(path.read_text(encoding="utf-8").count(
            git_memory_hook.BEGIN), 1)

    def test_commit_runs_the_managed_capture_hook(self):
        self.write_stub()
        git_memory_hook.install(self.root)
        result = self.commit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("cannot spawn", result.stderr)
        ran = json.loads((self.root / "hook-ran.json").read_text(encoding="utf-8"))
        self.assertEqual(ran[0], "--root")
        self.assertIn("--platform", ran)
        self.assertEqual(ran[-2:], ["memory", "capture"])

    def test_new_hook_file_is_lf_with_shebang(self):
        git_memory_hook.install(self.root)
        raw = self.hook().read_bytes()
        self.assertTrue(raw.startswith(b"#!/bin/sh\n"))
        self.assertNotIn(b"\r", raw)
        self.assertEqual(git_memory_hook.install(self.root)["state"], "unchanged")

    def test_missing_shebang_is_added_and_user_line_kept(self):
        self.write_hook(b"echo user-line\n")
        self.assertEqual(git_memory_hook.install(self.root)["state"], "installed")
        raw = self.hook().read_bytes()
        self.assertTrue(raw.startswith(b"#!/bin/sh\necho user-line\n"))
        self.assertEqual(git_memory_hook.uninstall(self.root)["state"], "updated")
        restored = self.hook().read_bytes()
        self.assertIn(b"echo user-line\n", restored)
        self.assertNotIn(BEGIN, restored)

    def test_non_utf8_user_bytes_survive_install_and_uninstall(self):
        original = b"#!/bin/sh\n# caf\xe9\necho ok\r\n"
        self.write_hook(original)
        git_memory_hook.install(self.root)
        self.assertTrue(self.hook().read_bytes().startswith(original))
        git_memory_hook.uninstall(self.root)
        self.assertEqual(self.hook().read_bytes(), original)

    def test_python_shebang_is_refused_and_nothing_changes(self):
        original = b"#!/usr/bin/env python3\nprint('x')\n"
        self.write_hook(original)
        with self.assertRaises(git_memory_hook.HookError) as ctx:
            git_memory_hook.install(self.root)
        self.assertIn("python3", str(ctx.exception))
        self.assertEqual(self.hook().read_bytes(), original)

    def test_old_crlf_block_is_repaired_once(self):
        old = b"#!/bin/sh\r\necho user\r\n" + "\r\n".join(OLD_BLOCK_LINES).encode() + b"\r\n"
        self.write_hook(old)
        self.assertEqual(git_memory_hook.install(self.root)["state"], "updated")
        raw = self.hook().read_bytes()
        self.assertTrue(raw.startswith(b"#!/bin/sh\r\necho user\r\n"))
        self.assertEqual(raw.count(BEGIN), 1)
        self.assertEqual(raw.count(END), 1)
        self.assertNotIn(b"\r", raw[raw.index(BEGIN):])
        self.assertEqual(git_memory_hook.install(self.root)["state"], "unchanged")

    def test_old_lf_block_without_shebang_is_repaired(self):
        old = "\n".join(OLD_BLOCK_LINES).encode() + b"\n"
        self.write_hook(old)
        self.assertEqual(git_memory_hook.install(self.root)["state"], "updated")
        raw = self.hook().read_bytes()
        self.assertTrue(raw.startswith(b"#!/bin/sh\n# auto-orchestrator"))
        self.assertEqual(raw.count(BEGIN), 1)
        self.assertNotIn(b"\r", raw)
        self.assertEqual(git_memory_hook.install(self.root)["state"], "unchanged")

    def test_failing_python3_on_path_is_skipped(self):
        self.write_stub()
        bin_dir = self.root.parent / "fake-bin-python3"
        bin_dir.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, bin_dir, True)
        fake = bin_dir / "python3"
        fake.write_text("#!/bin/sh\nexit 9009\n", encoding="utf-8")
        wrapper = bin_dir / "python"
        wrapper.write_text(f'#!/bin/sh\nexec "{REAL_PYTHON.replace(chr(92), "/")}" "$@"\n',
                           encoding="utf-8")
        for item in (fake, wrapper):
            item.chmod(0o755)
        env = dict(os.environ, PATH=self.tool_path(bin_dir))
        with mock.patch.object(sys, "executable", ""):
            git_memory_hook.install(self.root)
        result = self.commit(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "hook-ran.json").is_file())

    def test_missing_python_keeps_user_line_and_commit_succeeds(self):
        self.write_stub()
        marker = self.root / "after-marker.txt"
        with mock.patch.object(sys, "executable", ""):
            git_memory_hook.install(self.root)
        with self.hook().open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"echo ran > '{marker.as_posix()}'\n")
        env = dict(os.environ, PATH=self.tool_path())
        result = self.commit(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("cannot spawn", result.stderr)
        self.assertTrue(marker.is_file())
        self.assertFalse((self.root / "hook-ran.json").exists())

    def test_project_path_with_space_is_captured(self):
        project = self.root / "my project"
        project.mkdir()
        subprocess.run(["git", "-C", str(project), "init"],
                       check=True, capture_output=True)
        self.write_stub(project)
        git_memory_hook.install(project)
        result = self.commit(root=project)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("cannot spawn", result.stderr)
        self.assertTrue((project / "hook-ran.json").is_file())

    def test_real_commit_records_a_git_observation(self):
        project = self.root / "real project"
        project.mkdir()
        subprocess.run(["git", "-C", str(project), "init"],
                       check=True, capture_output=True)
        tools = project / "tools"
        tools.mkdir()
        for source in (REPO / "tools").glob("*.py"):
            shutil.copy(source, tools / source.name)
        home = self.root / "home"
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                   AUTO_ORCHESTRATOR_HOME=str(home / ".auto-orchestrator"))
        git_memory_hook.install(project)
        result = self.commit(root=project, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("cannot spawn", result.stderr)
        head = subprocess.run(["git", "-C", str(project), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        database = project / ".auto-orchestrator" / "memory.sqlite3"
        with contextlib.closing(sqlite3.connect(str(database))) as conn:
            rows = conn.execute(
                "SELECT kind, commit_sha FROM observations").fetchall()
        self.assertEqual(rows, [("git_commit", head)])

    def test_non_git_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(git_memory_hook.HookError):
                git_memory_hook.install(Path(temp))


if __name__ == "__main__":
    unittest.main()
