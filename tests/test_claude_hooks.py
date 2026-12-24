import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools import claude_hooks as ch
from tools.dashboard import Store
from tools.event_model import PLATFORMS as EVENT_PLATFORMS
from tools.hook_bridge import opaque
from tools.office_model import build_office
from tools.perf import append_event, load_events, path_for
from tools.project_registry import PLATFORMS as REGISTRY_PLATFORMS

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = str(ROOT / 'tools' / 'hook_bridge.py')
PY = sys.executable
SECRET = 'SECRET_PROMPT_TEXT_42'
USER_GROUP = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'echo user'}]}


def ours(root: str) -> dict:
    return {'type': 'command', 'command': PY, 'args': [BRIDGE, 'claude', '--root', root], 'timeout': 5}


class MergeRemoveTests(unittest.TestCase):
    def test_merged_adds_one_group_per_event_and_is_idempotent(self):
        first = ch.merged(None, PY, BRIDGE, '/proj')
        self.assertTrue(first.endswith('\n'))
        data = json.loads(first)
        for event in ('SessionStart', 'SubagentStart', 'SubagentStop', 'SessionEnd'):
            groups = data['hooks'][event]
            self.assertEqual(len(groups), 1)
            self.assertNotIn('matcher', groups[0])
            self.assertEqual(groups[0]['hooks'], [ours('/proj')])
        self.assertEqual(ch.merged(first, PY, BRIDGE, '/proj'), first)
        self.assertTrue(ch.installed(first))

    def test_merged_keeps_user_content_and_user_hooks_for_same_event(self):
        existing = json.dumps({'theme': 'dark', 'ünïcode': 'çğ',
                               'hooks': {'SessionStart': [USER_GROUP],
                                         'Stop': [USER_GROUP]}}, ensure_ascii=False)
        text = ch.merged(existing, PY, BRIDGE, '/proj')
        self.assertIn('ünïcode', text)  # readable, not escaped
        data = json.loads(text)
        self.assertEqual(data['theme'], 'dark')
        self.assertEqual(data['hooks']['Stop'], [USER_GROUP])
        self.assertEqual(data['hooks']['SessionStart'][0], USER_GROUP)
        self.assertEqual(len(data['hooks']['SessionStart']), 2)
        self.assertEqual(ch.merged(text, PY, BRIDGE, '/proj'), text)

    def test_merged_replaces_old_handler_with_new_root(self):
        old = ch.merged(None, PY, BRIDGE, '/old')
        new = json.loads(ch.merged(old, PY, BRIDGE, '/new'))
        self.assertEqual(len(new['hooks']['SubagentStart']), 1)
        self.assertEqual(new['hooks']['SubagentStart'][0]['hooks'], [ours('/new')])

    def test_removed_keeps_user_content_equal_and_returns_none_when_empty(self):
        existing = {'theme': 'dark', 'hooks': {'SessionStart': [USER_GROUP]}}
        text = ch.merged(json.dumps(existing), PY, BRIDGE, '/proj')
        back = json.loads(ch.removed(text))
        self.assertEqual(back, existing)
        self.assertIsNone(ch.removed(ch.merged(None, PY, BRIDGE, '/proj')))
        self.assertFalse(ch.installed(ch.removed(text)))

    def test_removed_keeps_user_hooks_and_empty_user_hooks_object(self):
        existing = json.dumps({'hooks': {'SessionStart': [USER_GROUP]}})
        text = ch.merged(existing, PY, BRIDGE, '/proj')
        self.assertEqual(json.loads(ch.removed(text)), {'hooks': {'SessionStart': [USER_GROUP]}})
        only_empty = json.dumps({'hooks': {}, 'x': 1})
        self.assertEqual(json.loads(ch.removed(only_empty)), {'hooks': {}, 'x': 1})

    def test_merged_and_removed_keep_user_handler_in_mixed_group(self):
        mixed = {'hooks': {'SessionEnd': [{'hooks': [
            {'type': 'command', 'command': 'user'}, ours('/p')]}]}}
        text = ch.merged(json.dumps(mixed), PY, BRIDGE, '/proj')
        self.assertEqual(json.loads(text)['hooks']['SessionEnd'][0]['hooks'],
                         [{'type': 'command', 'command': 'user'}])
        back = json.loads(ch.removed(text))
        self.assertEqual(back['hooks']['SessionEnd'][0]['hooks'],
                         [{'type': 'command', 'command': 'user'}])

    def test_installed_false_for_user_only_and_bad_input(self):
        self.assertFalse(ch.installed(None))
        self.assertFalse(ch.installed('{not json'))
        self.assertFalse(ch.installed(json.dumps({'hooks': {'SessionStart': [USER_GROUP]}})))

    def test_malformed_or_wrong_types_are_refused(self):
        bad = ['{not json', '[]', '"text"', json.dumps({'hooks': []}),
               json.dumps({'hooks': {'SessionStart': {}}}), json.dumps({'hooks': {'SessionEnd': None}})]
        for text in bad:
            with self.subTest(text=text):
                with self.assertRaises(ch.ClaudeHooksError):
                    ch.merged(text, PY, BRIDGE, '/proj')
                with self.assertRaises(ch.ClaudeHooksError):
                    ch.removed(text)
        self.assertIsInstance(ch.ClaudeHooksError('x'), ValueError)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        self.home = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()
        self.home.cleanup()

    def send(self, payload, raw=None):
        text = raw if raw is not None else json.dumps(payload)
        r = subprocess.run([PY, BRIDGE, 'claude', '--root', str(self.project)],
                           input=text, text=True, capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, '')
        return r

    def run_files(self):
        return sorted((self.project / '.auto-orchestrator' / 'runs').glob('*.jsonl'))

    def events(self, run):
        return load_events(path_for(self.project, run))

    def test_no_secret_is_stored_and_stdout_empty_for_every_event(self):
        session = 'session-private-1'
        self.send({'hook_event_name': 'SessionStart', 'session_id': session, 'prompt': SECRET})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'agent-raw-1',
                   'agent_type': 'secret-type', 'transcript_path': '/secret/transcript.jsonl',
                   'prompt': SECRET})
        self.send({'hook_event_name': 'SubagentStop', 'session_id': session, 'agent_id': 'agent-raw-1',
                   'last_assistant_message': SECRET, 'agent_type': 'secret-type'})
        self.send({'hook_event_name': 'SessionEnd', 'session_id': session, 'reason': 'other',
                   'prompt': SECRET})
        data = ''.join(p.read_text(encoding='utf-8') for p in self.run_files())
        for leaked in (SECRET, session, 'agent-raw-1', 'secret-type', 'transcript'):
            self.assertNotIn(leaked, data)

    def test_two_parallel_subagents_one_stopped(self):
        session = 'parallel'
        self.send({'hook_event_name': 'SessionStart', 'session_id': session})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'A'})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'B'})
        self.send({'hook_event_name': 'SubagentStop', 'session_id': session, 'agent_id': 'A'})
        run = opaque('claude', session, 0)
        events = self.events(run)
        self.assertEqual((events[0]['event'], events[0]['platform']), ('start', 'claude'))
        starts = [e['agent_id'] for e in events if e['event'] == 'agent-start']
        stops = [e['agent_id'] for e in events if e['event'] == 'agent-stop']
        self.assertEqual(starts, [opaque('A'), opaque('B')])
        self.assertEqual(stops, [opaque('A')])
        self.assertEqual(len(self.run_files()), 1)

    def test_background_subagent_stops_after_other_events(self):
        session = 'background'
        self.send({'hook_event_name': 'SessionStart', 'session_id': session})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'bg'})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'fg'})
        self.send({'hook_event_name': 'SubagentStop', 'session_id': session, 'agent_id': 'fg'})
        self.send({'hook_event_name': 'SessionStart', 'session_id': session})  # repeat, no change
        self.send({'hook_event_name': 'SubagentStop', 'session_id': session, 'agent_id': 'bg'})
        run = opaque('claude', session, 0)
        stops = [e['agent_id'] for e in self.events(run) if e['event'] == 'agent-stop']
        self.assertEqual(stops, [opaque('fg'), opaque('bg')])
        self.assertEqual(len(self.run_files()), 1)

    def test_stop_never_creates_a_run_or_an_agent_from_another_run(self):
        self.send({'hook_event_name': 'SubagentStop', 'session_id': 'ghost', 'agent_id': 'x'})
        self.send({'hook_event_name': 'SessionEnd', 'session_id': 'ghost', 'reason': 'clear'})
        self.assertEqual(self.run_files(), [])
        session = 'old-agent'
        self.send({'hook_event_name': 'SessionStart', 'session_id': session})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'first'})
        self.send({'hook_event_name': 'SessionEnd', 'session_id': session, 'reason': 'resume'})
        self.send({'hook_event_name': 'SubagentStop', 'session_id': session, 'agent_id': 'first'})
        self.assertEqual(len(self.run_files()), 1)
        self.assertEqual([e['event'] for e in self.events(opaque('claude', session, 0))], ['start', 'agent-start', 'finish'])

    def test_resumed_session_gets_a_second_run(self):
        session = 'resume-me'
        self.send({'hook_event_name': 'SessionStart', 'session_id': session})
        self.send({'hook_event_name': 'SessionEnd', 'session_id': session, 'reason': 'logout'})
        self.send({'hook_event_name': 'SessionStart', 'session_id': session})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'next'})
        first = self.events(opaque('claude', session, 0))
        second = self.events(opaque('claude', session, 1))
        self.assertEqual(first[-1]['event'], 'finish')
        self.assertEqual(first[-1]['status'], 'success')
        self.assertEqual(second[0]['event'], 'start')
        self.assertEqual(second[1]['agent_id'], opaque('next'))
        self.assertEqual(len(self.run_files()), 2)

    def test_malformed_input_exits_zero_and_creates_nothing(self):
        self.send(None, raw='not json at all')
        self.send(None, raw='[1,2,3]')
        self.send({'hook_event_name': 'SessionStart'})
        self.send({'hook_event_name': 'SessionStart', 'session_id': 42})
        self.assertEqual(self.run_files(), [])

    def test_hook_uses_cwd_when_root_is_missing(self):
        payload = {'hook_event_name': 'SessionStart', 'session_id': 'cwd-case',
                   'cwd': str(self.project)}
        r = subprocess.run([PY, BRIDGE, 'claude'], input=json.dumps(payload), text=True,
                           capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, '')
        self.assertEqual(len(self.run_files()), 1)


class OfficeAndPlatformTests(unittest.TestCase):
    def test_claude_run_with_open_agent_is_unlinked_working(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            session = 'office-session'
            for payload in (
                {'hook_event_name': 'SessionStart', 'session_id': session},
                {'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': 'open-one'},
            ):
                r = subprocess.run([PY, BRIDGE, 'claude', '--root', str(project)],
                                   input=json.dumps(payload), text=True, capture_output=True, timeout=20)
                self.assertEqual(r.returncode, 0)
            store = Store(project)
            proj = {'project_id': 'p_' + '1' * 16, 'name': 'Lab', 'description': '', 'root': str(project),
                    'theme': 'ai', 'created_at': 0, 'updated_at': 0, 'agents': []}
            office = build_office(proj, store.state(), bindings=[], detail_provider=store.detail)
            self.assertEqual(len(office['unlinked_sessions']), 1)
            item = office['unlinked_sessions'][0]
            self.assertEqual(item['platform'], 'claude')
            self.assertEqual(item['status'], 'working')

    def test_claude_platform_is_accepted_by_perf_and_registries(self):
        self.assertIn('claude', EVENT_PLATFORMS)
        self.assertIn('claude', REGISTRY_PLATFORMS)
        with tempfile.TemporaryDirectory() as tmp:
            append_event(Path(tmp), 'perf-claude', 'start', platform='claude')
            self.assertEqual(load_events(path_for(Path(tmp), 'perf-claude'))[0]['platform'], 'claude')


class ClaudeTranscriptModelTests(unittest.TestCase):
    """SubagentStop reads model and effort from the subagent transcript, never from the payload."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        self.transcripts = tempfile.TemporaryDirectory()
        self.addCleanup(self.transcripts.cleanup)
        self.dir = Path(self.transcripts.name)

    def send(self, payload):
        r = subprocess.run([PY, BRIDGE, 'claude', '--root', str(self.project)],
                           input=json.dumps(payload), text=True, capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, '')

    def run_files(self):
        return sorted((self.project / '.auto-orchestrator' / 'runs').glob('*.jsonl'))

    def events(self, run):
        return load_events(path_for(self.project, run))

    def transcript(self, lines, name='agent-secret-transcript.jsonl'):
        path = self.dir / name
        path.write_text(''.join(json.dumps(line) + '\n' for line in lines), encoding='utf-8')
        return path

    def stop_after(self, transcript, session='claude-session-m', agent='agent-m'):
        self.send({'hook_event_name': 'SessionStart', 'session_id': session})
        self.send({'hook_event_name': 'SubagentStart', 'session_id': session, 'agent_id': agent})
        self.send({'hook_event_name': 'SubagentStop', 'session_id': session, 'agent_id': agent,
                   'agent_transcript_path': str(transcript), 'model': 'payload-model',
                   'prompt': SECRET})
        stops = [e for e in self.events(self.run_files()[0].stem) if e['event'] == 'agent-stop']
        self.assertEqual(len(stops), 1)
        return stops[0]

    def assistant(self, agent, model, effort='medium'):
        return {'type': 'assistant', 'isSidechain': True, 'agentId': agent, 'effort': effort,
                'message': {'model': model}}

    def test_last_real_model_of_this_agent_wins_and_private_text_stays_out(self):
        path = self.transcript([
            {'type': 'user', 'agentId': 'agent-m', 'message': {'content': SECRET}},
            self.assistant('agent-m', 'claude-old-1', 'low'),
            self.assistant('agent-m', 'claude-haiku-5-5', 'medium'),
            self.assistant('agent-m', '<synthetic>', 'high'),
            self.assistant('other-agent', 'claude-other', 'max'),
        ])
        stop = self.stop_after(path)
        self.assertEqual(stop['model'], 'claude-haiku-5-5')
        self.assertEqual(stop['effort'], 'medium')
        data = ''.join(p.read_text(encoding='utf-8') for p in self.run_files())
        for secret in (SECRET, 'agent-secret-transcript', 'payload-model', 'claude-other'):
            self.assertNotIn(secret, data)

    def test_missing_or_unusable_transcript_records_no_model(self):
        self.assertNotIn('model', self.stop_after(self.dir / 'missing.jsonl'))
        path = self.dir / 'notes.txt'
        path.write_text(json.dumps(self.assistant('agent-m', 'claude-haiku-5-5')))
        self.assertNotIn('model', self.stop_after(path, session='claude-session-n'))
        path = self.transcript([self.assistant('agent-m', '<synthetic>')], name='synthetic.jsonl')
        self.assertNotIn('model', self.stop_after(path, session='claude-session-s'))


if __name__ == '__main__':
    unittest.main()
