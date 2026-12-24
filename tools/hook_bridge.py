#!/usr/bin/env python3
"""Codex, Antigravity, Cursor and Claude Code lifecycle bridge; read stdin, never persist prompts.

Only Codex SubagentStart/SubagentStop expose authoritative subagent runtimes.
Antigravity's invoke_subagent Pre/PostToolUse measure tool dispatch only, so they
must NOT be interpreted as completed agent wall-time or claimed as time saved.

On Codex and Claude SubagentStop the model and effort are read from the
subagent's own transcript (agent_transcript_path) and stored on agent-stop.
Nothing else from the transcript is stored, and the path is never stored.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
try:
    from tools.perf import EventError, append_event, load_events, path_for
except ModuleNotFoundError:
    from perf import EventError, append_event, load_events, path_for

POLICY = ('Auto-Orchestrator: for non-trivial coding tasks read '
          'auto-orchestrator SKILL.md (project-local or globally installed). Delegate independent work '
          'to native subagents automatically when safe, with max 3 concurrent; '
          'use one agent for trivial work. Verify changes before reporting. '
          'Do not invent subagent timings or human time savings.')


def opaque(*values: object) -> str:
    value = '|'.join(str(v) for v in values)
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:24]


def already_finished(root: Path, run_id: str) -> bool:
    path=path_for(root, run_id)
    return path.exists() and any(x.get('event')=='finish' for x in load_events(path))


def record(root: Path, run_id: str, event: str, **kwargs) -> None:
    path=path_for(root, run_id)
    if event=='start' and path.exists():
        return
    if event!='start' and (not path.exists() or already_finished(root, run_id)):
        return
    if event in ('agent-start','agent-stop'):
        existing=load_events(path)
        agent=kwargs['agent_id']
        if any(x.get('event')==event and x.get('agent_id')==agent for x in existing):
            return
    append_event(root,run_id,event,**kwargs)


def observe_supervised(root: Path, platform: str, native_id: object, event: str) -> None:
    """Only pre-existing Supervisor DBs; no implicit run, claim or completion."""
    db=root/'.auto-orchestrator'/'supervisor.sqlite3'
    if not db.is_file() or db.is_symlink() or not isinstance(native_id,str):
        return
    try:
        try:
            from tools.supervisor import Supervisor, SupervisorError
        except ModuleNotFoundError:
            from supervisor import Supervisor, SupervisorError
        supervisor=Supervisor(root)
        try:
            supervisor.observe_native(platform,native_id,event)
        finally:
            supervisor.close()
    except (SupervisorError,OSError,ValueError,sqlite3.Error):
        pass  # Hooks are advisory; do not interrupt native IDE operations.

def handle_codex(payload: dict, root: Path) -> dict:
    event=payload.get('hook_event_name')
    session=payload.get('session_id')
    turn=payload.get('turn_id')
    # Codex Stop/SubagentStop require a JSON stdout document on successful
    # exit. Keep the hook observational: explicitly continue without
    # requesting more model work or auto-approving any permissions.
    neutral={'continue':True} if event in ('SubagentStop','Stop') else {}
    if not session or not isinstance(session,str):
        return neutral
    agent=payload.get('agent_id')
    if event in ('SubagentStart','SubagentStop') and agent:
        # Supervisor identity matching does not depend on turn-specific
        # performance bookkeeping. Some client hook payloads lack turn_id.
        observe_supervised(root,'codex',agent,'start' if event=='SubagentStart' else 'stop')
    if event=='UserPromptSubmit' and turn:
        run=opaque('codex',session,turn)
        record(root,run,'start',platform='codex')
        return {'hookSpecificOutput':{'hookEventName':'UserPromptSubmit','additionalContext':POLICY}}
    if not turn:
        return neutral
    run=opaque('codex',session,turn)
    agent=payload.get('agent_id')
    if event=='SubagentStart' and agent:
        record(root,run,'agent-start',agent_id=opaque(agent))
    elif event=='SubagentStop' and agent:
        model,effort=_agent_model(payload.get('agent_transcript_path'),agent,'codex')
        record(root,run,'agent-stop',agent_id=opaque(agent),model=model,effort=effort)
    elif event=='Stop':
        record(root,run,'finish',status='success')  # Verified only with explicit CLI event.
    return neutral


def handle_antigravity(payload: dict, root: Path, event: str) -> dict:
    session=payload.get('conversationId')
    if not session or not isinstance(session,str):
        return {}
    # A session-scoped duration, not a subagent runtime. A resumed conversation
    # with multiple Stop cycles requires a new session to begin another timing run.
    run=opaque('antigravity',session)
    if event=='SessionStart':
        record(root,run,'start',platform='antigravity')
        return {'injectSteps':[{'ephemeralMessage':POLICY}]}
    if event=='PreInvocation' and payload.get('invocationNum')==0:
        record(root,run,'start',platform='antigravity')
        return {'injectSteps':[{'ephemeralMessage':POLICY}]}
    if event=='Stop':
        if payload.get('fullyIdle') is True:
            record(root,run,'finish',status='success' if payload.get('terminationReason')=='model_stop' else 'failed')
        return {'decision':'allow'}  # Stop requires a decision field.
    return {}


def handle_cursor(payload: dict, root: Path, event: str) -> dict:
    """Cursor project-scoped hook bridge, strictly observation-only."""
    sid=payload.get('session_id') or payload.get('parent_conversation_id')
    if not isinstance(sid,str) or not sid:
        # Invalid/missing identity means no telemetry, but do not block an
        # otherwise authorized native subagent because of a logging failure.
        return {'permission':'allow'} if event=='subagentStart' else {}
    run=opaque('cursor',sid)
    if event=='sessionStart':
        record(root,run,'start',platform='cursor')
        return {'additional_context':POLICY}
    if event=='subagentStart':
        # Cursor's docs expose an ID here, but its subagentStop schema does
        # not promise one. Only link authoritative, identical IDs.
        native=payload.get('subagent_id')
        if isinstance(native,str) and native:
            # Start is observable, but Cursor's documented stop payload does
            # not include the same ID. Do not create unmatched perf spans.
            observe_supervised(root,'cursor',native,'start')
        # Cursor requires schema-valid permission output for subagentStart.
        # Other policy hooks still win on deny; this observes, never denies.
        return {'permission':'allow'}
    if event=='subagentStop':
        native=payload.get('subagent_id')
        if isinstance(native,str) and native:
            # Some versions may provide an ID as an extension; only then may
            # Supervisor match and release evidence. No guessing from task text.
            observe_supervised(root,'cursor',native,'stop')
        # Do NOT assume task text/type or transcript path identifies the agent.
        return {}
    if event=='sessionEnd':
        reason=payload.get('reason')
        status={'completed':'success','aborted':'cancelled','error':'failed',
                'window_close':'cancelled','user_close':'cancelled'}.get(reason,'failed')
        record(root,run,'finish',status=status)
    return {}

CLAUDE_GENERATIONS = 10000
TRANSCRIPT_LIMIT = 8 * 1024 * 1024  # bigger transcripts: only the first and last window
TRANSCRIPT_WINDOW = 1024 * 1024
SYNTHETIC_MODEL = '<synthetic>'


def _transcript_windows(value: object) -> list[bytes]:
    """Raw lines of a bounded window of a native .jsonl transcript, or [].

    Only a regular, non-symlink .jsonl file is read. A file over the limit
    contributes its first and last window; partial lines at the cut are dropped.
    Any problem gives no lines, so the hook stays advisory.
    """
    try:
        if not isinstance(value, str) or not value or '\x00' in value:
            return []
        path = Path(value)
        if path.suffix != '.jsonl' or path.is_symlink() or not path.is_file():
            return []
        size = path.stat().st_size
        with path.open('rb') as handle:
            if size <= TRANSCRIPT_LIMIT:
                data = handle.read(TRANSCRIPT_LIMIT + 1)
                return data.split(b'\n')
            head = handle.read(TRANSCRIPT_WINDOW)
            head = head[:head.rfind(b'\n') + 1]
            handle.seek(size - TRANSCRIPT_WINDOW)
            tail = handle.read(TRANSCRIPT_WINDOW)
            cut = tail.find(b'\n')
            tail = tail[cut + 1:] if cut >= 0 else b''
        return head.split(b'\n') + tail.split(b'\n')
    except Exception:  # advisory: no model rather than a broken hook
        return []


def _transcript_objects(raw_lines: list[bytes]) -> list[dict]:
    values: list[dict] = []
    for raw in raw_lines:
        if not raw.strip():
            continue
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            continue  # torn or foreign line
        if isinstance(value, dict):
            values.append(value)
    return values


def _codex_model(lines: list[dict], agent: str):
    """Last turn_context of a Codex rollout; ignored when session_meta names another agent."""
    if lines and lines[0].get('type') == 'session_meta':
        meta = lines[0].get('payload')
        ident = meta.get('id') if isinstance(meta, dict) else None
        if isinstance(ident, str) and ident and ident != agent:
            return None
    contexts = [line for line in lines if line.get('type') == 'turn_context']
    if not contexts or not isinstance(contexts[-1].get('payload'), dict):
        return None
    payload = contexts[-1]['payload']
    return payload.get('model'), payload.get('effort')


def _claude_model(lines: list[dict], agent: str):
    """Last assistant line with a real model; lines of another agentId are skipped."""
    for line in reversed(lines):
        if line.get('type') != 'assistant':
            continue
        ident = line.get('agentId')
        if ident is not None and ident != agent:
            continue
        message = line.get('message')
        model = message.get('model') if isinstance(message, dict) else None
        if not isinstance(model, str) or not model or model == SYNTHETIC_MODEL:
            continue
        return model, line.get('effort')
    return None


def _agent_model(transcript: object, agent: object, platform: str) -> tuple:
    """(model, effort) from the subagent transcript; (None, None) when unknown.

    The payload's own ``model`` is never used: it may describe the session.
    """
    if not isinstance(agent, str) or not agent:
        return None, None
    try:
        lines = _transcript_objects(_transcript_windows(transcript))
        found = (_codex_model(lines, agent) if platform == 'codex'
                 else _claude_model(lines, agent))
    except Exception:  # advisory: never break the hook
        return None, None
    if not found:
        return None, None
    model, effort = found
    return (model if isinstance(model, str) else None,
            effort if isinstance(effort, str) else None)


def _claude_run(root: Path, session: str, create: bool) -> str | None:
    """Return the first unfinished run of a Claude session, creating it when asked.

    A session that ended gets a new generation when it is resumed; the
    generations are opaque and never store the raw session id.
    """
    for generation in range(CLAUDE_GENERATIONS):
        run = opaque('claude', session, generation)
        path = path_for(root, run)
        if not path.exists():
            if not create:
                return None
            record(root, run, 'start', platform='claude')
            return run
        if not already_finished(root, run):
            return run
    return None


def handle_claude(payload: dict, root: Path) -> dict:
    """Claude Code hooks: observation only, nothing is printed to stdout.

    Stop is not used because it can fire while background subagents still run.
    Prompts, messages, transcript paths, agent types and raw ids are never stored.
    On SubagentStop the model and effort are read from the transcript; only those two values are kept.
    """
    event = payload.get('hook_event_name')
    session = payload.get('session_id')
    if not isinstance(session, str) or not session:
        return {}
    if event == 'SessionStart':
        _claude_run(root, session, create=True)
    elif event == 'SubagentStart':
        agent = payload.get('agent_id')
        if not isinstance(agent, str) or not agent:
            return {}
        run = _claude_run(root, session, create=True)
        record(root, run, 'agent-start', agent_id=opaque(agent))
    elif event == 'SubagentStop':
        agent = payload.get('agent_id')
        if not isinstance(agent, str) or not agent:
            return {}
        # Never create a run from a stop: only agents started in this run count.
        run = _claude_run(root, session, create=False)
        if run is None:
            return {}
        native = opaque(agent)
        if any(x.get('event') == 'agent-start' and x.get('agent_id') == native
               for x in load_events(path_for(root, run))):
            model, effort = _agent_model(payload.get('agent_transcript_path'), agent, 'claude')
            record(root, run, 'agent-stop', agent_id=native, model=model, effort=effort)
    elif event == 'SessionEnd':
        run = _claude_run(root, session, create=False)
        if run is not None:
            # Every SessionEnd reason (clear, logout, resume, other, ...) ends the run.
            record(root, run, 'finish', status='success')
    return {}


def root_for_payload(payload: dict, platform: str) -> Path:
    # Native hooks may run from the IDE process directory rather than a
    # workspace directory. Prefer the caller-reported active workspace.
    if platform in ('codex', 'claude'):
        cwd=payload.get('cwd')
        if isinstance(cwd,str) and cwd and Path(cwd).is_dir():
            return Path(cwd).resolve()
    elif platform == 'antigravity':
        paths=payload.get('workspacePaths')
        if isinstance(paths,list) and len(paths)==1 and isinstance(paths[0],str):
            candidate=Path(paths[0])
            if candidate.is_dir():
                return candidate.resolve()
    # User-level hooks may execute from the IDE/global configuration folder.
    # Missing/ambiguous workspace does not authorize telemetry in process.cwd().
    return None

def main(argv=None) -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('platform',choices=['codex','antigravity','cursor','claude'])
    parser.add_argument('event',nargs='?',default='')
    parser.add_argument('--root',type=Path,default=None)
    args=parser.parse_args(argv)
    try:
        payload=json.load(sys.stdin)
        if not isinstance(payload,dict):
            return 0
        if args.platform=='cursor' and args.root is None:
            # Global Cursor hooks execute in ~/.cursor, not the workspace.
            # Only project-local installs may authorize telemetry.
            return 0
        root=args.root if args.root is not None else root_for_payload(payload,args.platform)
        if root is None:
            return 0
        if args.platform=='claude':
            # Claude prints SessionStart stdout into the model context; stay silent.
            handle_claude(payload,root)
            return 0
        result=(handle_codex(payload,root) if args.platform=='codex' else
                handle_cursor(payload,root,args.event) if args.platform=='cursor' else
                handle_antigravity(payload,root,args.event))
        if result:
            print(json.dumps(result,separators=(',',':')))
    except Exception as exc:  # Hooks must exit 0 for every input; the name is the only detail logged.
        # Hooks should never block user work. No stdin/prompt content in logs.
        print(f'auto-orchestrator hook warning: {type(exc).__name__}',file=sys.stderr)
    return 0

if __name__=='__main__':
    raise SystemExit(main())
