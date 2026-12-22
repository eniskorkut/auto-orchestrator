"""Code navigation ships to every installer platform, and Claude Code is the fifth.

Simulated install checks only: they run the installer into temporary target
directories and never touch a real IDE, home directory or this repository.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from tools import install as install_module, model_registry
from tools.install import (CLAUDE_POINTER, Conflict, END, START, install,
                           main, uninstall)

ROOT = Path(__file__).resolve().parents[1]
CODE_NAV_MODULES = ('code_graph.py', 'graph_types.py', 'graph_python.py',
                    'graph_treesitter.py', 'graph_hook.py')
PLATFORMS = ('codex', 'opencode', 'antigravity', 'cursor', 'claude')
GUIDE = 'references/code-navigation.md'


def _fake_list_models(platform, *, runner=None, which=None, timeout=20.0):
    return {'platform': platform, 'status': 'missing', 'models': [],
            'source': 'fake', 'cli_version': None, 'detail': 'not listed in tests'}


class _TempTargetCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dest = Path(self.temp.name)
        patcher = mock.patch.object(model_registry, 'list_models', _fake_list_models)
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, platform='all', dry=False, dest=None):
        return install(dest or self.dest, platform, 'inherit', dry, False)

    def snapshot(self, root):
        """Bytes of every file under the installed .claude tree plus CLAUDE.md."""
        files = {}
        claude = root / '.claude'
        if claude.is_dir():
            for path in claude.rglob('*'):
                if path.is_file():
                    files[path.relative_to(root).as_posix()] = path.read_bytes()
        if (root / 'CLAUDE.md').is_file():
            files['CLAUDE.md'] = (root / 'CLAUDE.md').read_bytes()
        return files


class CodeNavShippedPerPlatformTests(_TempTargetCase):
    def test_each_platform_ships_graph_modules_guide_and_skill(self):
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                with tempfile.TemporaryDirectory() as tmp:
                    dest = Path(tmp)
                    self.install(platform, dest=dest)
                    for name in CODE_NAV_MODULES:
                        self.assertTrue((dest / 'tools' / name).is_file(), name)
                    guide = dest / '.agents/skills/auto-orchestrator' / GUIDE
                    self.assertTrue(guide.is_file(), 'shared guide')
                    self.assertTrue((dest / '.agents/skills/auto-orchestrator/SKILL.md').is_file())
                    if platform == 'claude':
                        self.assertTrue((dest / '.claude/skills/auto-orchestrator/SKILL.md').is_file())
                        self.assertTrue((dest / '.claude/skills/auto-orchestrator' / GUIDE).is_file())
                        self.assertIn(START, (dest / 'CLAUDE.md').read_text(encoding='utf-8'))
                    else:
                        self.assertFalse((dest / '.claude').exists())
                        self.assertFalse((dest / 'CLAUDE.md').exists())

    def test_graph_cli_grep_runs_from_installed_target(self):
        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                with tempfile.TemporaryDirectory() as tmp:
                    dest = Path(tmp)
                    self.install(platform, dest=dest)
                    process = subprocess.run(
                        [sys.executable, str(dest / 'tools/code_graph.py'),
                         '--root', str(dest), 'grep', 'def main', '--limit', '1'],
                        cwd=str(dest), env=env, capture_output=True, text=True,
                        timeout=120)
                    self.assertEqual(process.returncode, 0, process.stderr[-800:])
                    self.assertIn('def main', process.stdout)

    def test_all_installs_five_platforms(self):
        self.install('all')
        self.assertTrue((self.dest / '.codex/agents/auto_tester.toml').is_file())
        self.assertTrue((self.dest / '.opencode/agents/auto_tester.md').is_file())
        self.assertTrue((self.dest / '.agents/agents/auto_tester.md').is_file())
        self.assertTrue((self.dest / '.cursor/agents/auto_planner.md').is_file())
        self.assertTrue((self.dest / '.claude/skills/auto-orchestrator/SKILL.md').is_file())
        self.assertTrue((self.dest / '.claude/skills/auto-orchestrator' / GUIDE).is_file())
        text = (self.dest / 'CLAUDE.md').read_text(encoding='utf-8')
        self.assertEqual(text.count(START), 1)
        self.assertIn('.claude/skills/auto-orchestrator/SKILL.md', text)
        for name in CODE_NAV_MODULES:
            self.assertTrue((self.dest / 'tools' / name).is_file(), name)


class ClaudePlatformTests(_TempTargetCase):
    def test_existing_claude_md_content_is_preserved(self):
        user = '# My project\nKeep security checks.\n'
        (self.dest / 'CLAUDE.md').write_text(user, encoding='utf-8')
        self.install('claude')
        text = (self.dest / 'CLAUDE.md').read_text(encoding='utf-8')
        self.assertTrue(text.startswith(user.rstrip()))
        self.assertIn('Keep security checks.', text)
        self.assertEqual(text.count(START), 1)
        self.assertEqual(text.count(END), 1)

    def test_second_run_is_idempotent(self):
        (self.dest / 'CLAUDE.md').write_text('# My project\n', encoding='utf-8')
        self.install('claude')
        first = self.snapshot(self.dest)
        results = dict(self.install('claude'))
        self.assertEqual(first, self.snapshot(self.dest))
        self.assertEqual(results['CLAUDE.md'], 'unchanged')
        self.assertEqual((self.dest / 'CLAUDE.md').read_text(encoding='utf-8').count(START), 1)

    def test_dry_run_writes_nothing(self):
        results = dict(self.install('claude', dry=True))
        self.assertEqual(results['CLAUDE.md'], 'updated')
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_dry_run_leaves_existing_claude_md_untouched(self):
        user = '# My project\n'
        (self.dest / 'CLAUDE.md').write_text(user, encoding='utf-8')
        self.install('claude', dry=True)
        self.assertEqual((self.dest / 'CLAUDE.md').read_text(encoding='utf-8'), user)
        self.assertFalse((self.dest / '.claude').exists())

    def test_managed_block_is_upgraded_in_place(self):
        (self.dest / 'CLAUDE.md').write_text('# My project\n', encoding='utf-8')
        self.install('claude')
        path = self.dest / 'CLAUDE.md'
        text = path.read_text(encoding='utf-8')
        path.write_text(text.replace('## Auto-Orchestrator (installed)',
                                     'old pointer text'), encoding='utf-8')
        self.install('claude')
        restored = path.read_text(encoding='utf-8')
        self.assertIn(CLAUDE_POINTER, restored)
        self.assertTrue(restored.startswith('# My project'))

    def test_uninstall_removes_pointer_and_skill_and_keeps_user_text(self):
        user = '# My project\nKeep security checks.\n'
        (self.dest / 'CLAUDE.md').write_text(user, encoding='utf-8')
        self.install('claude')
        uninstall(self.dest)
        self.assertFalse((self.dest / '.claude/skills/auto-orchestrator/SKILL.md').exists())
        text = (self.dest / 'CLAUDE.md').read_text(encoding='utf-8')
        self.assertNotIn(START, text)
        self.assertIn('Keep security checks.', text)

    def test_uninstall_removes_claude_md_it_created(self):
        self.install('claude')
        uninstall(self.dest)
        self.assertFalse((self.dest / 'CLAUDE.md').exists())

    def test_user_modified_claude_skill_is_preserved_without_partial_install(self):
        skill = self.dest / '.claude/skills/auto-orchestrator/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('my own skill\n', encoding='utf-8')
        with self.assertRaises(Conflict):
            self.install('claude')
        self.assertEqual(skill.read_text(encoding='utf-8'), 'my own skill\n')
        self.assertFalse((self.dest / 'CLAUDE.md').exists())
        self.assertFalse((self.dest / 'tools').exists())

    def test_invalid_claude_md_markers_refuse_before_writes(self):
        (self.dest / 'CLAUDE.md').write_text(START + '\nno end marker\n', encoding='utf-8')
        with self.assertRaises(Conflict):
            self.install('claude')
        self.assertFalse((self.dest / '.claude').exists())

    def test_cli_accepts_claude_platform(self):
        out = StringIO()
        with redirect_stdout(out):
            code = main(['--target', str(self.dest), '--platform', 'claude', '--skip-models'])
        self.assertEqual(code, 0)
        self.assertTrue((self.dest / '.claude/skills/auto-orchestrator/SKILL.md').is_file())
        self.assertTrue((self.dest / 'CLAUDE.md').is_file())


class OtherPlatformsUnchangedTests(_TempTargetCase):
    def test_codex_install_does_not_create_claude_files(self):
        self.install('codex')
        self.assertFalse((self.dest / 'CLAUDE.md').exists())
        self.assertFalse((self.dest / '.claude').exists())

    def test_scoped_reinstall_does_not_prune_claude_integration(self):
        self.install('all')
        self.install('codex')
        self.assertTrue((self.dest / '.claude/skills/auto-orchestrator/SKILL.md').is_file())
        self.assertIn(START, (self.dest / 'CLAUDE.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
