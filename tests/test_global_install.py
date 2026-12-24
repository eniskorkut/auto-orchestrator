import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from tools import model_registry
from tools.install_global import execute, InstallError, BEGIN, END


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


class GlobalInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.home=Path(self.tmp.name)
        patcher=mock.patch.object(model_registry,'list_models',_fake_list_models)
        patcher.start(); self.addCleanup(patcher.stop)
    def tearDown(self): self.tmp.cleanup()
    def run_install(self, **kwargs):
        return execute(self.home, {'codex','opencode','antigravity'}, **kwargs)
    def test_cursor_global_install_ships_shared_teamwork(self):
        source = Path(__file__).resolve().parents[1]
        execute(self.home, {'cursor'})
        self.assertEqual((self.home/'.cursor/skills/teamwork/SKILL.md').read_bytes(),
                         (source/'.agents/skills/teamwork/SKILL.md').read_bytes())
        self.assertFalse((self.home/'.claude').exists())

    def test_all(self):
        self.run_install()
        self.assertTrue((self.home/'.codex/skills/auto-orchestrator/SKILL.md').exists())
        self.assertTrue((self.home/'.config/opencode/plugins/auto_orchestrator.js').exists())
        self.assertIn("id: 'auto-orchestrator'",(self.home/'.config/opencode/plugins/auto_orchestrator.js').read_text())
        self.assertTrue((self.home/'.gemini/config/skills/auto-orchestrator/SKILL.md').exists())
        self.assertTrue((self.home/'.gemini/config/agents/auto_explorer/agent.md').exists())

    def test_web_research_skill_bundle_installs_for_each_global_platform(self):
        self.run_install()
        execute(self.home, {'cursor'})
        source = Path(__file__).resolve().parents[1] / '.agents/skills/web-research'
        expected = {p.relative_to(source).as_posix()
                    for p in source.rglob('*') if p.is_file() and not p.is_symlink()}
        roots = (
            self.home/'.codex/skills/web-research',
            self.home/'.config/opencode/skills/web-research',
            self.home/'.gemini/config/skills/web-research',
            self.home/'.gemini/antigravity-cli/skills/web-research',
            self.home/'.cursor/skills/web-research',
        )
        for root in roots:
            actual = {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}
            self.assertEqual(expected, actual, str(root))
            for relative in ('SKILL.md', 'scripts/web_research.py',
                             'scripts/lib/pipeline.py', 'references/research-runbook.md',
                             'THIRD_PARTY_NOTICES.md'):
                self.assertEqual((root/relative).read_bytes(),
                                 (source/relative).read_bytes(),
                                 f'{root}: {relative}')
            for relative in expected:
                self.assertEqual((root/relative).read_bytes(),
                                 (source/relative).read_bytes(),
                                 f'{root}: {relative}')
                source_mode = (source/relative).stat().st_mode & 0o777
                if os.name != 'nt' and source_mode & 0o111:
                    self.assertEqual((root/relative).stat().st_mode & 0o777,
                                     source_mode, f'{root}: {relative}')

    def test_global_uninstall_preserves_preexisting_identical_skill_file(self):
        source = Path(__file__).resolve().parents[1] / '.agents/skills/web-research'
        relative = 'scripts/web_research.py'
        existing = self.home/'.codex/skills/web-research'/relative
        existing.parent.mkdir(parents=True)
        existing.write_bytes((source/relative).read_bytes())
        self.run_install()
        self.run_install(uninstall=True)
        self.assertTrue(existing.is_file())
        self.assertEqual(existing.read_bytes(), (source/relative).read_bytes())
        self.assertFalse((self.home/'.codex/skills/web-research/SKILL.md').exists())

    def test_global_reinstall_preserves_preexisting_obsolete_skill_file(self):
        self.run_install()
        obsolete = self.home/'.codex/skills/web-research/scripts/preexisting-obsolete.py'
        obsolete.write_text('pre-existing file', encoding='utf-8')
        manifest_path = self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files'][str(obsolete)] = hashlib.sha256(obsolete.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        self.run_install()
        self.assertEqual(obsolete.read_text(encoding='utf-8'), 'pre-existing file')

    def test_global_legacy_manifest_uninstall_removes_generated_skill(self):
        self.run_install()
        manifest_path = self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest.pop('created')
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        self.run_install(uninstall=True)
        self.assertFalse((self.home/'.codex/skills/web-research/SKILL.md').exists())
    def test_idempotent(self):
        self.run_install()
        self.run_install()
        txt=(self.home/'.codex/AGENTS.md').read_text()
        self.assertEqual(txt.count(BEGIN),1)
        self.assertEqual(txt.count(END),1)
    def test_dry_run(self):
        self.run_install(dry_run=True)
        self.assertFalse((self.home/'.auto-orchestrator').exists())
    def test_preserves_rules(self):
        path=self.home/'.codex/AGENTS.md'
        path.parent.mkdir()
        path.write_text('Keep security checks.\n')
        self.run_install()
        self.assertIn('Keep security checks.',path.read_text())
        self.run_install(uninstall=True)
        self.assertIn('Keep security checks.',path.read_text())
        self.assertNotIn(BEGIN,path.read_text())
        self.assertFalse((self.home/'.codex/skills/web-research/SKILL.md').exists())
    def test_preserves_modified_files_on_uninstall(self):
        self.run_install()
        path=self.home/'.config/opencode/agents/auto_tester.md'
        path.write_text('my customization')
        web_skill = self.home/'.config/opencode/skills/web-research/scripts/web_research.py'
        web_skill.write_text('my web research customization', encoding='utf-8')
        notes=self.run_install(uninstall=True)
        self.assertTrue(path.exists())
        self.assertEqual(web_skill.read_text(encoding='utf-8'),
                         'my web research customization')
        self.assertIn('preserved modified file','\n'.join(notes))
        self.assertFalse((self.home/'.gemini/config/skills/auto-orchestrator/SKILL.md').exists())
    def test_collision_is_preflighted(self):
        path=self.home/'.config/opencode/plugins/auto_orchestrator.js'
        path.parent.mkdir(parents=True)
        path.write_text('user code')
        with self.assertRaises(InstallError):self.run_install()
        self.assertFalse((self.home/'.codex/skills/auto-orchestrator/SKILL.md').exists())
    def test_existing_codex_configuration(self):
        path=self.home/'.codex/config.toml'
        path.parent.mkdir()
        path.write_text('[other]\nsecret = "unchanged"\n')
        self.run_install()
        self.assertEqual(path.read_text(),'[other]\nsecret = "unchanged"\n')
        with self.assertRaises(InstallError):self.run_install(codex_model='luna-max')
    def test_codex_luna_max(self):
        self.run_install(codex_model='luna-max')
        self.assertIn('gpt-6-luna',(self.home/'.codex/config.toml').read_text())
        config=model_registry.read_scope(model_registry.global_config_path(self.home))
        self.assertEqual(config['codex']['subagent'],{'model':'gpt-6-luna','effort':'max'})

    def test_registry_without_subagent_writes_no_default_lines(self):
        self.run_install()
        text=(self.home/'.codex/config.toml').read_text()
        self.assertEqual(text,'[agents]\nenabled = true\nmax_concurrent_threads_per_session = 3\n')
        self.assertNotIn('default_subagent',text)

    def test_registry_renders_global_models_and_follows_later_changes(self):
        self.run_install(models_set=['codex.subagent=gpt-6-luna:max'])
        text=(self.home/'.codex/config.toml').read_text()
        self.assertIn('default_subagent_model = "gpt-6-luna"',text)
        self.assertIn('default_subagent_reasoning_effort = "max"',text)
        # A later change re-renders our own managed block in place.
        self.run_install(models_set=['codex.subagent=gpt-6-sol'])
        text=(self.home/'.codex/config.toml').read_text()
        self.assertIn('default_subagent_model = "gpt-6-sol"',text)
        self.assertNotIn('reasoning_effort',text)
        # Removing the choice returns to the plain inherit block.
        model_registry.write_scope(model_registry.global_config_path(self.home),{})
        self.run_install()
        self.assertNotIn('default_subagent',(self.home/'.codex/config.toml').read_text())

    def test_invalid_models_set_refuses_before_writes(self):
        with self.assertRaises(InstallError):self.run_install(models_set=['codex.subagent=gpt-6-nope'])
        self.assertFalse((self.home/'.auto-orchestrator/models.toml').exists())
        self.assertFalse((self.home/'.codex/config.toml').exists())

    def test_models_set_dry_run_writes_nothing(self):
        self.run_install(dry_run=True,models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertFalse((self.home/'.auto-orchestrator').exists())

    def test_models_skill_is_installed_for_codex_and_opencode(self):
        self.run_install()
        self.assertTrue((self.home/'.codex/skills/models/SKILL.md').is_file())
        self.assertTrue((self.home/'.config/opencode/skills/models/SKILL.md').is_file())
        self.assertTrue((self.home/'.config/opencode/commands/models.md').is_file())
    def test_classic_plugin_option(self):
        self.run_install(opencode_version='v1')
        txt=(self.home/'.config/opencode/plugins/auto_orchestrator.js').read_text()
        self.assertIn('AutoOrchestratorPlugin',txt)

    def test_antigravity_cli_ao_grill_skill_and_v761_modules(self):
        source = Path(__file__).resolve().parents[1]
        self.run_install()
        cli_skill = (self.home/'.gemini/antigravity-cli/skills/ao-grill-me/SKILL.md')
        self.assertTrue(cli_skill.is_file(), str(cli_skill))
        self.assertEqual(cli_skill.read_bytes(),
                         (source/'.agents/skills/ao-grill-me/SKILL.md').read_bytes())
        self.assertFalse((self.home/'.gemini/antigravity-cli/skills/grill-me').exists())
        self.assertFalse((self.home/'.gemini/config/skills/grill-me').exists())
        shared = (source/'.agents/skills/teamwork/SKILL.md').read_bytes()
        self.assertEqual((self.home/'.codex/skills/teamwork/SKILL.md').read_bytes(), shared)
        self.assertEqual((self.home/'.config/opencode/skills/teamwork/SKILL.md').read_bytes(), shared)
        self.assertFalse((self.home/'.gemini/config/skills/teamwork').exists())
        self.assertFalse((self.home/'.gemini/antigravity-cli/skills/teamwork').exists())
        self.assertFalse((self.home/'.claude').exists())
        tools = {
            'codex': self.home/'.codex/auto-orchestrator/tools',
            'opencode': self.home/'.config/opencode/auto-orchestrator/tools',
            'antigravity': self.home/'.gemini/config/auto-orchestrator/tools',
        }
        for base in tools.values():
            self.assertEqual((base/'requirements_contract.py').read_bytes(),
                             (source/'tools/requirements_contract.py').read_bytes())
            if (source/'tools/assumption_guard.py').is_file():
                self.assertTrue((base/'assumption_guard.py').is_file())


    def test_v80_runtime_modules_and_cli_smoke(self):
        self.run_install()
        base = self.home/'.config/opencode/auto-orchestrator/tools'
        for name in ('native_dispatch.py', 'verification_receipt.py',
                     'test_evidence.py', 'question_quality.py'):
            self.assertTrue((base/name).is_file(), name)
        root = Path(self.tmp.name)/'smoke-project'
        root.mkdir()
        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        for extra in (['--help'], ['brief'],
                      ['native-dispatch', 'status', '--run-id', 'run-global'],
                      ['native-verify', '--help']):
            with self.subTest(command=extra):
                process = subprocess.run(
                    [sys.executable, str(base/'universal_teamwork.py'),
                     '--root', str(root), '--platform', 'opencode', *extra],
                    cwd=str(root), env=env, capture_output=True, text=True,
                    timeout=60)
                self.assertEqual(process.returncode, 0,
                                 process.stderr[-800:])

    def test_v78_handoff_module_is_installed_for_every_platform(self):
        source = Path(__file__).resolve().parents[1] / 'tools' / 'ide_handoff.py'
        self.run_install()
        for base in (
            self.home/'.codex/auto-orchestrator/tools',
            self.home/'.config/opencode/auto-orchestrator/tools',
            self.home/'.gemini/config/auto-orchestrator/tools',
        ):
            if source.is_file():
                self.assertEqual((base/'ide_handoff.py').read_bytes(),
                                 source.read_bytes())
            else:
                self.assertFalse((base/'ide_handoff.py').exists())
        # Cursor is not part of this helper's platforms; install it separately.
        execute(self.home, {'cursor'})
        cursor_tools = self.home/'.cursor/auto-orchestrator/tools'
        if source.is_file():
            self.assertEqual((cursor_tools/'ide_handoff.py').read_bytes(),
                             source.read_bytes())

    def test_reinstall_preserves_user_files_outside_managed_integration(self):
        self.run_install()
        memory = self.home/'.auto-orchestrator/memory.sqlite3'
        memory.parent.mkdir(parents=True, exist_ok=True)
        memory.write_bytes(b'user memory')
        hook_note = self.home/'.config/opencode/AGENTS.md'
        before = hook_note.read_text(encoding='utf-8')
        notes = self.run_install()
        self.assertTrue(any('installed' in note for note in notes))
        self.assertEqual(memory.read_bytes(), b'user memory')
        self.assertIn('auto-orchestrator', hook_note.read_text(encoding='utf-8'))
        self.assertNotEqual(before, '', 'the installer writes one managed block')
        self.run_install(uninstall=True)
        self.assertEqual(memory.read_bytes(), b'user memory')

    def test_global_antigravity_upgrade_prunes_old_grill_me_managed_copy(self):
        self.run_install()
        old = self.home/'.gemini/antigravity-cli/skills/grill-me/SKILL.md'
        old.parent.mkdir(parents=True)
        old.write_text('old generated grill-me\n', encoding='utf-8')
        manifest_path = self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['files'][str(old.resolve())] = hashlib.sha256(
            old.read_bytes()).hexdigest()
        manifest.setdefault('created', []).append(str(old.resolve()))
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        notes = self.run_install()
        self.assertFalse(old.exists())
        self.assertIn('pruned obsolete managed integration', '\n'.join(notes))
        self.assertTrue((self.home/'.gemini/antigravity-cli/skills/ao-grill-me/SKILL.md').is_file())

    def test_managed_skill_upgrade_backs_up_and_prunes_obsolete_integration(self):
        self.run_install()
        manifest_path = self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json'
        manifest = json.loads(manifest_path.read_text())
        skill = self.home/'.codex/skills/auto-orchestrator/SKILL.md'
        old = skill.read_text(encoding='utf-8') + '\nold generated revision\n'
        skill.write_text(old, encoding='utf-8')
        manifest['files'][str(skill.resolve())] = hashlib.sha256(
            skill.read_bytes()).hexdigest()
        obsolete = self.home/'.codex/skills/old-generated/SKILL.md'
        obsolete.parent.mkdir(parents=True)
        obsolete.write_text('obsolete integration\n', encoding='utf-8')
        manifest['files'][str(obsolete.resolve())] = hashlib.sha256(
            obsolete.read_bytes()).hexdigest()
        manifest.setdefault('created', []).append(str(obsolete.resolve()))
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        notes = self.run_install()
        self.assertEqual(skill.read_text(encoding='utf-8'),
                         (Path(__file__).resolve().parents[1] /
                          '.agents/skills/auto-orchestrator/SKILL.md').read_text(encoding='utf-8'))
        backup = skill.with_name(skill.name + '.bak')
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding='utf-8'), old)
        self.assertFalse(obsolete.exists())
        self.assertIn('pruned obsolete managed integration', '\n'.join(notes))
        updated = json.loads(manifest_path.read_text())
        self.assertNotIn(str(obsolete.resolve()), updated['files'])

    def test_global_codex_antigravity_hooks_point_at_installed_bridge(self):
        import json
        self.run_install()
        codex=json.loads((self.home/'.codex/hooks.json').read_text())
        cmd=codex['hooks']['SubagentStart'][0]['hooks'][0]['command']
        self.assertIn(str((self.home/'.codex/auto-orchestrator/tools/hook_bridge.py').resolve()),cmd)
        self.assertTrue((self.home/'.codex/auto-orchestrator/tools/perf.py').is_file())
        antigravity=json.loads((self.home/'.gemini/config/hooks.json').read_text())
        self.assertIn(str((self.home/'.gemini/config/auto-orchestrator/tools/hook_bridge.py').resolve()),
                      antigravity['auto-orchestrator']['SessionStart'][0]['command'])
    def test_existing_global_hooks_are_preserved(self):
        import json
        for rel in ['.codex/hooks.json','.gemini/config/hooks.json']:
            path=self.home/rel
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text('{"owned-by-user":{}}')
        notes=self.run_install()
        self.assertIn('integrated native hooks',' '.join(notes))
        import json
        codex=json.loads((self.home/'.codex/hooks.json').read_text())
        self.assertEqual(codex['owned-by-user'],{})
        self.assertEqual(len(codex['hooks']['SubagentStart']),1)
        antigravity=json.loads((self.home/'.gemini/config/hooks.json').read_text())
        self.assertEqual(antigravity['owned-by-user'],{})
        self.assertIn('auto-orchestrator',antigravity)
        self.run_install()
        codex2=json.loads((self.home/'.codex/hooks.json').read_text())
        self.assertEqual(len(codex2['hooks']['SubagentStart']),1)
        self.run_install(uninstall=True)
        self.assertEqual(json.loads((self.home/'.codex/hooks.json').read_text()),{'owned-by-user':{}})
        self.assertEqual(json.loads((self.home/'.gemini/config/hooks.json').read_text()),{'owned-by-user':{}})

def _snapshot(root:Path)->dict:
    """Relative path -> bytes for every file below root (follows a linked root)."""
    root=root.resolve()
    return {p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file()}


class WebResearchOwnCopyTests(unittest.TestCase):
    """The installer keeps a user's own web-research skill (linked or shared in ~/.agents)."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        # The installer resolves home, so the tests must use the resolved path too.
        self.home=(Path(self.tmp.name)/'home').resolve()
        self.home.mkdir()
        self.source=Path(__file__).resolve().parents[1]/'.agents/skills/web-research'
        patcher=mock.patch.object(model_registry,'list_models',_fake_list_models)
        patcher.start(); self.addCleanup(patcher.stop)
    def tearDown(self): self.tmp.cleanup()
    def symlink(self,target,link):
        link.parent.mkdir(parents=True,exist_ok=True)
        try:
            os.symlink(target,link,target_is_directory=True)
        except (OSError,NotImplementedError) as exc:
            self.skipTest('symlinks are not permitted here: '+str(exc))
    def bundled_files(self):
        return {p.relative_to(self.source).as_posix():p.read_bytes()
                for p in self.source.rglob('*') if p.is_file()}
    def write_user_skill(self,folder,text='mine'):
        folder.mkdir(parents=True,exist_ok=True)
        (folder/'SKILL.md').write_text(text,encoding='utf-8')
        (folder/'extra.txt').write_text('user notes '+text,encoding='utf-8')
    def link_user_folder(self):
        """Gemini IDE root -> a user folder outside the managed roots, with other contents."""
        target=self.home/'my-skills/web-research'
        self.write_user_skill(target)
        link=self.home/'.gemini/config/skills/web-research'
        self.symlink(target,link)
        return link,target

    def test_linked_user_skill_is_kept_and_rest_installs(self):
        link,target=self.link_user_folder()
        before=_snapshot(target)
        notes=execute(self.home,{'antigravity'})
        self.assertIn('skipped web-research, using your own copy: '+str(link),notes)
        self.assertTrue((self.home/'.gemini/config/skills/auto-orchestrator/SKILL.md').is_file())
        self.assertTrue((self.home/'.gemini/antigravity-cli/skills/web-research/SKILL.md').is_file())
        self.assertTrue(link.is_symlink())
        self.assertEqual(_snapshot(target),before)
        manifest=json.loads((self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json').read_text())
        self.assertFalse([n for n in list(manifest['files'])+manifest['created'] if n.startswith(str(link))])
        execute(self.home,{'antigravity'})
        self.assertEqual(_snapshot(target),before)
        execute(self.home,{'antigravity'},uninstall=True)
        self.assertTrue(link.is_symlink())
        self.assertEqual(_snapshot(target),before)

    def test_linked_user_skill_after_managed_install_is_never_pruned_through_link(self):
        execute(self.home,{'codex','antigravity'})
        gemini_root=self.home/'.gemini/config/skills/web-research'
        shutil.rmtree(gemini_root)
        # Identical bundled content inside another managed root, so pruning would succeed.
        self.symlink(self.home/'.codex/skills/web-research',gemini_root)
        codex_before=_snapshot(self.home/'.codex/skills/web-research')
        self.assertEqual(codex_before,self.bundled_files())
        execute(self.home,{'codex','antigravity'})
        self.assertEqual(_snapshot(self.home/'.codex/skills/web-research'),codex_before)
        manifest=json.loads((self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json').read_text())
        self.assertFalse([n for n in manifest['files'] if n.startswith(str(gemini_root))])
        execute(self.home,{'codex','antigravity'},uninstall=True)
        self.assertTrue(gemini_root.is_symlink())

    def test_shared_agents_copy_is_used_by_tools_that_read_it(self):
        shared=self.home/'.agents/skills/web-research'
        self.write_user_skill(shared)
        before=_snapshot(self.home/'.agents')
        notes=execute(self.home,{'codex','opencode','cursor','antigravity'})
        text='\n'.join(notes)
        for root in ('.codex','.config/opencode','.cursor','.gemini/antigravity-cli'):
            root_path=self.home/root/'skills/web-research'
            self.assertIn('skipped web-research, using your own copy: '+str(shared)+' (for '+str(root_path)+')',text)
            self.assertFalse(root_path.exists(), str(root_path))
        self.assertEqual(len([n for n in notes if n.startswith('skipped web-research')]),4)
        ide=self.home/'.gemini/config/skills/web-research'
        self.assertEqual(_snapshot(ide),self.bundled_files())
        self.assertEqual(_snapshot(self.home/'.agents'),before)

    def test_shared_agents_copy_added_after_managed_install_is_updated_not_skipped(self):
        execute(self.home,{'codex','opencode','antigravity'})
        codex_skill=self.home/'.codex/skills/web-research/SKILL.md'
        old='old generated revision\n'
        codex_skill.write_text(old,encoding='utf-8')
        manifest_path=self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json'
        manifest=json.loads(manifest_path.read_text())
        manifest['files'][str(codex_skill)]=hashlib.sha256(codex_skill.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest),encoding='utf-8')
        self.write_user_skill(self.home/'.agents/skills/web-research')
        notes=execute(self.home,{'codex','opencode','antigravity'})
        self.assertFalse([n for n in notes if n.startswith('skipped web-research')])
        self.assertEqual(codex_skill.read_bytes(),(self.source/'SKILL.md').read_bytes())
        self.assertTrue(codex_skill.with_name('SKILL.md.bak').is_file())

    def test_broken_symlink_still_fails_before_any_write(self):
        root=self.home/'.codex/skills/web-research'
        self.symlink(self.home/'missing-target',root)
        with self.assertRaises(InstallError):execute(self.home,{'codex'})
        self.assertFalse((self.home/'.auto-orchestrator').exists())
        self.assertFalse((self.home/'.codex/skills/auto-orchestrator').exists())
        self.assertTrue(root.is_symlink())

    def test_dry_run_with_linked_user_skill_writes_nothing(self):
        link,target=self.link_user_folder()
        before=_snapshot(target)
        notes=execute(self.home,{'antigravity'},dry_run=True)
        self.assertIn('skipped web-research, using your own copy: '+str(link),notes)
        self.assertFalse((self.home/'.auto-orchestrator').exists())
        self.assertFalse((self.home/'.gemini/config/skills/auto-orchestrator').exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(_snapshot(target),before)


class CodexUserConfigSubagentTests(unittest.TestCase):
    """A user-owned ~/.codex/config.toml must already hold the wanted subagent settings."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.home=(Path(self.tmp.name)/'home').resolve()
        self.home.mkdir()
        self.config=self.home/'.codex/config.toml'
        self.config.parent.mkdir()
        patcher=mock.patch.object(model_registry,'list_models',_fake_list_models)
        patcher.start(); self.addCleanup(patcher.stop)
    def tearDown(self): self.tmp.cleanup()
    def write_config(self,text):
        # Exact bytes: write_text would add CRLF on Windows and break the returned bytes.
        data=text.encode('utf-8')
        self.config.write_bytes(data)
        return data
    def our_block(self,model='gpt-6-luna',effort='max',newline='\r\n'):
        lines=['[agents]','enabled = true','max_concurrent_threads_per_session = 3',
               'default_subagent_model = "'+model+'"']
        if effort: lines.append('default_subagent_reasoning_effort = "'+effort+'"')
        return newline.join(lines)+newline
    def assert_nothing_written(self):
        self.assertFalse((self.home/'.auto-orchestrator').exists())
        self.assertFalse((self.home/'.codex/skills').exists())

    def test_error_names_path_model_and_effort(self):
        self.write_config('model = "gpt-6-sol"\n')
        with self.assertRaises(InstallError) as ctx:
            execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        message=str(ctx.exception)
        self.assertTrue(message.startswith('Existing Codex config requires manual subagent settings for gpt-6-luna; refusing overwrite.'))
        self.assertIn(str(self.config),message)
        self.assertIn('default_subagent_model = "gpt-6-luna"; default_subagent_reasoning_effort = "max" .',message)
        self.assertIn('--codex-model inherit',message)
        self.assertTrue(message.endswith('Nothing changed.'))

    def test_error_without_effort_has_no_effort_part(self):
        self.write_config('model = "gpt-6-sol"\n')
        with self.assertRaises(InstallError) as ctx:
            execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna'])
        self.assertIn('default_subagent_model = "gpt-6-luna" . Or use',str(ctx.exception))
        self.assertNotIn('reasoning_effort',str(ctx.exception))

    def test_settings_only_in_comment_are_refused_and_nothing_is_written(self):
        before=self.write_config('model = "gpt-6-sol"\n[agents]\n'
                                 '# default_subagent_model = "gpt-6-luna"\n'
                                 '# default_subagent_reasoning_effort = "max"\n')
        with self.assertRaises(InstallError):
            execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assert_nothing_written()

    def test_settings_really_present_install_and_leave_config_identical(self):
        before=self.write_config('[agents]\nenabled = true\nmax_concurrent_threads_per_session = 3\n'
                                 'default_subagent_model = "gpt-6-luna"\n'
                                 'default_subagent_reasoning_effort = "max"\n')
        execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assertTrue((self.home/'.codex/skills/auto-orchestrator/SKILL.md').is_file())

    def test_wrong_effort_is_refused(self):
        before=self.write_config('[agents]\nenabled = true\nmax_concurrent_threads_per_session = 3\n'
                                 'default_subagent_model = "gpt-6-luna"\n'
                                 'default_subagent_reasoning_effort = "high"\n')
        with self.assertRaises(InstallError):
            execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assert_nothing_written()

    def test_inherit_succeeds_and_leaves_config_identical(self):
        before=self.write_config('model = "gpt-6-sol"\n')
        execute(self.home,{'codex'},codex_model='inherit')
        self.assertEqual(self.config.read_bytes(),before)

    def test_invalid_toml_is_refused_before_any_write(self):
        before=self.write_config('[agents\nbroken = \n')
        with self.assertRaises(InstallError):
            execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assert_nothing_written()

    def test_crlf_our_block_installs_and_file_stays_identical(self):
        before=self.write_config(self.our_block())
        notes=execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assertFalse(self.config.with_name('config.toml.bak').exists())
        self.assertTrue(any(n.startswith('installed ') for n in notes))
        self.assertTrue((self.home/'.codex/skills/auto-orchestrator/SKILL.md').is_file())

    def test_crlf_second_install_is_clean(self):
        before=self.write_config(self.our_block())
        execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assertFalse(self.config.with_name('config.toml.bak').exists())

    def test_crlf_uninstall_matches_lf(self):
        results=[]
        for name,newline in (('lf','\n'),('crlf','\r\n')):
            home=(Path(self.tmp.name)/name).resolve()
            (home/'.codex').mkdir(parents=True)
            config=home/'.codex/config.toml'
            before=self.our_block(newline=newline).encode('utf-8')
            config.write_bytes(before)
            execute(home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
            notes=execute(home,{'codex'},uninstall=True)
            files=sorted(p.relative_to(home).as_posix() for p in home.rglob('*') if p.is_file())
            results.append((config.read_bytes()==before,
                            [n.replace(str(home),'<HOME>') for n in notes], files))
        self.assertTrue(results[1][0])
        self.assertEqual(results[0],results[1])

    def test_crlf_other_model_without_manifest_entry_is_refused_and_nothing_written(self):
        before=self.write_config(self.our_block(model='gpt-6-sol',effort='medium'))
        with self.assertRaises(InstallError) as ctx:
            execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertIn('Existing unmanaged/modified file: '+str(self.config),str(ctx.exception))
        self.assertEqual(self.config.read_bytes(),before)
        self.assert_nothing_written()

    def test_crlf_config_with_extra_user_settings_installs_and_stays_identical(self):
        before=self.write_config('model = "gpt-6-sol"\r\n'+self.our_block()+'[features]\r\nhooks = true\r\n')
        execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),before)
        self.assertFalse(self.config.with_name('config.toml.bak').exists())
        self.assertTrue((self.home/'.codex/skills/auto-orchestrator/SKILL.md').is_file())

    def test_crlf_dry_run_writes_nothing(self):
        before=self.write_config(self.our_block())
        notes=execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'],dry_run=True)
        self.assertTrue(any(n.startswith('would install ') for n in notes))
        self.assertEqual(self.config.read_bytes(),before)
        self.assertFalse(self.config.with_name('config.toml.bak').exists())
        self.assert_nothing_written()

    def test_crlf_other_model_known_to_manifest_is_updated_like_lf(self):
        execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-sol:medium'])
        crlf=self.our_block(model='gpt-6-sol',effort='medium').encode('utf-8')
        self.config.write_bytes(crlf)
        manifest_path=self.home/'.auto-orchestrator/auto-orchestrator-global-manifest.json'
        manifest=json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['files'][str(self.config)]=hashlib.sha256(crlf).hexdigest()
        manifest_path.write_text(json.dumps(manifest),encoding='utf-8')
        execute(self.home,{'codex'},models_set=['codex.subagent=gpt-6-luna:max'])
        self.assertEqual(self.config.read_bytes(),self.our_block(newline='\n').encode('utf-8'))
        self.assertEqual(self.config.with_name('config.toml.bak').read_bytes(),crlf)


if __name__=='__main__':unittest.main()
