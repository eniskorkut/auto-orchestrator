import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
from tools import doctor, install as install_module, model_registry
from tools.install import (Conflict, END, IGNORE_LINES, MANIFEST_RELATIVE,
                           START, V78_MODULES, V80_MODULES, V82_MODULES,
                           install, uninstall)

ROOT = Path(__file__).resolve().parents[1]


def _fake_list_models(platform, *, runner=None, which=None, timeout=20.0):
    """Hermetic stand-in for the real CLI listing: codex offers two models, others are missing."""
    if platform != 'codex':
        return {'platform': platform, 'status': 'missing', 'models': [], 'source': 'fake',
                'cli_version': None, 'detail': 'not listed in tests'}
    efforts = ['low', 'medium', 'high', 'xhigh', 'max']
    return {'platform': 'codex', 'status': 'ok', 'source': 'fake', 'cli_version': '0', 'detail': 'fake', 'models': [
        {'id': 'gpt-6-sol', 'display': 'GPT-6-Sol', 'efforts': efforts + ['ultra'], 'default_effort': 'medium', 'fixed_effort': False},
        {'id': 'gpt-6-luna', 'display': 'GPT-6-Luna', 'efforts': efforts, 'default_effort': 'medium', 'fixed_effort': False},
    ]}


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.dest=Path(self.temp.name)
        patcher=mock.patch.object(model_registry,'list_models',_fake_list_models)
        patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self):self.temp.cleanup()

    def call(self, platform='all', mode='inherit', dry=False, force=False):
        return install(self.dest,platform,mode,dry,force)

    def test_all_installs(self):
        self.call()
        self.assertTrue((self.dest/'.agents/skills/auto-orchestrator/SKILL.md').exists())
        self.assertTrue((self.dest/'.agents/skills/ao-grill-me/SKILL.md').exists())
        self.assertTrue((self.dest/'.opencode/agents/auto_tester.md').exists())
        self.assertTrue((self.dest/'.agents/agents/auto_tester.md').exists())
        self.assertTrue((self.dest/'.codex/agents/auto_tester.toml').exists())
        self.assertTrue((self.dest/'.codex/agents/auto_planner.toml').exists())
        self.assertTrue((self.dest/'.cursor/agents/auto_planner.md').exists())
        for role in ('planner', 'implementer', 'tester', 'reviewer'):
            self.assertTrue(
                (self.dest/f'.cursor/agents/auto_{role}.md').is_file(), role)
            self.assertTrue(
                (self.dest/f'.agents/agents/auto_{role}.md').is_file(), role)
        self.assertTrue((self.dest/'.agents/skills/teamwork/SKILL.md').exists())
        self.assertFalse((self.dest/'.codex/skills/teamwork/SKILL.md').exists())
        self.assertTrue((self.dest/'.opencode/skills/teamwork/SKILL.md').exists())
        self.assertTrue((self.dest/'tools/perf.py').exists())
        source = ROOT/'.agents/skills/web-research'
        installed = self.dest/'.agents/skills/web-research'
        expected = {p.relative_to(source).as_posix()
                    for p in source.rglob('*') if p.is_file() and not p.is_symlink()}
        actual = {p.relative_to(installed).as_posix()
                  for p in installed.rglob('*') if p.is_file()}
        self.assertEqual(expected, actual)
        for relative in expected:
            self.assertEqual((installed/relative).read_bytes(),
                             (source/relative).read_bytes(), relative)
            source_mode = (source/relative).stat().st_mode & 0o777
            if os.name != 'nt' and source_mode & 0o111:
                self.assertEqual((installed/relative).stat().st_mode & 0o777,
                                 source_mode, relative)

    def test_opencode_project_install_has_plugin_and_trusted_helpers(self):
        self.call('opencode')
        plugin = self.dest/'.opencode/plugins/auto_orchestrator.js'
        self.assertTrue(plugin.is_file())
        self.assertIn("resolveHelperScript", plugin.read_text(encoding='utf-8'))
        self.assertTrue((self.dest/'tools/supervisor.py').is_file())
        self.assertTrue((self.dest/'tools/router.py').is_file())
        self.assertFalse((self.dest/'.opencode/auto-orchestrator/tools').exists())

    def test_idempotent(self):
        self.call();snapshot=(self.dest/'AGENTS.md').read_text()
        self.call();self.assertEqual(snapshot,(self.dest/'AGENTS.md').read_text())
        self.assertEqual(snapshot.count(START),1)

    def test_preserves_user_guidance(self):
        p=self.dest/'AGENTS.md';p.write_text('# My project\nKeep security checks.\n')
        self.call('antigravity')
        self.assertIn('Keep security checks.',p.read_text())

    def test_preserves_user_gitignore(self):
        p=self.dest/'.gitignore';p.write_text('.env\n')
        self.call('opencode')
        self.assertIn('.env',p.read_text())
        text = p.read_text()
        self.assertIn('.auto-orchestrator/*', text)
        self.assertIn('!.auto-orchestrator/project.json', text)
        self.assertNotIn('\n.auto-orchestrator/\n', '\n' + text + '\n')

    def test_blocks_conflict_without_partial_install(self):
        # A wanted subagent entry that the user's config lacks is a refusal
        # that writes nothing (inherit would keep the file, so use registry).
        model_registry.write_scope(self.dest/'.auto-orchestrator'/'models.toml',
                                   {'codex': {'subagent': {'model': 'gpt-6-luna', 'effort': 'max'}}})
        p=self.dest/'.codex/config.toml';p.parent.mkdir();p.write_text('[myconfig]\nimportant=true\n')
        with self.assertRaises(Conflict):
            install(self.dest,'all','registry',False,False,home=Path(self.temp.name)/'no-home')
        self.assertEqual(p.read_text(),'[myconfig]\nimportant=true\n')
        self.assertFalse((self.dest/'AGENTS.md').exists())

    def test_dry_run_writes_nothing(self):
        self.call(dry=True)
        self.assertFalse((self.dest/'AGENTS.md').exists())

    def test_luna_max_config(self):
        self.call('codex','luna-max')
        txt=(self.dest/'.codex/config.toml').read_text()
        self.assertIn('default_subagent_model = "gpt-6-luna"',txt)
        self.assertIn('default_subagent_reasoning_effort = "max"',txt)
        self.assertNotIn('model = ',(self.dest/'.codex/agents/auto_tester.toml').read_text())

    def test_switch_codex_model_mode(self):
        self.call('codex','inherit')
        self.call('codex','luna-max')
        txt=(self.dest/'.codex/config.toml').read_text()
        self.assertIn('default_subagent_model = "gpt-6-luna"',txt)

    def test_platform_scoped(self):
        self.call('opencode')
        self.assertFalse((self.dest/'.codex').exists())
        self.assertFalse((self.dest/'.agents/agents').exists())
        self.assertTrue((self.dest/'.agents/skills/web-research/SKILL.md').is_file())

    def test_project_reinstall_prunes_obsolete_web_research_files(self):
        self.call('all')
        relative = '.agents/skills/web-research/scripts/obsolete.py'
        obsolete = self.dest/relative
        obsolete.write_text('obsolete managed file', encoding='utf-8')
        manifest_path = self.dest/MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files'][relative] = hashlib.sha256(obsolete.read_bytes()).hexdigest()
        manifest['created'].append(relative)
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        self.call('opencode')
        self.assertFalse(obsolete.exists())

    def test_project_reinstall_preserves_preexisting_obsolete_web_research_file(self):
        self.call('all')
        relative = '.agents/skills/web-research/scripts/preexisting-obsolete.py'
        preexisting = self.dest/relative
        preexisting.write_text('pre-existing file', encoding='utf-8')
        manifest_path = self.dest/MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files'][relative] = hashlib.sha256(preexisting.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        self.call('opencode')
        self.assertEqual(preexisting.read_text(encoding='utf-8'), 'pre-existing file')

    def test_scoped_reinstall_preserves_other_platform_integration(self):
        self.call('all')
        codex_agent = self.dest/'.codex/agents/auto_tester.toml'
        self.assertTrue(codex_agent.is_file())
        self.call('opencode')
        self.assertTrue(codex_agent.is_file())

    def test_conflicting_profile_fails(self):
        p=self.dest/'.opencode/agents/auto_tester.md';p.parent.mkdir(parents=True)
        p.write_text('important user file')
        with self.assertRaises(Conflict):self.call('opencode')
        self.assertEqual(p.read_text(),'important user file')

    def test_project_uninstall_preserves_user_files_and_modified_generated_files(self):
        guidance = self.dest/'AGENTS.md'
        guidance.write_text('# My project\nKeep security checks.\n')
        user_file = self.dest/'notes.txt'
        user_file.write_text('user notes')
        gitignore = self.dest/'.gitignore'
        gitignore.write_text('.env\n')
        self.call('opencode')
        generated = self.dest/'tools/dashboard.py'
        modified = self.dest/'tools/dashboard_assets/app.css'
        modified_skill = self.dest/'.agents/skills/web-research/scripts/web_research.py'
        modified.write_text('user customization', encoding='utf-8')
        modified_skill.write_text('user customization', encoding='utf-8')
        self.assertTrue(generated.is_file())
        dry = dict(uninstall(self.dest, dry_run=True))
        self.assertTrue(generated.is_file())
        self.assertTrue((self.dest/MANIFEST_RELATIVE).is_file())
        self.assertEqual(dry['tools/dashboard.py'], 'would-remove')
        result = dict(uninstall(self.dest))
        self.assertFalse(generated.exists())
        self.assertFalse((self.dest/'.agents/skills/web-research/SKILL.md').exists())
        self.assertEqual(modified.read_text(encoding='utf-8'),
                         'user customization')
        self.assertEqual(modified_skill.read_text(encoding='utf-8'),
                         'user customization')
        self.assertEqual(result['tools/dashboard_assets/app.css'], 'preserved')
        self.assertEqual(user_file.read_text(), 'user notes')
        self.assertIn('Keep security checks.', guidance.read_text())
        self.assertNotIn(START, guidance.read_text())
        self.assertIn('.env', gitignore.read_text())
        self.assertNotIn('.auto-orchestrator/*', gitignore.read_text())
        # A preserved user-modified generated file keeps the manifest so the
        # user can repair or explicitly remove it later.
        self.assertTrue((self.dest/MANIFEST_RELATIVE).exists())

    def test_project_uninstall_without_manifest_removes_nothing(self):
        user_file = self.dest/'notes.txt'
        user_file.write_text('user notes')
        self.assertEqual(uninstall(self.dest), [])
        self.assertEqual(user_file.read_text(), 'user notes')

    def test_v80_runtime_modules_are_shipped_and_importable(self):
        self.call('opencode')
        tools_dir = self.dest / 'tools'
        for name in V80_MODULES:
            self.assertTrue((tools_dir / name).is_file(), name)
        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        commands = [
            ['--help'],
            ['brief'],
            ['native-dispatch', 'status', '--run-id', 'run-clean'],
            ['native-verify', '--help'],
        ]
        for extra in commands:
            with self.subTest(command=extra):
                process = subprocess.run(
                    [sys.executable, str(tools_dir / 'universal_teamwork.py'),
                     '--root', str(self.dest), '--platform', 'opencode',
                     *extra], cwd=str(self.dest), env=env,
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(process.returncode, 0,
                                 process.stderr[-800:])
        dashboard = subprocess.run(
            [sys.executable, str(tools_dir / 'dashboard.py'), '--help'],
            cwd=str(self.dest), env=env, capture_output=True, text=True,
            timeout=60)
        self.assertEqual(dashboard.returncode, 0, dashboard.stderr[-500:])

    def test_v80_runtime_modules_survive_uninstall_reinstall(self):
        self.call('opencode')
        module = self.dest / 'tools' / 'native_dispatch.py'
        self.assertTrue(module.is_file())
        uninstall(self.dest)
        self.assertFalse(module.exists())
        self.call('opencode')
        self.assertTrue(module.is_file())
        self.assertEqual(module.read_bytes(),
                         (ROOT / 'tools' / 'native_dispatch.py').read_bytes())

    def test_v78_handoff_module_is_shipped_when_present(self):
        self.call('opencode')
        tools_dir = self.dest / 'tools'
        for name in V78_MODULES:
            source = ROOT / 'tools' / name
            if source.is_file():
                self.assertEqual((tools_dir / name).read_bytes(),
                                 source.read_bytes(), name)
            else:
                self.assertFalse((tools_dir / name).exists(), name)
        manifest = json.loads(
            (self.dest / MANIFEST_RELATIVE).read_text(encoding='utf-8'))
        for name in V78_MODULES:
            relative = f'tools/{name}'
            if (ROOT / 'tools' / name).is_file():
                self.assertIn(relative, manifest['files'])

    def test_v78_handoff_module_upgrades_with_manifest_ownership(self):
        source = ROOT / 'tools' / 'ide_handoff.py'
        self.call('opencode')
        module = self.dest / 'tools' / 'ide_handoff.py'
        if not source.is_file():
            self.assertFalse(module.exists())
            return
        module.write_text('old generated handoff module', encoding='utf-8')
        manifest_path = self.dest / MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files']['tools/ide_handoff.py'] = hashlib.sha256(
            module.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        results = dict(self.call('opencode'))
        self.assertEqual(results['tools/ide_handoff.py'], 'updated')
        self.assertEqual(module.read_bytes(), source.read_bytes())
        self.assertTrue(module.with_name('ide_handoff.py.bak').is_file())

    def test_reinstall_preserves_user_memory_hooks_and_untracked_tools(self):
        memory = self.dest / '.auto-orchestrator' / 'memory.sqlite3'
        memory.parent.mkdir(parents=True)
        memory.write_bytes(b'user memory placeholder')
        user_tool = self.dest / 'tools' / 'my_helper.py'
        user_tool.parent.mkdir(parents=True)
        user_tool.write_text('print("mine")\n', encoding='utf-8')
        cursor_hooks = self.dest / '.cursor' / 'hooks.json'
        cursor_hooks.parent.mkdir(parents=True)
        cursor_hooks.write_text('{"mine": true}\n', encoding='utf-8')
        with self.assertRaises(Conflict):
            self.call('cursor')
        self.assertEqual(cursor_hooks.read_text(encoding='utf-8'),
                         '{"mine": true}\n')
        self.assertEqual(memory.read_bytes(), b'user memory placeholder')
        self.assertEqual(user_tool.read_text(encoding='utf-8'),
                         'print("mine")\n')
        # A different platform can install without touching another
        # platform's user-owned hooks or the shared memory file.
        self.call('opencode')
        self.assertEqual(cursor_hooks.read_text(encoding='utf-8'),
                         '{"mine": true}\n')
        self.assertEqual(memory.read_bytes(), b'user memory placeholder')
        uninstall(self.dest)
        self.assertEqual(memory.read_bytes(), b'user memory placeholder')
        self.assertEqual(user_tool.read_text(encoding='utf-8'),
                         'print("mine")\n')
        self.assertEqual(cursor_hooks.read_text(encoding='utf-8'),
                         '{"mine": true}\n')

    def test_v78_obsolete_agent_file_is_pruned_only_when_managed(self):
        self.call('cursor')
        obsolete = self.dest / '.cursor' / 'agents' / 'old_v78_role.md'
        obsolete.write_text('old generated role\n', encoding='utf-8')
        manifest_path = self.dest / MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files']['.cursor/agents/old_v78_role.md'] = hashlib.sha256(
            obsolete.read_bytes()).hexdigest()
        manifest['created'].append('.cursor/agents/old_v78_role.md')
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        results = dict(self.call('cursor'))
        self.assertEqual(results['.cursor/agents/old_v78_role.md'],
                         'removed-obsolete')
        self.assertFalse(obsolete.exists())

    def test_manifest_upgrade_replaces_untouched_generated_module(self):
        self.call('opencode')
        module = self.dest/'tools/requirements_contract.py'
        module.write_text('old generated module', encoding='utf-8')
        manifest_path = self.dest/MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files']['tools/requirements_contract.py'] = hashlib.sha256(
            module.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        results = dict(self.call('opencode'))
        self.assertEqual(results['tools/requirements_contract.py'], 'updated')
        self.assertEqual(module.read_bytes(),
                         (ROOT/'tools/requirements_contract.py').read_bytes())

    def test_manifest_upgrade_refuses_user_modified_generated_module(self):
        self.call('opencode')
        module = self.dest/'tools/dashboard.py'
        module.write_text('my own dashboard', encoding='utf-8')
        with self.assertRaises(Conflict):
            self.call('opencode')
        self.assertEqual(module.read_text(), 'my own dashboard')

    def test_uninstall_removes_antigravity_cli_skill_it_created(self):
        self.call('antigravity')
        skill = (self.dest/'.gemini/antigravity-cli/skills/ao-grill-me/SKILL.md')
        self.assertTrue(skill.is_file())
        uninstall(self.dest)
        self.assertFalse(skill.exists())

    def test_antigravity_does_not_shadow_native_grill_me(self):
        self.call('antigravity')
        self.assertTrue(
            (self.dest/'.gemini/antigravity-cli/skills/ao-grill-me/SKILL.md').is_file())
        self.assertFalse(
            (self.dest/'.gemini/antigravity-cli/skills/grill-me').exists())
        self.assertFalse((self.dest/'.gemini/config/skills/grill-me').exists())

    def test_antigravity_upgrade_prunes_old_grill_me_generated_path(self):
        self.call('antigravity')
        old = self.dest/'.gemini/antigravity-cli/skills/grill-me/SKILL.md'
        old.parent.mkdir(parents=True)
        old.write_text('old generated grill-me\n', encoding='utf-8')
        manifest_path = self.dest/MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files']['.gemini/antigravity-cli/skills/grill-me/SKILL.md'] = \
            hashlib.sha256(old.read_bytes()).hexdigest()
        manifest['created'].append('.gemini/antigravity-cli/skills/grill-me/SKILL.md')
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        results = dict(self.call('antigravity'))
        self.assertEqual(
            results['.gemini/antigravity-cli/skills/grill-me/SKILL.md'],
            'removed-obsolete')
        self.assertFalse(old.exists())
        self.assertTrue(
            (self.dest/'.gemini/antigravity-cli/skills/ao-grill-me/SKILL.md').is_file())

    def test_managed_skill_upgrade_creates_backup_and_prunes_obsolete_paths(self):
        self.call('opencode')
        skill = self.dest/'.agents/skills/auto-orchestrator/SKILL.md'
        stale = skill.read_text(encoding='utf-8') + '\nstale generated line\n'
        skill.write_text(stale, encoding='utf-8')
        manifest_path = self.dest/MANIFEST_RELATIVE
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files']['.agents/skills/auto-orchestrator/SKILL.md'] = hashlib.sha256(
            skill.read_bytes()).hexdigest()
        obsolete = self.dest/'.opencode/commands/old-teamwork.md'
        obsolete.write_text('old generated command\n', encoding='utf-8')
        manifest['files']['.opencode/commands/old-teamwork.md'] = hashlib.sha256(
            obsolete.read_bytes()).hexdigest()
        manifest['created'].append('.opencode/commands/old-teamwork.md')
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        results = dict(self.call('opencode'))
        self.assertEqual(results['.agents/skills/auto-orchestrator/SKILL.md'],
                         'updated')
        self.assertTrue(skill.with_name('SKILL.md.bak').is_file())
        self.assertEqual(skill.with_name('SKILL.md.bak').read_text(encoding='utf-8'),
                         stale)
        self.assertEqual(results['.opencode/commands/old-teamwork.md'],
                         'removed-obsolete')
        self.assertFalse(obsolete.exists())
        upgraded = json.loads(manifest_path.read_text(encoding='utf-8'))
        self.assertNotIn('.opencode/commands/old-teamwork.md',
                         upgraded['files'])
        self.assertNotIn('.opencode/commands/old-teamwork.md',
                         upgraded['created'])

    def test_user_modified_skill_is_preserved_not_upgraded(self):
        self.call('opencode')
        skill = self.dest/'.agents/skills/auto-orchestrator/SKILL.md'
        skill.write_text('my own skill', encoding='utf-8')
        with self.assertRaises(Conflict):
            self.call('opencode')
        self.assertEqual(skill.read_text(encoding='utf-8'), 'my own skill')

    def test_uninstall_keeps_file_that_preexisted_identical(self):
        skill = self.dest/'.agents/skills/grill-me/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_bytes((ROOT/'.agents/skills/grill-me/SKILL.md').read_bytes())
        self.call('opencode')
        uninstall(self.dest)
        self.assertTrue(skill.is_file())
        self.assertEqual(skill.read_bytes(),
                         (ROOT/'.agents/skills/grill-me/SKILL.md').read_bytes())


class OpenCodeVersionTests(unittest.TestCase):
    def test_v2_default_and_v1_switch(self):
        with tempfile.TemporaryDirectory() as td:
            target=Path(td)
            install(target,'opencode','inherit',False,False)
            plugin=target/'.opencode/plugins/auto_orchestrator.js'
            self.assertIn("id: 'auto-orchestrator'",plugin.read_text())
            with self.assertRaises(Conflict):
                install(target,'opencode','inherit',False,False,'v1')
            install(target,'opencode','inherit',False,True,'v1')
            self.assertIn('AutoOrchestratorPlugin',plugin.read_text())
            self.assertTrue(plugin.with_name('auto_orchestrator.js.bak').exists())


REGISTRY_CODEX = ('[agents]\nenabled = true\n'
                  'max_concurrent_threads_per_session = 3\n'
                  'default_subagent_model = "gpt-6-luna"\n'
                  'default_subagent_reasoning_effort = "max"\n')
INHERIT_CODEX = '[agents]\nenabled = true\nmax_concurrent_threads_per_session = 3\n'


class ModelVaultInstallTests(unittest.TestCase):
    """Registry-rendered Codex models, gitignore upgrades and the vault flags.

    Every test uses temporary target and home directories so the real home
    (and its models.toml / vaults.json) is never read or written.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dest = Path(self.temp.name) / 'project'
        self.dest.mkdir()
        self.home_temp = tempfile.TemporaryDirectory()
        self.home = Path(self.home_temp.name)
        patcher = mock.patch.object(model_registry, 'list_models', _fake_list_models)
        patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()
        self.home_temp.cleanup()

    def write_project_models(self, data):
        model_registry.write_scope(
            self.dest / '.auto-orchestrator' / 'models.toml', data)

    def call(self, platform='codex', mode='inherit', dry=False, **kwargs):
        return install(self.dest, platform, mode, dry, False,
                       home=self.home, **kwargs)

    def test_registry_renders_codex_subagent_from_models_toml(self):
        self.write_project_models(
            {'codex': {'subagent': {'model': 'gpt-6-luna', 'effort': 'max'}}})
        self.call(mode='registry')
        self.assertEqual((self.dest / '.codex/config.toml').read_text(),
                         REGISTRY_CODEX)

    def test_registry_without_codex_subagent_behaves_like_inherit(self):
        self.call(mode='registry')
        self.assertEqual((self.dest / '.codex/config.toml').read_text(),
                         INHERIT_CODEX)

    def test_registry_reads_global_config_from_home(self):
        model_registry.write_scope(
            self.home / '.auto-orchestrator' / 'models.toml',
            {'codex': {'subagent': {'model': 'gpt-6-luna', 'effort': 'max'}}})
        self.call(mode='registry')
        self.assertEqual((self.dest / '.codex/config.toml').read_text(),
                         REGISTRY_CODEX)

    def test_registry_invalid_models_toml_is_refused_before_writes(self):
        path = self.dest / '.auto-orchestrator' / 'models.toml'
        path.parent.mkdir(parents=True)
        path.write_text('[codex\nsubagent = ', encoding='utf-8')
        with self.assertRaises(Conflict):
            self.call(mode='registry')
        self.assertFalse((self.dest / 'AGENTS.md').exists())

    def test_registry_reinstall_is_idempotent_and_not_a_conflict(self):
        self.write_project_models(
            {'codex': {'subagent': {'model': 'gpt-6-luna', 'effort': 'max'}}})
        self.call(mode='registry')
        results = dict(self.call(mode='registry'))
        self.assertEqual(results['.codex/config.toml'], 'unchanged')
        # A changed registry choice re-renders the managed file in place.
        self.write_project_models(
            {'codex': {'subagent': {'model': 'gpt-6-luna'}}})
        results = dict(self.call(mode='registry'))
        self.assertEqual(results['.codex/config.toml'], 'updated')
        self.assertIn('default_subagent_model = "gpt-6-luna"',
                      (self.dest / '.codex/config.toml').read_text())
        self.assertNotIn('reasoning_effort',
                         (self.dest / '.codex/config.toml').read_text())
        # Switching back to the fixed modes also stays managed.
        self.call(mode='inherit')
        self.assertEqual((self.dest / '.codex/config.toml').read_text(),
                         INHERIT_CODEX)
        self.call(mode='luna-max')
        self.call(mode='registry')

    def test_user_codex_config_without_subagent_settings_conflicts_with_registry(self):
        self.write_project_models(
            {'codex': {'subagent': {'model': 'gpt-6-luna', 'effort': 'max'}}})
        path = self.dest / '.codex/config.toml'
        path.parent.mkdir(parents=True)
        path.write_text('[myconfig]\nimportant=true\n', encoding='utf-8')
        with self.assertRaises(Conflict) as ctx:
            self.call(mode='registry')
        self.assertIn('default_subagent_model = "gpt-6-luna"', str(ctx.exception))
        self.assertIn('default_subagent_reasoning_effort = "max"', str(ctx.exception))
        self.assertEqual(path.read_text(), '[myconfig]\nimportant=true\n')
        self.assertFalse((self.dest / 'AGENTS.md').exists())

    def test_v82_runtime_modules_are_copied(self):
        self.call(platform='opencode')
        for name in V82_MODULES:
            source = ROOT / 'tools' / name
            copied = self.dest / 'tools' / name
            self.assertTrue(source.is_file(), name)
            self.assertEqual(copied.read_bytes(), source.read_bytes(), name)

    def test_gitignore_gets_models_toml_exception_and_uninstall_removes_it(self):
        self.call(platform='opencode')
        text = (self.dest / '.gitignore').read_text()
        self.assertIn('!.auto-orchestrator/models.toml', text.splitlines())
        self.assertIn('.auto-orchestrator/*', text.splitlines())
        uninstall(self.dest)
        self.assertFalse((self.dest / '.gitignore').exists())

    def test_gitignore_upgrade_from_old_two_lines_is_idempotent(self):
        gitignore = self.dest / '.gitignore'
        gitignore.write_text('.env\n.auto-orchestrator/\n'
                             '.auto-orchestrator/*\n'
                             '!.auto-orchestrator/project.json\n',
                             encoding='utf-8')
        self.call(platform='opencode')
        lines = gitignore.read_text().splitlines()
        self.assertEqual(lines.count('!.auto-orchestrator/models.toml'), 1)
        self.assertNotIn('.auto-orchestrator/', lines)
        self.assertIn('.env', lines)
        for line in IGNORE_LINES:
            self.assertEqual(lines.count(line), 1, line)
        self.assertEqual(lines.count('.claude/settings.local.json'), 1)
        results = dict(self.call(platform='opencode'))
        self.assertEqual(results['.gitignore'], 'unchanged')

    def test_gitignore_claude_settings_line_is_added_and_removed_keeping_user_lines(self):
        gitignore = self.dest / '.gitignore'
        gitignore.write_text('.env\n.auto-orchestrator/\n'
                             '.auto-orchestrator/*\n'
                             '!.auto-orchestrator/project.json\n'
                             '!.auto-orchestrator/models.toml\n'
                             'dist/\n', encoding='utf-8')
        self.call(platform='codex')
        lines = gitignore.read_text().splitlines()
        self.assertIn('.claude/settings.local.json', lines)
        self.assertIn('.env', lines)
        self.assertIn('dist/', lines)
        uninstall(self.dest)
        remaining = gitignore.read_text().splitlines()
        self.assertNotIn('.claude/settings.local.json', remaining)
        self.assertNotIn('.auto-orchestrator/*', remaining)
        self.assertIn('.env', remaining)
        self.assertIn('dist/', remaining)

    def test_gitignore_uninstall_keeps_user_lines_after_upgrade(self):
        gitignore = self.dest / '.gitignore'
        gitignore.write_text('.env\n', encoding='utf-8')
        self.call(platform='opencode')
        uninstall(self.dest)
        self.assertEqual(gitignore.read_text(), '.env\n')

    def test_vault_flag_creates_memory_index(self):
        results = dict(self.call(platform='opencode', vault=True))
        self.assertTrue((self.dest / '.vault/MEMORY.md').is_file())
        self.assertEqual(results['.vault/MEMORY.md'], 'written')
        ignore = (self.dest / '.gitignore').read_text()
        self.assertNotIn('.vault', ignore)

    def test_vault_central_creates_link_and_records_it_in_home(self):
        central = Path(self.temp.name) / 'central'
        try:
            results = dict(self.call(platform='opencode',
                                     vault_central=central))
        except OSError as exc:
            self.skipTest(f'symlink or junction not permitted: {exc}')
        link = central.resolve() / self.dest.name
        self.assertTrue(os.path.islink(link) or link.is_dir())
        self.assertTrue((link / 'MEMORY.md').is_file())
        self.assertIn(str(link), results)
        self.assertIn(results[str(link)], ('symlink', 'junction', 'existing'))
        recorded = json.loads((self.home / '.auto-orchestrator/vaults.json')
                              .read_text(encoding='utf-8'))
        self.assertEqual(recorded['vaults'][0]['link'], str(link))

    def test_dry_run_vault_and_central_write_nothing(self):
        central = Path(self.temp.name) / 'central'
        results = dict(self.call(platform='opencode', dry=True, vault=True,
                                 vault_central=central))
        self.assertEqual(results['.vault/'], 'would-initialize')
        self.assertEqual(results['.vault/MEMORY.md'], 'would-write')
        self.assertEqual(results[str(central / self.dest.name)], 'would-link')
        self.assertFalse((self.dest / '.vault').exists())
        self.assertFalse((self.dest / '.gitignore').exists())
        self.assertFalse(central.exists())
        self.assertFalse((self.home / '.auto-orchestrator').exists())

    def test_doctor_models_without_config_is_read_only_and_strict_fails(self):
        import contextlib
        import io
        base = [ '--home', str(self.home), '--root', str(self.dest),
                 '--platform', 'codex']
        with contextlib.redirect_stdout(io.StringIO()):
            without_models = doctor.main(base)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor.main(base + ['--models'])
        # Without --strict the exit code is the default readiness result.
        self.assertEqual(code, without_models)
        self.assertIn('no models configured', out.getvalue())
        self.assertFalse((self.home / '.auto-orchestrator').exists())
        self.assertFalse((self.dest / '.auto-orchestrator').exists())
        with contextlib.redirect_stdout(io.StringIO()):
            strict = doctor.main(['--home', str(self.home), '--root',
                                  str(self.dest), '--platform', 'codex',
                                  '--models', '--strict'])
        self.assertNotEqual(strict, 0)

if __name__=='__main__':unittest.main()


class ModelsInstallTests(unittest.TestCase):
    """--models-set, the deprecated luna alias, dry runs and the wizard gate.

    Home is a temp directory (HOME/USERPROFILE patched) and the CLI listing is faked.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.dest = self.base / 'project'
        self.dest.mkdir()
        self.home = self.base / 'home'
        self.home.mkdir()
        patchers = [
            mock.patch.object(model_registry, 'list_models', _fake_list_models),
            mock.patch.dict(os.environ, {'HOME': str(self.home), 'USERPROFILE': str(self.home)}),
        ]
        for patcher in patchers:
            patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def project_models(self):
        return self.dest / '.auto-orchestrator' / 'models.toml'

    def test_registry_is_the_default_codex_model(self):
        with mock.patch.object(install_module, 'install', return_value=[]) as fake:
            with redirect_stdout(StringIO()):
                install_module.main(['--target', str(self.dest), '--platform', 'codex', '--skip-models'])
        self.assertEqual(fake.call_args.args[2], 'registry')

    def test_models_set_writes_project_config_and_renders_it(self):
        install_module.install(self.dest, 'codex', 'registry', False, False, home=self.home,
                               models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertIn('codex', model_registry.read_scope(self.project_models()))
        text = (self.dest / '.codex/config.toml').read_text()
        self.assertIn('default_subagent_model = "gpt-6-luna"', text)
        self.assertIn('default_subagent_reasoning_effort = "max"', text)

    def test_invalid_models_set_refuses_before_any_write(self):
        with self.assertRaises(Conflict):
            install_module.install(self.dest, 'codex', 'registry', False, False, home=self.home,
                                   models_set=['codex.subagent=gpt-6-nope'])
        self.assertFalse(self.project_models().exists())
        self.assertFalse((self.dest / 'AGENTS.md').exists())

    def test_models_set_dry_run_writes_nothing_but_renders_the_choice(self):
        install_module.install(self.dest, 'codex', 'registry', True, False, home=self.home,
                               models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertFalse(self.project_models().exists())
        self.assertFalse((self.dest / '.codex/config.toml').exists())

    def test_luna_max_alias_writes_project_models_and_notes_deprecation(self):
        err = StringIO()
        with mock.patch.object(install_module, '_stdin_is_tty', return_value=False), \
                redirect_stderr(err), redirect_stdout(StringIO()):
            code = install_module.main(['--target', str(self.dest), '--platform', 'codex',
                                        '--codex-model', 'luna-max'])
        self.assertEqual(code, 0)
        config = model_registry.read_scope(self.project_models())
        self.assertEqual(config['codex']['subagent'], {'model': 'gpt-6-luna', 'effort': 'max'})
        self.assertIn('deprecated', err.getvalue())
        self.assertIn('default_subagent_model = "gpt-6-luna"',
                      (self.dest / '.codex/config.toml').read_text())

    def test_models_skill_is_installed(self):
        install_module.install(self.dest, 'codex', 'registry', False, False, home=self.home)
        self.assertTrue((self.dest / '.agents/skills/models/SKILL.md').is_file())
        self.assertTrue((self.dest / '.agents/skills/auto-orchestrator/SKILL.md').is_file())

    def test_wizard_runs_on_terminal_only_and_not_on_dry_run_or_skip(self):
        def run(argv, tty):
            with mock.patch.object(install_module, '_stdin_is_tty', return_value=tty), \
                    mock.patch('tools.model_setup.interactive_setup', return_value=False) as wizard, \
                    redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                install_module.main(argv)
            return wizard

        base = ['--target', str(self.dest), '--platform', 'codex']
        self.assertTrue(run(base, tty=True).called)
        self.assertFalse(run(base, tty=False).called)
        self.assertFalse(run(base + ['--dry-run'], tty=True).called)
        self.assertFalse(run(base + ['--skip-models'], tty=True).called)

    def test_wizard_change_rerenders_codex_config(self):
        def wizard_sets_luna(**kwargs):
            model_registry.write_scope(model_registry.project_config_path(self.dest),
                                       {'codex': {'subagent': {'model': 'gpt-6-luna', 'effort': 'max'}}})
            return True

        with mock.patch.object(install_module, '_stdin_is_tty', return_value=True), \
                mock.patch('tools.model_setup.interactive_setup', side_effect=wizard_sets_luna), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            code = install_module.main(['--target', str(self.dest), '--platform', 'codex'])
        self.assertEqual(code, 0)
        self.assertIn('default_subagent_model = "gpt-6-luna"',
                      (self.dest / '.codex/config.toml').read_text())


class UserCodexConfigTests(unittest.TestCase):
    """A user-owned .codex/config.toml is never written by the installer.

    It is kept when it already has the subagent settings from models.toml (or
    none are wanted). Otherwise the install stops before any write.
    """

    LUNA_MAX = {'codex': {'subagent': {'model': 'gpt-6-luna', 'effort': 'max'}}}
    OWN = ('model = "gpt-6-sol"\n\n'
           '[agents]\nenabled = true\n'
           'default_subagent_model = "gpt-6-luna"\n'
           'default_subagent_reasoning_effort = "max"\n\n'
           '[mcp_servers.x]\ncommand = "true"\n')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dest = Path(self.temp.name) / 'my project'
        self.dest.mkdir()
        self.home = Path(self.temp.name) / 'home'
        self.home.mkdir()
        patcher = mock.patch.object(model_registry, 'list_models', _fake_list_models)
        patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    @property
    def conf(self):
        return self.dest / '.codex' / 'config.toml'

    def write_conf(self, text):
        self.conf.parent.mkdir(parents=True, exist_ok=True)
        self.conf.write_text(text, encoding='utf-8')

    def write_models(self, data):
        model_registry.write_scope(self.dest / '.auto-orchestrator' / 'models.toml', data)

    def call(self, mode='registry', dry=False, force=False):
        return install(self.dest, 'codex', mode, dry, force, home=self.home)

    def manifest_files(self):
        return json.loads((self.dest / MANIFEST_RELATIVE).read_text(encoding='utf-8'))['files']

    def test_lines_present_keeps_file_and_uninstall_leaves_it(self):
        self.write_models(self.LUNA_MAX)
        self.write_conf(self.OWN)
        results = dict(self.call())
        self.assertEqual(results['.codex/config.toml'], 'kept (your own file)')
        self.assertEqual(self.conf.read_text(encoding='utf-8'), self.OWN)
        self.assertNotIn('.codex/config.toml', self.manifest_files())
        uninstall(self.dest)
        self.assertEqual(self.conf.read_text(encoding='utf-8'), self.OWN)

    def test_inherit_keeps_user_file_unchanged(self):
        self.write_models(self.LUNA_MAX)
        self.write_conf('model = "gpt-6-sol"\n')
        results = dict(self.call(mode='inherit'))
        self.assertEqual(results['.codex/config.toml'], 'kept (your own file)')
        self.assertEqual(self.conf.read_text(encoding='utf-8'), 'model = "gpt-6-sol"\n')
        self.assertNotIn('.codex/config.toml', self.manifest_files())

    def test_model_right_effort_wrong_conflicts_and_writes_nothing(self):
        self.write_models(self.LUNA_MAX)
        text = self.OWN.replace('"max"', '"low"')
        self.write_conf(text)
        with self.assertRaises(Conflict) as ctx:
            self.call()
        message = str(ctx.exception)
        self.assertIn('default_subagent_model = "gpt-6-luna"', message)
        self.assertIn('default_subagent_reasoning_effort = "max"', message)
        self.assertEqual(self.conf.read_text(encoding='utf-8'), text)
        self.assertFalse((self.dest / 'AGENTS.md').exists())
        self.assertFalse((self.dest / MANIFEST_RELATIVE).exists())

    def test_no_subagent_entry_in_models_toml_keeps_file(self):
        self.write_conf('[mcp_servers.x]\ncommand = "true"\n')
        results = dict(self.call())
        self.assertEqual(results['.codex/config.toml'], 'kept (your own file)')
        self.assertEqual(self.conf.read_text(encoding='utf-8'), '[mcp_servers.x]\ncommand = "true"\n')

    def test_invalid_toml_conflicts_and_writes_nothing(self):
        text = '[agents\nenabled = \n'
        self.write_models(self.LUNA_MAX)
        self.write_conf(text)
        with self.assertRaises(Conflict) as ctx:
            self.call()
        self.assertIn('not valid TOML', str(ctx.exception))
        self.assertEqual(self.conf.read_text(encoding='utf-8'), text)
        self.assertFalse((self.dest / 'AGENTS.md').exists())

    def test_agents_not_a_table_conflicts(self):
        self.write_models(self.LUNA_MAX)
        self.write_conf('agents = "fast"\n')
        with self.assertRaises(Conflict):
            self.call()
        self.assertEqual(self.conf.read_text(encoding='utf-8'), 'agents = "fast"\n')

    def test_settings_only_in_comment_conflict(self):
        text = ('# default_subagent_model = "gpt-6-luna"\n'
                '# default_subagent_reasoning_effort = "max"\n'
                '[agents]\nenabled = true\n')
        self.write_models(self.LUNA_MAX)
        self.write_conf(text)
        with self.assertRaises(Conflict):
            self.call()
        self.assertEqual(self.conf.read_text(encoding='utf-8'), text)

    def test_force_generated_never_overwrites_user_config(self):
        self.write_models(self.LUNA_MAX)
        text = 'model = "gpt-6-sol"\n'
        self.write_conf(text)
        with self.assertRaises(Conflict):
            self.call(force=True)
        self.assertEqual(self.conf.read_text(encoding='utf-8'), text)
        self.assertFalse(self.conf.with_name('config.toml.bak').exists())

    def test_second_install_stays_the_same(self):
        self.write_models(self.LUNA_MAX)
        self.write_conf(self.OWN)
        self.call()
        results = dict(self.call())
        self.assertEqual(results['.codex/config.toml'], 'kept (your own file)')
        self.assertEqual(self.conf.read_text(encoding='utf-8'), self.OWN)
        self.assertNotIn('.codex/config.toml', self.manifest_files())
