#!/usr/bin/env python3
"""Safe per-user installation for Codex, OpenCode V1/V2, Antigravity IDE/CLI."""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import sys
import os
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
try:
    from tools.hook_integration import HookIntegrationError, merge as merge_hooks, remove as remove_hooks, parse_hooks, pretty
    from tools import model_registry, model_setup
except ModuleNotFoundError:
    from hook_integration import HookIntegrationError, merge as merge_hooks, remove as remove_hooks, parse_hooks, pretty
    import model_registry, model_setup  # type: ignore

# Codex [agents] block this installer renders. Any model id (optional effort)
# matches, so a changed registry choice re-renders our own block in place.
_CODEX_MANAGED_RE=re.compile(
    r'\[agents\]\nenabled = true\nmax_concurrent_threads_per_session = 3\n'
    r'(?:default_subagent_model = "[^"\n]*"\n'
    r'(?:default_subagent_reasoning_effort = "[^"\n]*"\n)?)?')
LUNA_ALIAS_SET='codex.subagent=gpt-6-luna:max'

ROOT = Path(__file__).resolve().parents[1]
BEGIN = '<!-- auto-orchestrator:begin -->'
END = '<!-- auto-orchestrator:end -->'
GUIDANCE = """<!-- auto-orchestrator:begin -->
**Ask first.** Before you write code or start a Worker, read the code and docs and check whether the request leaves an important point open: two reasonable readings that would give a different behaviour, data format, security, cost or public interface. If it does, do not choose yourself and do not build several variants. Show a short plan, ask the user ONE question with 2-4 options, the recommended one first, and stop until they answer; then ask the next one. This also holds for small jobs, for work you do yourself and for non-interactive runs (return the question and stop). Save each answer as an accepted decision in `.vault/`. If nothing important is open, do not ask.

For non-trivial coding tasks consult the installed auto-orchestrator skill and use its two-role workflow: the Lead (orchestrator) reads the project Markdown, explores and splits the job; each Worker (subagent) does ONE task with its related Markdown files, acceptance criteria, tests and one E2E scenario, and ends with `E2E: passed`, `E2E: failed - <reason>` or `E2E: not run - <reason>`. No separate reviewer or explorer agents by default. Run Workers in parallel only on disjoint files (max three). Protect shared files and verify integrated results. Trivial tasks use one agent. Never invent model execution, tests, or human time savings.
<!-- auto-orchestrator:end -->"""
MANIFEST = 'auto-orchestrator-global-manifest.json'
V71_MODULES = ('project_registry.py', 'event_stream.py', 'event_model.py',
               'office_model.py', 'capabilities.py', 'telemetry.py',
               'project_planner.py', 'executor.py')
V73_MODULES = ('teamwork.py', 'teamwork_planner.py', 'managed_exec.py',
               'teamwork_runner.py', 'teamwork_benchmark.py',
               'teamwork_cli.py', 'teamwork_chat.py', 'scheduler.py', 'run_owner.py',
               'repo_profile.py', 'project_identity.py', 'project_memory.py',
               'repo_facts.py', 'grill_me.py', 'universal_teamwork.py')
V761_MODULES = ('requirements_contract.py', 'assumption_guard.py',
                'git_memory_hook.py')
V77_MODULES = ('completion_engine.py', 'context_selector.py',
               'grill_llm.py', 'grill_benchmark.py')
V78_MODULES = ('ide_handoff.py',)
V80_MODULES = ('native_dispatch.py', 'verification_receipt.py',
               'test_evidence.py', 'question_quality.py')

class InstallError(ValueError):
    pass

def guard_path(home:Path, path:Path)->None:
    """Refuse symlink traversal or mutations outside the requested home."""
    home=home.resolve()
    try:
        parts=path.relative_to(home).parts
    except ValueError as exc:
        raise InstallError('Managed path escapes home: '+str(path)) from exc
    current=home
    for part in parts:
        current=current/part
        if current.is_symlink():
            raise InstallError('Symlink in managed path: '+str(current))
    if not path.resolve(strict=False).is_relative_to(home):
        raise InstallError('Managed path resolves outside home: '+str(path))

def shell_arg(value:Path)->str:
    value=str(value)
    return subprocess.list2cmdline([value]) if os.name=='nt' else shlex.quote(value)

def sha(data:bytes)->str:
    return hashlib.sha256(data).hexdigest()

def _global_managed_roots(home:Path,platforms:set[str])->tuple[Path,...]:
    roots=[]
    if 'codex' in platforms: roots.append(home/'.codex')
    if 'opencode' in platforms: roots.append(home/'.config/opencode')
    if 'antigravity' in platforms: roots.extend((home/'.gemini/config',home/'.gemini/antigravity-cli'))
    if 'cursor' in platforms: roots.append(home/'.cursor')
    return tuple(root.resolve() for root in roots)

def _prunable_global(path:Path,roots:tuple[Path,...])->bool:
    """Only integration files are pruned; user config/hooks and AGENTS stay."""
    resolved=path.resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        return False
    if resolved.name in ('config.toml','hooks.json','AGENTS.md'):
        return False
    parts=resolved.as_posix()
    return any(marker in parts for marker in (
        '/auto-orchestrator/', '/skills/', '/commands/', '/agents/', '/plugins/'))


def _codex_agents_text(entry)->str:
    lines=['[agents]','enabled = true','max_concurrent_threads_per_session = 3']
    if entry is not None:
        lines.append('default_subagent_model = '+json.dumps(entry['model'],ensure_ascii=False))
        if entry.get('effort'):
            lines.append('default_subagent_reasoning_effort = '+json.dumps(entry['effort'],ensure_ascii=False))
    return '\n'.join(lines)+'\n'

def _subagent_lines_present(text:str,entry)->bool:
    """True only when the parsed [agents] table sets the wanted values.

    A text search would also accept a commented-out line, so parse the TOML.
    """
    try:
        parsed=tomllib.loads(text)
    except (tomllib.TOMLDecodeError, UnicodeError) as exc:
        raise InstallError('Existing Codex config.toml is invalid; refusing unsafe assumptions') from exc
    agents=parsed.get('agents',{})
    if not isinstance(agents,dict):
        raise InstallError('Codex [agents] configuration must be a table')
    if agents.get('default_subagent_model')!=entry['model']:
        return False
    if entry.get('effort') and agents.get('default_subagent_reasoning_effort')!=entry['effort']:
        return False
    return True

def skill_files()->dict[str,bytes]:
    root=ROOT/'.agents/skills/auto-orchestrator'
    return {p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.is_symlink() and not p.parent.is_symlink()}

def web_research_skill_files()->dict[str,bytes]:
    root=ROOT/'.agents/skills/web-research'
    return {p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.is_symlink() and not p.parent.is_symlink()}

def web_research_skill_modes()->dict[str,int]:
    root=ROOT/'.agents/skills/web-research'
    return {p.relative_to(root).as_posix():p.stat().st_mode & 0o777
            for p in root.rglob('*')
            if p.is_file() and not p.is_symlink() and not p.parent.is_symlink()
            and p.stat().st_mode & 0o111}

def web_research_global_roots(home:Path,platforms:set[str])->tuple[Path,...]:
    roots=[]
    if 'codex' in platforms: roots.append(home/'.codex/skills/web-research')
    if 'opencode' in platforms: roots.append(home/'.config/opencode/skills/web-research')
    if 'antigravity' in platforms:
        roots.extend((home/'.gemini/config/skills/web-research',
                      home/'.gemini/antigravity-cli/skills/web-research'))
    if 'cursor' in platforms: roots.append(home/'.cursor/skills/web-research')
    return tuple(roots)

def _under_any(path,roots)->bool:
    """Plain path test: is this path inside one of the roots? No symlink lookups."""
    return any(Path(path).is_relative_to(root) for root in roots)

def web_research_skips(home:Path,platforms:set[str],old_files:dict)->list[tuple[Path,str]]:
    """Web-research roots that keep the user's own copy. Returns (root, note text).

    Rule A: the root is a symlink to a folder with SKILL.md, so the user linked
    their own skill. Writing through the link would change their files.
    Rule B: the shared ~/.agents copy exists. Codex, OpenCode, Cursor and the
    Antigravity CLI already read it, so our copy would show the skill twice.
    Roots that we installed before keep being updated, and the Antigravity IDE
    folder is not covered by rule B because the IDE only reads its own folder.
    """
    shared=home/'.agents/skills/web-research'
    shared_exists=(shared/'SKILL.md').is_file()
    ide_root=home/'.gemini/config/skills/web-research'
    result=[]
    for root in web_research_global_roots(home,platforms):
        if root.is_symlink() and (root/'SKILL.md').is_file():
            result.append((root,str(root)))
        elif shared_exists and root!=ide_root and not any(Path(name).is_relative_to(root) for name in old_files):
            result.append((root,str(shared)+' (for '+str(root)+')'))
    return result

def grill_skill_files()->dict[str,bytes]:
    root=ROOT/'.agents/skills/grill-me'
    return {p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.is_symlink()}

def ao_grill_skill_files()->dict[str,bytes]:
    root=ROOT/'.agents/skills/ao-grill-me'
    return {p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.is_symlink()}

def teamwork_skill_files()->dict[str,bytes]:
    """The shared, platform-neutral teamwork skill (same bytes for every IDE, ADR-0008)."""
    return {'SKILL.md':(ROOT/'.agents/skills/teamwork/SKILL.md').read_bytes()}


def dashboard_files()->dict[str,bytes]:
    """Read the read-only dashboard runtime and its static assets."""
    tools=ROOT/'tools'
    assets=tools/'dashboard_assets'
    result={'dashboard.py':(tools/'dashboard.py').read_bytes()}
    for source in sorted(assets.rglob('*')):
        if source.is_file() and not source.is_symlink():
            result['dashboard_assets/'+source.relative_to(assets).as_posix()]=source.read_bytes()
    return result

def models_skill_files()->dict[str,bytes]:
    root=ROOT/'.agents/skills/models'
    return {p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.is_symlink()}

def installed_map(home:Path,platforms:set[str],opencode_version:str,codex_model:str,subagent=None)->dict[Path,bytes]:
    files={}
    skills=skill_files()
    def skills_at(base):
        for path,content in skills.items(): files[base/path]=content
    web_research=web_research_skill_files()
    def web_research_at(base):
        for path,content in web_research.items(): files[base/path]=content
    dashboard=dashboard_files()
    def dashboard_at(base):
        for path,content in dashboard.items(): files[base/path]=content
    if 'codex' in platforms:
        codex=home/'.codex'
        skills_at(codex/'skills/auto-orchestrator')
        web_research_at(codex/'skills/web-research')
        for path,content in grill_skill_files().items():
            files[codex/'skills/grill-me'/path]=content
        for path,content in teamwork_skill_files().items():
            files[codex/'skills/teamwork'/path]=content
        for path,content in models_skill_files().items():
            files[codex/'skills/models'/path]=content
        for source in (ROOT/'.codex/agents').glob('*.toml'):
            files[codex/'agents'/source.name]=source.read_bytes()
        # Global runtime adapters. Existing hook files belong to the user and are left untouched.
        bridge=codex/'auto-orchestrator/tools/hook_bridge.py'
        files[bridge]=(ROOT/'tools/hook_bridge.py').read_bytes()
        files[codex/'auto-orchestrator/tools/perf.py']=(ROOT/'tools/perf.py').read_bytes()
        for name in ('supervisor.py','router.py','router_eval.py','worktree.py','benchmark.py','quality_gate.py','review_gate.py'):
            files[codex/'auto-orchestrator/tools'/name]=(ROOT/'tools'/name).read_bytes()
        dashboard_at(codex/'auto-orchestrator/tools')
        for name in V71_MODULES + V73_MODULES + V761_MODULES + V77_MODULES + V78_MODULES + V80_MODULES:
            source=ROOT/'tools'/name
            if source.is_file():
                files[codex/'auto-orchestrator/tools'/name]=source.read_bytes()
        hooks_path=codex/'hooks.json'
        if not hooks_path.exists():
            hooks=json.loads((ROOT/'.codex/hooks.json').read_text(encoding='utf-8'))
            for group in hooks['hooks'].values():
                for item in group:
                    for h in item.get('hooks',[]):
                        h['command']=h['command'].replace('python tools/hook_bridge.py',shell_arg(Path(sys.executable))+' '+shell_arg(bridge))
            files[hooks_path]=(json.dumps(hooks,indent=2)+'\n').encode('utf-8')
        config=codex/'config.toml'
        rendered=codex_model=='registry'
        desired=_codex_agents_text(subagent if rendered else None).encode()
        if not config.exists():
            files[config]=desired
        elif rendered and config.read_text(encoding='utf-8')==desired.decode('utf-8'):
            # Already our block once line ends are normalised (CRLF on Windows):
            # keep the bytes on disk, so nothing is rewritten and the checksum is the real one.
            files[config]=config.read_bytes()
        elif rendered and _CODEX_MANAGED_RE.fullmatch(config.read_text(encoding='utf-8')):
            files[config]=desired
        elif rendered and subagent is not None:
            if not _subagent_lines_present(config.read_text(encoding='utf-8'),subagent):
                # The message gives the exact lines, so an AI agent can ask the user with them.
                effort=subagent.get('effort')
                lines='default_subagent_model = "'+subagent['model']+'"'
                if effort:
                    lines+='; default_subagent_reasoning_effort = "'+effort+'"'
                raise InstallError('Existing Codex config requires manual subagent settings for '+subagent['model']+'; refusing overwrite. Add these lines to the [agents] table of '+str(config)+' and keep your other settings, then run again: '+lines+' . Or use --codex-model inherit to leave the file as it is. Nothing changed.')
    if 'opencode' in platforms:
        oc=home/'.config/opencode'
        skills_at(oc/'skills/auto-orchestrator')
        web_research_at(oc/'skills/web-research')
        for path,content in grill_skill_files().items():
            files[oc/'skills/grill-me'/path]=content
        for source in (ROOT/'.opencode/agents').glob('*.md'):
            content=source.read_text(encoding='utf-8')
            if opencode_version=='v2':
                content=content.replace('permission:\n  edit: deny','permissions:\n  - action: edit\n    resource: "*"\n    effect: deny')
            files[oc/'agents'/source.name]=content.encode()
        commands = ROOT/'.opencode/commands'
        if commands.is_dir():
            for source in commands.glob('*.md'):
                files[oc/'commands'/source.name]=source.read_bytes()
        for path,content in teamwork_skill_files().items():
            files[oc/'skills/teamwork'/path]=content
        for path,content in models_skill_files().items():
            files[oc/'skills/models'/path]=content
        plugin=ROOT/('adapters/opencode-v2/auto_orchestrator.js' if opencode_version=='v2' else 'adapters/opencode-v1/auto_orchestrator.js')
        files[oc/'plugins/auto_orchestrator.js']=plugin.read_bytes()
        files[oc/'auto-orchestrator/tools/perf.py']=(ROOT/'tools/perf.py').read_bytes()
        for name in ('supervisor.py','router.py','router_eval.py','worktree.py','benchmark.py','quality_gate.py','review_gate.py'):
            files[oc/'auto-orchestrator/tools'/name]=(ROOT/'tools'/name).read_bytes()
        dashboard_at(oc/'auto-orchestrator/tools')
        for name in V71_MODULES + V73_MODULES + V761_MODULES + V77_MODULES + V78_MODULES + V80_MODULES:
            source=ROOT/'tools'/name
            if source.is_file():
                files[oc/'auto-orchestrator/tools'/name]=source.read_bytes()
    if 'antigravity' in platforms:
        gemini=home/'.gemini'
        skills_at(gemini/'config/skills/auto-orchestrator')
        web_research_at(gemini/'config/skills/web-research')
        web_research_at(gemini/'antigravity-cli/skills/web-research')
        # Native /grill-me and /teamwork-preview stay authoritative. Our
        # non-native interview is installed under a distinct name so it cannot
        # shadow the native command.
        for path,content in ao_grill_skill_files().items():
            files[gemini/'config/skills/ao-grill-me'/path]=content
            files[gemini/'antigravity-cli/skills/ao-grill-me'/path]=content
        skills_at(gemini/'antigravity-cli/skills/auto-orchestrator')
        for source in (ROOT/'.agents/agents').glob('*.md'):
            files[gemini/'config/agents'/source.stem/'agent.md']=source.read_bytes()
        bridge=gemini/'config/auto-orchestrator/tools/hook_bridge.py'
        files[bridge]=(ROOT/'tools/hook_bridge.py').read_bytes()
        files[gemini/'config/auto-orchestrator/tools/perf.py']=(ROOT/'tools/perf.py').read_bytes()
        for name in ('supervisor.py','router.py','router_eval.py','worktree.py','benchmark.py','quality_gate.py','review_gate.py'):
            files[gemini/'config/auto-orchestrator/tools'/name]=(ROOT/'tools'/name).read_bytes()
        dashboard_at(gemini/'config/auto-orchestrator/tools')
        for name in V71_MODULES + V73_MODULES + V761_MODULES + V77_MODULES + V78_MODULES + V80_MODULES:
            source=ROOT/'tools'/name
            if source.is_file():
                files[gemini/'config/auto-orchestrator/tools'/name]=source.read_bytes()
        hooks_path=gemini/'config/hooks.json'
        if not hooks_path.exists():
            hooks=json.loads((ROOT/'.agents/hooks.json').read_text(encoding='utf-8'))
            for group in hooks.values():
                for entries in group.values():
                    if not isinstance(entries,list): continue
                    for h in entries:
                        if isinstance(h,dict) and isinstance(h.get('command'),str):
                            h['command']=h['command'].replace('python tools/hook_bridge.py',shell_arg(Path(sys.executable))+' '+shell_arg(bridge))
            files[hooks_path]=(json.dumps(hooks,indent=2)+'\n').encode('utf-8')
        files[gemini/'config/rules/auto-orchestrator.md']=('# Auto-Orchestrator\n'+GUIDANCE.replace(BEGIN,'').replace(END,'').strip()+'\n').encode()
    if 'cursor' in platforms:
        # Cursor user-level hooks execute under ~/.cursor and their stdin
        # does not attest the workspace. Never enable global telemetry hooks.
        cursor=home/'.cursor'
        skills_at(cursor/'skills/auto-orchestrator')
        web_research_at(cursor/'skills/web-research')
        for path,content in grill_skill_files().items():
            files[cursor/'skills/grill-me'/path]=content
        for path,content in teamwork_skill_files().items():
            files[cursor/'skills/teamwork'/path]=content
        for source in (ROOT/'.cursor/agents').glob('*.md'):
            files[cursor/'agents'/source.name]=source.read_bytes()
        for name in ('supervisor.py','router.py','router_eval.py','worktree.py','quality_gate.py','review_gate.py','perf.py','hook_bridge.py'):
            files[cursor/'auto-orchestrator/tools'/name]=(ROOT/'tools'/name).read_bytes()
        dashboard_at(cursor/'auto-orchestrator/tools')
        for name in V71_MODULES + V73_MODULES + V761_MODULES + V77_MODULES + V78_MODULES + V80_MODULES:
            source=ROOT/'tools'/name
            if source.is_file():
                files[cursor/'auto-orchestrator/tools'/name]=source.read_bytes()
    return files

def native_hook_fragment(home: Path, platform: str) -> dict:
    if platform == 'codex':
        source=ROOT/'.codex/hooks.json'
        bridge=home/'.codex/auto-orchestrator/tools/hook_bridge.py'
        data=json.loads(source.read_text(encoding='utf-8'))
        for groups in data['hooks'].values():
            for group in groups:
                for handler in group.get('hooks',[]):
                    handler['command']=handler['command'].replace(
                        'python tools/hook_bridge.py',
                        shell_arg(Path(sys.executable))+' '+shell_arg(bridge))
        return {'hooks':data['hooks']}
    if platform == 'antigravity':
        source=ROOT/'.agents/hooks.json'
        bridge=home/'.gemini/config/auto-orchestrator/tools/hook_bridge.py'
        data=json.loads(source.read_text(encoding='utf-8'))
        for handlers in data['auto-orchestrator'].values():
            for handler in handlers:
                handler['command']=handler['command'].replace(
                    'python tools/hook_bridge.py',
                    shell_arg(Path(sys.executable))+' '+shell_arg(bridge))
        return data
    raise InstallError('Unknown native hook platform')

def global_guidance_paths(home:Path,platforms:set[str])->list[Path]:
    result=[]
    if 'codex' in platforms: result.append(home/'.codex/AGENTS.md')
    if 'opencode' in platforms: result.append(home/'.config/opencode/AGENTS.md')
    return result

def with_guidance(content:str,remove:bool=False)->str:
    if content.count(BEGIN)!=content.count(END) or content.count(BEGIN)>1:
        raise InstallError('Unbalanced AGENTS markers')
    if BEGIN in content:
        a=content.index(BEGIN)
        b=content.index(END)+len(END)
        return content[:a]+('' if remove else GUIDANCE)+content[b:]
    return content if remove else content.rstrip()+'\n\n'+GUIDANCE+'\n'

def execute(home:Path,platforms:set[str],opencode_version:str='v2',codex_model:str='registry',
            dry_run:bool=False,uninstall:bool=False,models_set=())->list[str]:
    home=home.resolve()
    manifest_path=home/'.auto-orchestrator'/MANIFEST
    guard_path(home,manifest_path)
    old=json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {'files':{},'guidance':[]}
    old_files=old.get('files',{})
    raw_created=old.get('created')
    if raw_created is None:
        # Older manifests had no ownership field; retain their existing cleanup
        # behavior while new manifests preserve identical pre-existing files.
        old_created=set(old_files)
    elif isinstance(raw_created,list) and all(isinstance(item,str) for item in raw_created):
        old_created=set(raw_created)
    else:
        raise InstallError('Invalid global file ownership manifest')
    notes=[]
    old_hook_injections=old.get('hook_injections',{})
    if not isinstance(old_hook_injections,dict):
        raise InstallError('Invalid saved hook integration metadata')
    if uninstall:
        for name in list(old_files)+old.get('guidance',[]):
            guard_path(home,Path(name))
        hook_removals=[]
        for name,entry in old_hook_injections.items():
            path=Path(name)
            guard_path(home,path)
            if not path.is_file():
                notes.append('hook file missing, nothing to remove: '+str(path))
                continue
            if not isinstance(entry,dict) or entry.get('platform') not in ('codex','antigravity'):
                raise InstallError('Invalid hook integration manifest entry')
            current=parse_hooks(path.read_text(encoding='utf-8'))
            new,changed,modified=remove_hooks(current,entry['fragment'],entry['platform'])
            if changed:
                hook_removals.append((path,pretty(new)))
            if modified:
                notes.append('preserved user-modified hook entry: '+str(path))
        remove_files=[]
        for name,checksum in old_files.items():
            path=Path(name)
            if name not in old_created:
                if path.exists(): notes.append('preserved pre-existing file: '+str(path))
                continue
            if path.is_file() and sha(path.read_bytes())==checksum:
                remove_files.append(path)
            elif path.exists():
                notes.append('preserved modified file: '+str(path))
        edits=[]
        for name in old.get('guidance',[]):
            path=Path(name)
            if path.is_file(): edits.append((path,with_guidance(path.read_text(encoding='utf-8'),True)))
        if not dry_run:
            for path in remove_files:path.unlink()
            for path,data in edits:path.write_text(data,encoding='utf-8')
            for path,data in hook_removals:path.write_text(data,encoding='utf-8')
            if manifest_path.exists():manifest_path.unlink()
        return notes+['removed '+str(len(remove_files))+' managed files (dry-run='+str(dry_run)+')']
    if not platforms: raise InstallError('Choose a platform')
    # Global model choices: validated before any write. The deprecated luna-max
    # alias maps to codex.subagent=gpt-6-luna:max in the global models.toml.
    sets=list(models_set or [])
    if codex_model=='luna-max':
        sets.append(LUNA_ALIAS_SET)
        codex_model='registry'
    models_path=model_registry.global_config_path(home)
    pending=None
    if sets:
        try:
            pending,warnings=model_setup.plan_noninteractive(models_path,sets,[])
        except model_registry.ModelConfigError as exc:
            raise InstallError(f'models: {exc}; nothing changed.') from exc
        notes.extend('warning: '+w for w in warnings)
    try:
        subagent=(pending or {}).get('codex',{}).get('subagent') if pending is not None else None
        if subagent is None and codex_model=='registry':
            subagent=model_registry.load_config(home=home).get('codex',{}).get('subagent')
    except model_registry.ModelConfigError as exc:
        raise InstallError(str(exc)) from exc
    files=installed_map(home,platforms,opencode_version,codex_model,subagent)
    # Skipped roots get no writes, no mode changes and no manifest entries.
    skips=web_research_skips(home,platforms,old_files)
    skipped_roots=[root for root,_ in skips]
    notes.extend('skipped web-research, using your own copy: '+text for _,text in skips)
    files={path:content for path,content in files.items() if not _under_any(path,skipped_roots)}
    skill_modes=web_research_skill_modes()
    executable_modes={base/relative:mode
                      for base in web_research_global_roots(home,platforms)
                      for relative,mode in skill_modes.items()}
    # Existing Codex configuration is never silently overwritten; detect
    # settings that could prevent native hooks or desired subagent behavior.
    if 'codex' in platforms:
        cfg=home/'.codex/config.toml'
        if cfg.is_file() and cfg not in files:
            try:
                parsed=tomllib.loads(cfg.read_text(encoding='utf-8'))
            except (tomllib.TOMLDecodeError, UnicodeError) as exc:
                raise InstallError('Existing Codex config.toml is invalid; refusing unsafe assumptions') from exc
            agent_settings=parsed.get('agents',{})
            if not isinstance(agent_settings,dict):
                raise InstallError('Codex [agents] configuration must be a table')
            if agent_settings.get('enabled') is False or parsed.get('features',{}).get('multi_agent') is False:
                notes.append('WARNING Codex multi-agent explicitly disabled in existing config.toml')
            if parsed.get('features',{}).get('hooks') is False:
                notes.append('WARNING Codex hooks explicitly disabled in existing config.toml')
            if agent_settings.get('max_concurrent_threads_per_session') != 3:
                notes.append('WARNING existing Codex config does not guarantee a 3-thread subagent limit')
            current_model=agent_settings.get('default_subagent_model')
            if codex_model=='inherit' and current_model:
                notes.append('WARNING existing Codex config overrides inherited subagent model: '+str(current_model))
    guides=global_guidance_paths(home,platforms)
    for path in [*files,*guides]:
        guard_path(home,path)
    # Existing user-owned hook files are extended in place, never managed as
    # complete files; uninstall removes only the exact entries we injected.
    hook_edits=[]
    hook_injections=dict(old_hook_injections)
    for platform,relative in (('codex','.codex/hooks.json'),('antigravity','.gemini/config/hooks.json')):
        if platform not in platforms:
            continue
        p=home/relative
        guard_path(home,p)
        if not p.is_file() or p in files or str(p) in old_files:
            continue
        existing=parse_hooks(p.read_text(encoding='utf-8'))
        stored=hook_injections.get(str(p))
        fragment=stored['fragment'] if stored else native_hook_fragment(home,platform)
        try:
            merged,changed=merge_hooks(existing,fragment,platform)
        except HookIntegrationError as exc:
            raise InstallError(str(exc)) from exc
        if changed:
            hook_edits.append((p,pretty(merged)))
            notes.append('integrated native hooks: '+str(p))
        if changed or stored:
            hook_injections[str(p)]={'platform':platform,'fragment':fragment}
    # Preflight everything before changing files.
    for path,content in files.items():
        if path.is_file() and path.read_bytes()!=content and old_files.get(str(path))!=sha(path.read_bytes()):
            raise InstallError('Existing unmanaged/modified file: '+str(path))
        if path.exists() and not path.is_file():raise InstallError('Non-file collision: '+str(path))
    roots=_global_managed_roots(home,platforms)
    obsolete=[]
    for name,checksum in old_files.items():
        path=Path(name)
        # Never prune through a skipped link: it would reach the user's own files.
        if name not in old_created or path in files or not path.is_file() or _under_any(name,skipped_roots):
            continue
        if not _prunable_global(path,roots):
            continue
        if sha(path.read_bytes())==checksum:
            obsolete.append(path)
    edits=[]
    for path in guides:
        before=path.read_text(encoding='utf-8') if path.exists() else ''
        edits.append((path,with_guidance(before)))
    new_files=dict(old_files)
    new_created=set(old_created)
    # Old entries under a skipped root now belong to the user; forget them so
    # a later uninstall does not walk through the link.
    new_files={name:checksum for name,checksum in new_files.items() if not _under_any(name,skipped_roots)}
    new_created={name for name in new_created if not _under_any(name,skipped_roots)}
    for path,content in files.items():
        name=str(path)
        new_files[name]=sha(content)
        if path.is_file():
            if name not in old_created: new_created.discard(name)
        else:
            new_created.add(name)
    for path in obsolete:
        new_files.pop(str(path),None)
        new_created.discard(str(path))
    new_guidance=sorted(set(old.get('guidance',[]))|{str(path) for path in guides})
    if pending is not None and not dry_run:
        model_registry.write_scope(models_path,pending)
    if not dry_run:
        for path,content in files.items():
            path.parent.mkdir(parents=True,exist_ok=True)
            existed=path.is_file()
            managed_before=existed and old_files.get(str(path))==sha(path.read_bytes())
            if existed and path.read_bytes()!=content:
                shutil.copy2(path,path.with_name(path.name+'.bak'))
            path.write_bytes(content)
            mode=executable_modes.get(path)
            if mode is not None and (not existed or managed_before):
                path.chmod(mode)
        for path in obsolete:
            path.unlink()
            notes.append('pruned obsolete managed integration: '+str(path))
        for path,content in edits:
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text(content,encoding='utf-8')
        for path,content in hook_edits:
            path.write_text(content,encoding='utf-8')
        manifest_path.parent.mkdir(parents=True,exist_ok=True)
        manifest_path.write_text(json.dumps({'files':new_files,'created':sorted(new_created),
                                             'guidance':new_guidance,'hook_injections':hook_injections},indent=2),encoding='utf-8')
    return notes+[('would install' if dry_run else 'installed')+' '+str(len(files))+' files',
            'Restart IDE and trust hooks; native subagent/model execution still requires manual testing.']

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home',type=Path,default=Path.home())
    parser.add_argument('--platform',choices=['all','codex','opencode','antigravity','cursor'],default='all')
    parser.add_argument('--opencode-version',choices=['v1','v2'],default='v2')
    parser.add_argument('--codex-model',choices=['registry','inherit','luna-max'],default='registry',help='registry (default): subagent model from the global models.toml; inherit: no subagent model; luna-max: deprecated alias for codex.subagent=gpt-6-luna:max')
    parser.add_argument('--models-set',action='append',default=[],metavar='PLATFORM.ROLE=MODEL[:EFFORT]',help='set a model in the global models.toml before rendering (repeatable; validated against the CLI model list)')
    parser.add_argument('--skip-models',action='store_true',help='do not run the model setup wizard after install')
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--uninstall',action='store_true')
    args=parser.parse_args(argv)
    platforms={'codex','opencode','antigravity','cursor'} if args.platform=='all' else {args.platform}
    home=args.home.resolve()
    try:
        print('\n'.join(execute(home,platforms,args.opencode_version,args.codex_model,args.dry_run,args.uninstall,args.models_set)))
        if not args.dry_run and not args.uninstall and not args.skip_models and _stdin_is_tty():
            changed=model_setup.interactive_setup(home=home,scope='global',platforms=None)
            if changed and 'codex' in platforms:
                effective='registry' if args.codex_model=='luna-max' else args.codex_model
                print('\n'.join(execute(home,platforms,args.opencode_version,effective)))
    except (InstallError,HookIntegrationError,OSError,ValueError,model_registry.ModelConfigError) as exc:
        print('INSTALL ERROR: '+str(exc),file=sys.stderr)
        return 1
    return 0

def _stdin_is_tty()->bool:
    stream=sys.stdin
    return stream is not None and bool(getattr(stream,'isatty',lambda:False)())

if __name__=='__main__':raise SystemExit(main())
