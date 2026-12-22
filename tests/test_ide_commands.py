"""Same teamwork and grill-me commands in every IDE, and Claude Code hooks (ADR-0008, ADR-0007)."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from tools import claude_hooks
from tools import universal_teamwork
from tools.install import ALL_PLATFORMS, Conflict, MANIFEST_RELATIVE, install, uninstall

ROOT = Path(__file__).resolve().parents[1]
TEAMWORK_SOURCE = ROOT / '.agents/skills/teamwork/SKILL.md'
GRILL_SOURCE = ROOT / '.agents/skills/grill-me/SKILL.md'
MODELS_SOURCE = ROOT / '.agents/skills/models/SKILL.md'
SETTINGS = Path(claude_hooks.SETTINGS_RELATIVE)
OLD_CODEX_TEAMWORK = b'# Old Codex teamwork copy\n'


def _env(home: str) -> dict:
    env = dict(os.environ)
    env.update({'USERPROFILE': home, 'HOME': home,
                'AUTO_ORCHESTRATOR_HOME': str(Path(home) / 'aoh')})
    return env


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PlatformShipsTeamworkTests(unittest.TestCase):
    """One real install per platform, shared by all tests of that platform."""

    platform = None

    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        cls.dest = Path(cls._temp.name)
        install(cls.dest, cls.platform, 'inherit', False, False)

    @classmethod
    def tearDownClass(cls):
        cls._temp.cleanup()

    def test_teamwork_ships_at_agents_path_with_identical_content(self):
        shipped = self.dest / '.agents/skills/teamwork/SKILL.md'
        self.assertTrue(shipped.is_file())
        self.assertEqual(shipped.read_bytes(), TEAMWORK_SOURCE.read_bytes())

    def test_old_codex_teamwork_copy_is_not_shipped(self):
        self.assertFalse((self.dest / '.codex/skills/teamwork').exists())


def _make_platform_class(name, platform):
    return type(name, (PlatformShipsTeamworkTests,), {'platform': platform})


for _platform in ALL_PLATFORMS:
    globals()[f'Teamwork_{_platform}'] = _make_platform_class(
        f'Teamwork_{_platform}', _platform)


class ClaudeInstallTests(unittest.TestCase):
    """Claude Code gets the shared skills and its hook settings."""

    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        cls.dest = Path(cls._temp.name)
        install(cls.dest, 'claude', 'inherit', False, False)

    @classmethod
    def tearDownClass(cls):
        cls._temp.cleanup()

    def test_three_shared_skills_are_identical_copies(self):
        pairs = {
            'teamwork': TEAMWORK_SOURCE,
            'grill-me': GRILL_SOURCE,
            'models': MODELS_SOURCE,
        }
        for name, source in pairs.items():
            copy = self.dest / '.claude/skills' / name / 'SKILL.md'
            self.assertTrue(copy.is_file(), name)
            self.assertEqual(copy.read_bytes(), source.read_bytes(), name)

    def test_auto_orchestrator_skill_is_in_claude_root(self):
        self.assertTrue((self.dest / '.claude/skills/auto-orchestrator/SKILL.md').is_file())

    def test_settings_have_four_events_pointing_at_the_bridge(self):
        data = json.loads((self.dest / SETTINGS).read_text(encoding='utf-8'))
        self.assertTrue(claude_hooks.installed((self.dest / SETTINGS).read_text(encoding='utf-8')))
        bridge = str((self.dest / 'tools/hook_bridge.py').resolve())
        for event in claude_hooks.EVENTS:
            handler = data['hooks'][event][0]['hooks'][0]
            self.assertEqual(handler['args'][0], bridge, event)
            self.assertEqual(handler['args'][1], 'claude', event)
        self.assertEqual(len(data['hooks']), 4)

    def test_hook_bridge_runs_from_settings_without_output(self):
        data = json.loads((self.dest / SETTINGS).read_text(encoding='utf-8'))
        handler = data['hooks']['SubagentStart'][0]['hooks'][0]
        with tempfile.TemporaryDirectory() as home:
            proc = subprocess.run(
                [handler['command'], *handler['args']],
                input=json.dumps({'session_id': 's1', 'agent_id': 'A',
                                  'hook_event_name': 'SubagentStart'}),
                capture_output=True, text=True, cwd=str(self.dest),
                env=_env(home), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), '')
        runs = list((self.dest / '.auto-orchestrator/runs').glob('*.jsonl'))
        self.assertTrue(runs)
        self.assertIn('agent-start', runs[0].read_text(encoding='utf-8'))


class ClaudeSettingsTests(unittest.TestCase):
    """Each test uses its own project so settings state is not shared."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.dest = Path(self._temp.name)
        self.original = '{"permissions":{"allow":["Bash(ls:*)"]}}'

    def tearDown(self):
        self._temp.cleanup()

    def _write_settings(self, text):
        path = self.dest / SETTINGS
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def _settings_data(self):
        return json.loads((self.dest / SETTINGS).read_text(encoding='utf-8'))

    def test_existing_user_settings_survive_install_reinstall_and_uninstall(self):
        self._write_settings(self.original)
        install(self.dest, 'claude', 'inherit', False, False)
        data = self._settings_data()
        self.assertEqual(data['permissions'], {'allow': ['Bash(ls:*)']})
        self.assertIn('hooks', data)
        results = dict(install(self.dest, 'claude', 'inherit', False, False))
        self.assertEqual(results[SETTINGS.as_posix()], 'unchanged')
        self.assertEqual(self._settings_data()['permissions'], {'allow': ['Bash(ls:*)']})
        uninstall(self.dest)
        self.assertEqual(json.loads((self.dest / SETTINGS).read_text(encoding='utf-8')),
                         json.loads(self.original))

    def test_created_settings_file_is_deleted_by_uninstall(self):
        install(self.dest, 'claude', 'inherit', False, False)
        self.assertTrue((self.dest / SETTINGS).is_file())
        uninstall(self.dest)
        self.assertFalse((self.dest / SETTINGS).exists())

    def test_dry_run_reports_would_create_and_writes_nothing(self):
        results = dict(install(self.dest, 'claude', 'inherit', True, False))
        self.assertEqual(results[SETTINGS.as_posix()], 'would-create')
        self.assertFalse((self.dest / SETTINGS).exists())

    def test_dry_run_reports_would_update_for_existing_settings(self):
        self._write_settings(self.original)
        results = dict(install(self.dest, 'claude', 'inherit', True, False))
        self.assertEqual(results[SETTINGS.as_posix()], 'would-update')
        self.assertEqual((self.dest / SETTINGS).read_text(encoding='utf-8'), self.original)

    def test_malformed_settings_conflict_and_no_file_is_written(self):
        self._write_settings('{"hooks": ')
        with self.assertRaises(Conflict):
            install(self.dest, 'claude', 'inherit', False, False)
        self.assertFalse((self.dest / 'AGENTS.md').exists())
        self.assertFalse((self.dest / 'CLAUDE.md').exists())
        self.assertFalse((self.dest / '.agents').exists())
        self.assertFalse((self.dest / '.claude/skills').exists())
        self.assertFalse((self.dest / MANIFEST_RELATIVE).exists())
        self.assertEqual((self.dest / SETTINGS).read_text(encoding='utf-8'), '{"hooks": ')

    def test_uninstall_reports_problem_when_settings_were_broken_later(self):
        install(self.dest, 'claude', 'inherit', False, False)
        broken = '{"hooks": '
        self._write_settings(broken)
        results = dict(uninstall(self.dest))
        self.assertTrue(results[SETTINGS.as_posix()].startswith('problem'))
        self.assertEqual((self.dest / SETTINGS).read_text(encoding='utf-8'), broken)
        self.assertTrue((self.dest / MANIFEST_RELATIVE).is_file())

    def test_scoped_cursor_reinstall_keeps_claude_files(self):
        install(self.dest, 'claude', 'inherit', False, False)
        install(self.dest, 'cursor', 'inherit', False, False)
        self.assertTrue((self.dest / '.claude/skills/teamwork/SKILL.md').is_file())
        self.assertTrue((self.dest / '.claude/skills/grill-me/SKILL.md').is_file())
        self.assertTrue((self.dest / '.claude/skills/models/SKILL.md').is_file())
        self.assertTrue(claude_hooks.installed((self.dest / SETTINGS).read_text(encoding='utf-8')))

    def test_manifest_without_claude_hooks_key_is_tolerated(self):
        install(self.dest, 'claude', 'inherit', False, False)
        manifest_path = self.dest / MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest.pop('claude_hooks', None)
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        install(self.dest, 'claude', 'inherit', False, False)
        self.assertTrue(claude_hooks.installed((self.dest / SETTINGS).read_text(encoding='utf-8')))

    def test_settings_file_is_not_recorded_in_manifest_files(self):
        install(self.dest, 'claude', 'inherit', False, False)
        manifest = json.loads((self.dest / MANIFEST_RELATIVE).read_text(encoding='utf-8'))
        self.assertNotIn(SETTINGS.as_posix(), manifest['files'])
        self.assertEqual(manifest['claude_hooks']['path'], SETTINGS.as_posix())


class ProjectUpgradeTests(unittest.TestCase):
    """An old project with the Codex teamwork copy from before ADR-0008."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.dest = Path(self._temp.name)
        self.old = self.dest / '.codex/skills/teamwork/SKILL.md'

    def tearDown(self):
        self._temp.cleanup()

    def _simulate_old_codex_copy(self, on_disk: bytes):
        install(self.dest, 'codex', 'inherit', False, False)
        self.old.parent.mkdir(parents=True, exist_ok=True)
        self.old.write_bytes(on_disk)
        manifest_path = self.dest / MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        relative = '.codex/skills/teamwork/SKILL.md'
        manifest['files'][relative] = _sha(OLD_CODEX_TEAMWORK)
        manifest['created'].append(relative)
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')

    def test_unmodified_old_codex_teamwork_is_pruned(self):
        self._simulate_old_codex_copy(OLD_CODEX_TEAMWORK)
        results = dict(install(self.dest, 'codex', 'inherit', False, False))
        self.assertEqual(results['.codex/skills/teamwork/SKILL.md'], 'removed-obsolete')
        self.assertFalse(self.old.exists())
        self.assertTrue((self.dest / '.agents/skills/teamwork/SKILL.md').is_file())

    def test_user_modified_old_codex_teamwork_is_kept(self):
        self._simulate_old_codex_copy(b'# My own teamwork notes\n')
        install(self.dest, 'codex', 'inherit', False, False)
        self.assertEqual(self.old.read_bytes(), b'# My own teamwork notes\n')
        self.assertTrue((self.dest / '.agents/skills/teamwork/SKILL.md').is_file())


class UniversalTeamworkClaudeTests(unittest.TestCase):

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.home = self._temp.name
        self.root = str(Path(self.home) / 'project')
        Path(self.root).mkdir()

    def tearDown(self):
        self._temp.cleanup()

    def test_claude_is_a_native_platform_and_a_valid_platform(self):
        self.assertIn('claude', universal_teamwork.NATIVE_PLATFORMS)
        self.assertEqual(universal_teamwork._platform(Namespace(platform='claude')), 'claude')
        self.assertEqual(universal_teamwork._native_platform(Namespace(platform='claude')), 'claude')

    def test_ide_status_accepts_claude(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'tools/universal_teamwork.py'),
             '--root', self.root, '--platform', 'claude', 'ide', 'status'],
            capture_output=True, text=True, env=_env(self.home), timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn('platform must be', proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['platform'], 'claude')

    def test_ide_prepare_accepts_claude_target(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'tools/universal_teamwork.py'),
             '--root', self.root, '--platform', 'codex', 'ide', 'prepare',
             '--target-platform', 'claude'],
            capture_output=True, text=True, env=_env(self.home), timeout=120)
        self.assertNotIn('invalid choice', proc.stderr)
        self.assertNotIn('platform must be', proc.stdout + proc.stderr)


if __name__ == '__main__':
    unittest.main()
