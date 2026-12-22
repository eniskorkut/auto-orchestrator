import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from tools import doctor
from tools.doctor import check, main
from tools.install import MANIFEST_RELATIVE, install
from tools.install_global import execute
ROOT = Path(__file__).resolve().parents[1]
class DoctorTests(unittest.TestCase):
    def test_missing_then_ready(self):
        with tempfile.TemporaryDirectory() as td:
            home=Path(td)
            self.assertFalse(all(all(x.values()) for x in check(home,'all').values()))
            execute(home,{'codex','opencode','antigravity','cursor'})
            self.assertTrue(all(all(x.values()) for x in check(home,'all').values()))


class ProjectDoctorTests(unittest.TestCase):
    """doctor --root checks the project install when <root>/.auto-orchestrator/install-manifest.json exists."""

    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base=Path(temp.name).resolve()
        self.home=base/'home'
        self.home.mkdir()
        self.project=base/'project'
        self.project.mkdir()
        install(self.project,'all','inherit',False,False)
        self.manifest=self.project/MANIFEST_RELATIVE

    def run_main(self,argv):
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=main(argv)
        return code,out.getvalue(),err.getvalue()

    def project_argv(self,*extra):
        return ['--home',str(self.home),'--root',str(self.project),*extra]

    def test_fresh_project_install_is_ready(self):
        code,out,_=self.run_main(self.project_argv())
        self.assertEqual(code,0)
        self.assertIn('READY FOR MANUAL IDE SMOKE TEST',out)
        report=json.JSONDecoder().raw_decode(out)[0]['project']
        self.assertEqual(report['missing'],[])
        self.assertGreater(report['files'],0)
        self.assertIn('codex',report['platforms'])

    def test_removed_file_is_missing_and_exit_1(self):
        (self.project/'tools'/'vault.py').unlink()
        code,out,_=self.run_main(self.project_argv())
        self.assertEqual(code,1)
        self.assertIn('MISSING INSTALLED FILES',out)
        report=json.JSONDecoder().raw_decode(out)[0]['project']
        self.assertEqual(report['missing'],['tools/vault.py'])

    def test_broken_manifest_is_a_clear_error_without_traceback(self):
        self.manifest.write_text('{not json',encoding='utf-8')
        code,out,err=self.run_main(self.project_argv())
        self.assertEqual(code,2)
        self.assertIn('PROJECT INSTALL MANIFEST INVALID',err)
        self.assertNotIn('Traceback',err)
        self.assertEqual(out,'')

    def test_manifest_paths_must_stay_inside_the_project(self):
        for bad in ('../escape.txt', str(self.home/'x')):
            value=json.loads(self.manifest.read_text(encoding='utf-8'))
            value['files'][bad]='0'*64
            self.manifest.write_text(json.dumps(value),encoding='utf-8')
            code,_,err=self.run_main(self.project_argv())
            self.assertEqual(code,2,bad)
            self.assertIn('inside the project',err)

    def test_no_manifest_checks_home_and_says_so(self):
        empty=self.home.parent/'empty-project'
        empty.mkdir()
        execute(self.home,{'codex','opencode','antigravity','cursor'})
        code,out,err=self.run_main(['--home',str(self.home),'--root',str(empty)])
        self.assertEqual(code,0)
        self.assertIn('READY FOR MANUAL IDE SMOKE TEST',out)
        self.assertNotIn('"project"',out)
        self.assertIn('no project install found',err)

    def test_explicit_platform_keeps_home_check(self):
        code,out,_=self.run_main(self.project_argv('--platform','codex'))
        self.assertEqual(code,1)  # the home install is empty
        self.assertNotIn('"project"',out)
        self.assertIn('MISSING INSTALLED FILES',out)

    def test_platform_all_home_check_still_lists_the_four_home_platforms(self):
        execute(self.home,{'codex','opencode','antigravity','cursor'})
        code,out,_=self.run_main(['--home',str(self.home),'--platform','all'])
        self.assertEqual(code,0)
        report=json.JSONDecoder().raw_decode(out)[0]
        self.assertEqual(set(report),{'codex','opencode','antigravity','cursor'})
        self.assertNotIn('claude',report)

    def test_claude_without_root_prints_per_project_message_and_exits_2(self):
        code,out,err=self.run_main(['--home',str(self.home),'--platform','claude'])
        self.assertEqual(code,2)
        self.assertEqual(out,'')
        self.assertIn('Claude Code is installed per project',err)
        self.assertIn('--root <project>',err)
        self.assertNotIn('Traceback',err)

    def test_claude_home_check_does_not_read_the_home_install(self):
        execute(self.home,{'codex','opencode','antigravity','cursor'})
        code,out,err=self.run_main(['--home',str(self.home),'--platform','claude'])
        self.assertEqual(code,2)
        self.assertNotIn('"codex"',out)
        self.assertIn('per project',err)

    def test_claude_with_root_checks_the_project_install(self):
        code,out,err=self.run_main(self.project_argv('--platform','claude'))
        self.assertEqual(code,0,err)
        self.assertIn('READY FOR MANUAL IDE SMOKE TEST',out)
        report=json.JSONDecoder().raw_decode(out)[0]['project']
        self.assertEqual(report['missing'],[])
        self.assertIn('claude',report['platforms'])

    def test_claude_with_root_reports_missing_claude_file(self):
        (self.project/'.claude'/'skills'/'auto-orchestrator'/'SKILL.md').unlink()
        code,out,_=self.run_main(self.project_argv('--platform','claude'))
        self.assertEqual(code,1)
        self.assertIn('MISSING INSTALLED FILES',out)
        report=json.JSONDecoder().raw_decode(out)[0]['project']
        self.assertIn('.claude/skills/auto-orchestrator/SKILL.md',report['missing'])

    def test_claude_with_root_but_no_manifest_exits_2(self):
        empty=self.home.parent/'no-install-project'
        empty.mkdir()
        code,out,err=self.run_main(['--home',str(self.home),'--root',str(empty),'--platform','claude'])
        self.assertEqual(code,2)
        self.assertEqual(out,'')
        self.assertIn('Claude Code is installed per project',err)
        self.assertIn('no Claude Code project install',err)

    def test_project_without_claude_exits_2(self):
        codex_only=self.home.parent/'codex-project'
        codex_only.mkdir()
        install(codex_only,'codex','inherit',False,False)
        code,out,err=self.run_main(['--home',str(self.home),'--root',str(codex_only),'--platform','claude'])
        self.assertEqual(code,2)
        self.assertIn('Claude Code is installed per project',err)

    def test_claude_is_an_accepted_platform_value(self):
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()) as err:
            main(['--home',str(self.home),'--platform','bogus'])  # argparse rejects unknown values
        self.assertEqual(caught.exception.code,2)
        self.assertIn('claude',err.getvalue())

    def test_script_mode_run_through_subprocess(self):
        argv=[sys.executable,str(ROOT/'tools'/'doctor.py'),'--home',str(self.home),'--root',str(self.project)]
        ready=subprocess.run(argv,cwd=str(self.home),capture_output=True,text=True,timeout=120)
        self.assertEqual(ready.returncode,0,ready.stderr)
        self.assertIn('READY FOR MANUAL IDE SMOKE TEST',ready.stdout)
        (self.project/'tools'/'vault.py').unlink()
        missing=subprocess.run(argv,cwd=str(self.home),capture_output=True,text=True,timeout=120)
        self.assertEqual(missing.returncode,1,missing.stderr)
        self.assertIn('MISSING INSTALLED FILES',missing.stdout)
        self.assertNotIn('Traceback',missing.stderr)
