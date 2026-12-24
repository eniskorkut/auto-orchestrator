import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from tools.hook_bridge import opaque
from tools.perf import analyze, load_events, path_for, append_event

ROOT = Path(__file__).resolve().parents[1]

class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.project=Path(self.tmp.name)
    def tearDown(self):
        self.tmp.cleanup()
    def send(self,platform,event,payload):
        command=[sys.executable,str(ROOT/'tools/hook_bridge.py'),platform]
        if event: command.append(event)
        command+=['--root',str(self.project)]
        r=subprocess.run(command,input=json.dumps(payload),text=True,capture_output=True,timeout=5)
        self.assertEqual(r.returncode,0,r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def test_codex_actual_events_and_no_prompt_leak(self):
        sid='private-session-id';tid='t1'
        base={'session_id':sid,'turn_id':tid}
        msg=self.send('codex','',{**base,'hook_event_name':'UserPromptSubmit','prompt':'secret API_TOKEN=123'})
        self.assertIn('additionalContext',msg['hookSpecificOutput'])
        self.send('codex','',{**base,'hook_event_name':'SubagentStart','agent_id':'child-A'})
        self.send('codex','',{**base,'hook_event_name':'SubagentStart','agent_id':'child-B'})
        self.send('codex','',{**base,'hook_event_name':'SubagentStop','agent_id':'child-A'})
        self.send('codex','',{**base,'hook_event_name':'SubagentStop','agent_id':'child-B'})
        run=opaque('codex',sid,tid)
        append_event(self.project,run,'verified')
        self.send('codex','',{**base,'hook_event_name':'Stop'})
        path=path_for(self.project,run)
        data=path.read_text()
        for secret in ('secret API_TOKEN=123',sid,'child-A','child-B'):
            self.assertNotIn(secret,data)
        summary=analyze(run,load_events(path))
        self.assertEqual(summary.subagents,2)
        self.assertTrue(summary.verified)
        self.assertEqual(summary.status,'success')

    def test_codex_native_stop_hooks_always_emit_safe_json(self):
        base={'session_id':'session-id','turn_id':'turn-id'}
        self.send('codex','',{**base,'hook_event_name':'UserPromptSubmit'})
        for event in ('SubagentStop','Stop'):
            result=self.send('codex','',{**base,'hook_event_name':event,
                                        'agent_id':'native-agent-id',
                                        'last_assistant_message':'SECRET'})
            self.assertEqual(result,{'continue':True})
            self.assertNotIn('SECRET',json.dumps(result))
        # SubagentStop may arrive without a turn_id; this is still a JSON
        # output contract, and can record native start/stop separately.
        result=self.send('codex','',{'session_id':'s','hook_event_name':'SubagentStop',
                                   'agent_id':'native-agent-id'})
        self.assertEqual(result,{'continue':True})
        self.assertEqual(self.send('codex','',{'hook_event_name':'Stop'}),{'continue':True})

    def test_codex_unverified_never_claims(self):
        base={'session_id':'s','turn_id':'t'}
        for e in ('UserPromptSubmit','Stop'):
            self.send('codex','',{**base,'hook_event_name':e})
        run=opaque('codex','s','t')
        summary=analyze(run,load_events(path_for(self.project,run)))
        self.assertFalse(summary.has_valid_estimate)

    def test_cursor_native_permission_output_contract(self):
        response=self.send('cursor','subagentStart',{
            'parent_conversation_id':'cursor-parent',
            'subagent_id':'cursor-tool-native-id',
            'task':'SENSITIVE_PROMPT_DO_NOT_PERSIST'})
        self.assertEqual(response,{'permission':'allow'})
        self.assertNotIn('SENSITIVE_PROMPT',json.dumps(response))
        response=self.send('cursor','subagentStop',{
            'parent_conversation_id':'cursor-parent',
            'status':'completed',
            'task':'SENSITIVE_PROMPT_DO_NOT_PERSIST'})
        self.assertEqual(response,{})

    def test_antigravity_stop_respects_background(self):
        base={'conversationId':'conversation-123'}
        r=self.send('antigravity','SessionStart',base)
        self.assertIn('injectSteps',r)
        r=self.send('antigravity','Stop',{**base,'fullyIdle':False,'terminationReason':'model_stop'})
        self.assertEqual(r['decision'],'allow')
        run=opaque('antigravity','conversation-123')
        self.assertEqual(analyze(run,load_events(path_for(self.project,run))).status,'running')
        self.send('antigravity','Stop',{**base,'fullyIdle':True,'terminationReason':'model_stop'})
        summary=analyze(run,load_events(path_for(self.project,run)))
        self.assertEqual(summary.status,'success')
        self.assertEqual(summary.subagents,0)
        self.assertFalse(summary.has_valid_estimate)

    def test_config_paths_have_valid_schema(self):
        codex=json.loads((ROOT/'.codex/hooks.json').read_text())
        antigravity=json.loads((ROOT/'.agents/hooks.json').read_text())
        self.assertIn('SubagentStart',codex['hooks'])
        self.assertIn('Stop',antigravity['auto-orchestrator'])
        self.assertNotIn('SubagentStart',antigravity['auto-orchestrator'])

class CodexTranscriptModelTests(unittest.TestCase):
    """SubagentStop reads model and effort from the subagent rollout, never from the payload."""

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.project=Path(self.tmp.name)
        self.transcripts=tempfile.TemporaryDirectory()
        self.addCleanup(self.transcripts.cleanup)
        self.dir=Path(self.transcripts.name)
        self.base={'session_id':'codex-session','turn_id':'codex-turn'}
        self.run=opaque('codex','codex-session','codex-turn')

    def tearDown(self):
        self.tmp.cleanup()

    def send(self,payload):
        command=[sys.executable,str(ROOT/'tools/hook_bridge.py'),'codex','--root',str(self.project)]
        r=subprocess.run(command,input=json.dumps(payload),text=True,capture_output=True,timeout=5)
        self.assertEqual(r.returncode,0,r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def rollout(self,lines,name='rollout-secret-name.jsonl'):
        path=self.dir/name
        path.write_text(''.join(json.dumps(line)+'\n' for line in lines),encoding='utf-8')
        return path

    def stop_with(self,transcript,agent='child-A'):
        self.send({**self.base,'hook_event_name':'UserPromptSubmit','prompt':'SECRET-XYZ'})
        self.send({**self.base,'hook_event_name':'SubagentStart','agent_id':agent})
        self.send({**self.base,'hook_event_name':'SubagentStop','agent_id':agent,
                   'agent_transcript_path':str(transcript),'model':'session-model'})
        stops=[e for e in load_events(path_for(self.project,self.run)) if e['event']=='agent-stop']
        self.assertEqual(len(stops),1)
        return stops[0]

    def meta(self,ident):
        return {'type':'session_meta','payload':{'id':ident}}

    def context(self,model,effort):
        return {'type':'turn_context','payload':{'model':model,'effort':effort}}

    def test_last_turn_context_wins_and_nothing_private_is_stored(self):
        path=self.rollout([self.meta('child-A'),self.context('gpt-5-old','low'),
                           {'type':'user','payload':{'text':'SECRET-XYZ'}},
                           self.context('gpt-6-luna','max')])
        stop=self.stop_with(path)
        self.assertEqual(stop['model'],'gpt-6-luna')
        self.assertEqual(stop['effort'],'max')
        log=path_for(self.project,self.run).read_text()
        self.assertNotIn('SECRET-XYZ',log)
        self.assertNotIn('rollout-secret-name',log)
        self.assertNotIn('session-model',log)
        for file in (self.project/'.auto-orchestrator').rglob('*'):
            if file.is_file():
                self.assertNotIn('SECRET-XYZ',file.read_text(errors='ignore'))
                self.assertNotIn('rollout-secret-name',file.read_text(errors='ignore'))

    def test_session_id_mismatch_ignores_the_file(self):
        path=self.rollout([self.meta('someone-else'),self.context('gpt-6-luna','max')])
        stop=self.stop_with(path)
        self.assertNotIn('model',stop)
        self.assertNotIn('effort',stop)

    def test_symlink_missing_wrong_suffix_and_garbage_give_no_model(self):
        real=self.rollout([self.meta('child-A'),self.context('gpt-6-luna','max')])
        link=self.dir/'link.jsonl'
        link.symlink_to(real)
        self.assertNotIn('model',self.stop_with(link))
        self.tmp.cleanup()
        self.tmp=tempfile.TemporaryDirectory()
        self.project=Path(self.tmp.name)
        self.run=opaque('codex','codex-session','codex-turn')
        self.assertNotIn('model',self.stop_with(self.dir/'missing.jsonl'))
        self.tmp.cleanup()
        self.tmp=tempfile.TemporaryDirectory()
        self.project=Path(self.tmp.name)
        self.run=opaque('codex','codex-session','codex-turn')
        txt=self.dir/'rollout.txt'
        txt.write_text(json.dumps(self.context('gpt-6-luna','max')))
        self.assertNotIn('model',self.stop_with(txt))
        self.tmp.cleanup()
        self.tmp=tempfile.TemporaryDirectory()
        self.project=Path(self.tmp.name)
        self.run=opaque('codex','codex-session','codex-turn')
        garbage=self.dir/'garbage.jsonl'
        garbage.write_bytes(b'\xff\xfe{not json\n[1,2]\n')
        stop=self.stop_with(garbage)
        self.assertNotIn('model',stop)

    def test_big_rollout_reads_only_the_first_and_last_window(self):
        filler=json.dumps({'type':'response_item','payload':'x'*4096})+'\n'
        head=json.dumps(self.meta('child-A'))+'\n'+json.dumps(self.context('early-model','low'))+'\n'
        tail=json.dumps(self.context('gpt-6-luna','max'))+'\n'
        middle=(filler*((9*1024*1024)//len(filler)))
        path=self.dir/'big.jsonl'
        path.write_text(head+middle+tail,encoding='utf-8')
        self.assertGreater(path.stat().st_size,8*1024*1024)
        stop=self.stop_with(path)
        self.assertEqual(stop['model'],'gpt-6-luna')
        self.assertEqual(stop['effort'],'max')

    def test_session_model_in_payload_is_never_used(self):
        path=self.rollout([self.meta('child-A')])
        self.assertNotIn('model',self.stop_with(path))


if __name__=='__main__': unittest.main()
