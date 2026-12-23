#!/usr/bin/env python3
"""Install Auto-Orchestrator V2 to an existing project safely (stdlib only)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
import re

try:
    from tools import claude_hooks
    from tools import model_registry
    from tools import model_setup
    from tools import vault as vault_module
except ImportError:  # run as ``python tools/install.py``: tools/ is sys.path[0]
    import claude_hooks  # type: ignore
    import model_registry  # type: ignore
    import model_setup  # type: ignore
    import vault as vault_module  # type: ignore

ROOT = Path(__file__).resolve().parents[1]
START = '<!-- auto-orchestrator:begin -->'
END = '<!-- auto-orchestrator:end -->'
GUIDANCE = '''<!-- auto-orchestrator:begin -->
## Auto-Orchestrator (installed)
**Ask first.** Before you write code or start a Worker, read the code and docs and check whether the request leaves an important point open: two reasonable readings that would give a different behaviour, data format, security, cost or public interface. If it does, do not choose yourself and do not build several variants. Show a short plan, ask the user ONE question with 2-4 options, the recommended one first, and stop until they answer; then ask the next one. This also holds for small jobs, for work you do yourself and for non-interactive runs (return the question and stop). Save each answer as an accepted decision in `.vault/`. If nothing important is open, do not ask.

For non-trivial development tasks, consult `.agents/skills/auto-orchestrator/SKILL.md` and follow its two-role workflow. The Lead (orchestrator) reads the project Markdown (`.vault/` decisions and tasks, relevant docs), explores the code itself and decides whether the job is small or must be split. Each Worker (subagent) gets ONE task with its related Markdown files, acceptance criteria, tests and one E2E scenario; the Worker runs the tests and the E2E scenario and ends its reply with `E2E: passed`, `E2E: failed - <reason>` or `E2E: not run - <reason>`. Workers start no agents. There is no separate reviewer or explorer by default. Run Workers in parallel only on disjoint files, at most three at a time. Follow the skill's context, file-ownership and verification rules. Do not delegate trivial work, fabricate timing data or claim unverified time savings. If subagents are unavailable, complete serially and mention the limitation. Subagents inherit the active model unless Codex-specific configuration says otherwise.
<!-- auto-orchestrator:end -->'''
# Claude Code pointer block for the project CLAUDE.md. It uses the same markers
# as AGENTS.md, so the same preserve/replace/remove logic applies to it.
CLAUDE_POINTER = '''<!-- auto-orchestrator:begin -->
## Auto-Orchestrator (installed)
For non-trivial work, follow the two-role workflow in `.claude/skills/auto-orchestrator/SKILL.md`. For code navigation, read `.claude/skills/auto-orchestrator/references/code-navigation.md`: grep for exact strings and error text, and use `python tools/code_graph.py --root . callers|impact NAME` for relationships. Ask the human for graph consent first (`consent --status`).
<!-- auto-orchestrator:end -->'''
MODEL_SETTING = {
    'inherit': '[agents]\nenabled = true\nmax_concurrent_threads_per_session = 3\n',
}
# --codex-model registry (default) renders [agents] from .auto-orchestrator/models.toml.
# No model id is hard-coded: with no codex.subagent configured it equals inherit.
# luna-max is a deprecated alias that writes codex.subagent=gpt-6-luna:max into the
# project models.toml and then renders via the registry.
CODEX_MODEL_CHOICES = ('registry', 'inherit', 'luna-max')
LUNA_ALIAS_SET = 'codex.subagent=gpt-6-luna:max'
_CODEX_MANAGED_RE = re.compile(
    r'\[agents\]\n'
    r'enabled = true\n'
    r'max_concurrent_threads_per_session = 3\n'
    r'(?:default_subagent_model = "[^"\n]*"\n'
    r'(?:default_subagent_reasoning_effort = "[^"\n]*"\n)?)?')
# Project .gitignore lines. models.toml is committable; lock and vault index
# stay ignored by the blanket `.auto-orchestrator/*` rule.
# .claude/settings.local.json holds a machine-specific Python path, so it is
# never committed (Claude Code's own local-settings convention).
IGNORE_LINES = ('.auto-orchestrator/*',
                '!.auto-orchestrator/project.json',
                '!.auto-orchestrator/models.toml',
                '.claude/settings.local.json')
MANIFEST_RELATIVE = Path('.auto-orchestrator/install-manifest.json')
MANIFEST_VERSION = 1
V761_MODULES = ('requirements_contract.py', 'assumption_guard.py',
                'git_memory_hook.py')
V77_MODULES = ('completion_engine.py', 'context_selector.py',
               'grill_llm.py', 'grill_benchmark.py')
V78_MODULES = ('ide_handoff.py',)
V80_MODULES = ('native_dispatch.py', 'verification_receipt.py',
               'test_evidence.py', 'question_quality.py')
# V8.2 model registry, setup wizard, vault and ACP-first runner.
V82_MODULES = ('model_registry.py', 'model_setup.py', 'vault.py',
               'acp_client.py', 'agent_runner.py', 'task_card.py')
CODE_NAV_MODULES = ('code_graph.py', 'graph_types.py', 'graph_python.py',
                    'graph_treesitter.py', 'graph_hook.py')
# Shared skills (.agents/skills/<name>/SKILL.md). teamwork ships to every IDE;
# the Claude Code copies are byte-identical and go under .claude/skills/.
TEAMWORK_SKILL = ROOT/'.agents/skills/teamwork/SKILL.md'
CLAUDE_SHARED_SKILLS = ('teamwork', 'grill-me', 'models')
ALL_PLATFORMS = ('codex', 'opencode', 'antigravity', 'cursor', 'claude')
# Installer-generated runtime and integration files may be upgraded in place
# only while the manifest still proves the file is ours. Everything else keeps
# the conservative opt-in rule.
MANAGED_PREFIXES = (
    'tools/',
    '.agents/skills/',
    '.claude/skills/',
    '.agents/agents/',
    '.codex/agents/',
    '.codex/skills/',
    '.cursor/agents/',
    '.opencode/agents/',
    '.opencode/commands/',
    '.opencode/skills/',
    '.gemini/',
)


def _managed_relative(relative: str) -> bool:
    return any(relative == prefix.rstrip('/') or relative.startswith(prefix)
               for prefix in MANAGED_PREFIXES)


def _prunable_for_selection(relative: str, selected: set[str]) -> bool:
    """Do not remove another platform's integration on a scoped install."""
    # The Web Research bundle is shared and always included in the source list,
    # so obsolete, unchanged files in that bundle can be pruned on any install.
    if relative.startswith('.agents/skills/web-research/'):
        return True
    owners = (
        ('.codex/', 'codex'),
        ('.opencode/', 'opencode'),
        ('.cursor/', 'cursor'),
        ('.gemini/', 'antigravity'),
        ('.claude/', 'claude'),
    )
    for prefix, platform in owners:
        if relative.startswith(prefix):
            return platform in selected
    # Shared .agents files remain for other platforms; only the selected
    # platform's integration files and common tools may be pruned.
    return relative.startswith('tools/')


class Conflict(Exception):
    pass


def guard_dest(target:Path, dest:Path)->None:
    try:
        parts=dest.relative_to(target).parts
    except ValueError as exc:
        raise Conflict('Install path is outside target: '+str(dest)) from exc
    current=target
    for part in parts:
        current=current/part
        if current.is_symlink():
            raise Conflict('Symlink in destination path: '+str(current))
    if not dest.resolve(strict=False).is_relative_to(target.resolve()):
        raise Conflict('Install path resolves outside target: '+str(dest))

def codex_model_setting(codex_model: str, root: Path, home: Path | None, pending: dict | None = None) -> str:
    """Return the [agents] text for --codex-model; registry falls back to inherit.

    ``pending`` is a not-yet-written project config (dry run or same-run
    --models-set); it takes precedence over the files on disk.
    """
    if codex_model != 'registry':
        return MODEL_SETTING[codex_model]
    try:
        entry = ((pending or {}).get('codex') or {}).get('subagent')
        if entry is None:
            config = model_registry.load_config(root=root, home=home)
            entry = config.get('codex', {}).get('subagent')
    except model_registry.ModelConfigError as exc:
        raise Conflict(str(exc)) from exc
    if entry is None:
        return MODEL_SETTING['inherit']
    lines = ['[agents]', 'enabled = true',
             'max_concurrent_threads_per_session = 3',
             f'default_subagent_model = {json.dumps(entry["model"], ensure_ascii=False)}']
    if entry.get('effort'):
        lines.append('default_subagent_reasoning_effort = '
                     + json.dumps(entry['effort'], ensure_ascii=False))
    return '\n'.join(lines) + '\n'


def is_managed_codex_config(text: str) -> bool:
    normalized = text.replace('\r\n', '\n')
    return (normalized in MODEL_SETTING.values()
            or _CODEX_MANAGED_RE.fullmatch(normalized) is not None)


def _check_user_codex_config(conf: Path, text: str, wanted_text: str) -> None:
    """Check a user-owned config.toml without changing it.

    Returns normally when the file is left as it is: no subagent entry is
    wanted (inherit, or no codex.subagent in models.toml), or the wanted
    model and effort are already in its [agents] table. Otherwise raises
    Conflict before any write, and names the lines to add.
    """
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise Conflict(f'Existing Codex config: {conf} is not valid TOML ({exc}). '
                       'Fix it, then run again; nothing changed.') from exc
    agents = parsed.get('agents', {})
    if not isinstance(agents, dict):
        raise Conflict(f'Existing Codex config: {conf} has an [agents] setting that is not a table. '
                       'Fix it, then run again; nothing changed.')
    wanted = tomllib.loads(wanted_text).get('agents', {})
    model = wanted.get('default_subagent_model')
    if model is None:
        return
    effort = wanted.get('default_subagent_reasoning_effort')
    if (agents.get('default_subagent_model') == model
            and (effort is None or agents.get('default_subagent_reasoning_effort') == effort)):
        return
    lines = [f'default_subagent_model = {json.dumps(model, ensure_ascii=False)}']
    if effort is not None:
        lines.append(f'default_subagent_reasoning_effort = {json.dumps(effort, ensure_ascii=False)}')
    raise Conflict(f'Existing Codex config: {conf} does not have the subagent settings from models.toml. '
                   'Add these lines to its [agents] table and keep your other settings, then run again: '
                   + ' ; '.join(lines) + ' . Or use --codex-model inherit to leave the file as it is. '
                   'Nothing changed.')


def shell_arg(value:Path)->str:
    value=str(value)
    return subprocess.list2cmdline([value]) if os.name=='nt' else shlex.quote(value)

def rendered(source:Path, target:Path)->str:
    content=source.read_bytes().decode('utf-8')
    if source in (ROOT/'.codex/hooks.json', ROOT/'.agents/hooks.json', ROOT/'.cursor/hooks.json'):
        command=shell_arg(Path(sys.executable))+' '+shell_arg((target/'tools/hook_bridge.py').resolve())
        content=content.replace('python tools/hook_bridge.py',json.dumps(command)[1:-1])
    return content


def write_file(dest: Path, text: str, dry_run: bool, force: bool = False,
               managed: bool = False, backup: bool = False,
               mode: int | None = None) -> str:
    existed = dest.is_file()
    if existed:
        old_bytes = dest.read_bytes()
        new_bytes = text.encode('utf-8')
        if (old_bytes == new_bytes
                or old_bytes.replace(b'\r\n', b'\n')
                == new_bytes.replace(b'\r\n', b'\n')):
            return 'unchanged'
        old = old_bytes.decode('utf-8', errors='replace')
        if not force and not managed:
            raise Conflict(f'Existing file differs: {dest}. No overwrite (use --force-generated for generated profiles).')
        if not dry_run:
            if force or backup:
                shutil.copy2(dest, dest.with_name(dest.name + '.bak'))
            dest.write_bytes(text.encode('utf-8'))
            if mode is not None:
                dest.chmod(mode)
    elif dest.exists():
        raise Conflict(f'Not a normal file: {dest}')
    elif not dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(text.encode('utf-8'))
        if mode is not None:
            dest.chmod(mode)
    return 'updated' if existed else 'created'


def patch_guidance(dest: Path, dry_run: bool, block: str = GUIDANCE) -> str:
    if dest.exists():
        old = dest.read_text(encoding='utf-8')
        if old.count(START) != old.count(END) or old.count(START) > 1:
            raise Conflict(f'Invalid managed markers in {dest}')
        if START in old:
            prefix = old[:old.index(START)]
            suffix = old[old.index(END) + len(END):]
            new = prefix + block + suffix
        else:
            new = old.rstrip() + '\n\n' + block + '\n'
    else:
        old = ''
        new = block + '\n'
    if old == new:
        return 'unchanged'
    if not dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(new, encoding='utf-8')
    return 'updated'


def patch_ignore(dest: Path, dry_run: bool) -> str:
    old = dest.read_text(encoding='utf-8') if dest.exists() else ''
    lines = old.splitlines()
    if all(line in lines for line in IGNORE_LINES):
        return 'unchanged'
    # Migrate the old blanket ignore. The small portable manifest and the
    # model choices must be committable; the rest of the local state (lock,
    # vault index, runs) stays ignored. Upgrades are idempotent: managed lines
    # are rewritten once, at the end, in their required order.
    kept = [line for line in lines
            if line.strip() != '.auto-orchestrator/' and line not in IGNORE_LINES]
    body = '\n'.join(kept).rstrip()
    new = (body + '\n' if body else '') + '\n'.join(IGNORE_LINES) + '\n'
    if not dry_run:
        dest.write_text(new, encoding='utf-8')
    return 'updated'


def remove_guidance(dest: Path, dry_run: bool) -> str:
    """Remove only the managed block, preserving all surrounding user text."""
    if not dest.is_file():
        return 'missing'
    old = dest.read_text(encoding='utf-8')
    if old.count(START) != old.count(END) or old.count(START) > 1:
        raise Conflict(f'Invalid managed markers in {dest}')
    if START not in old:
        return 'unchanged'
    prefix = old[:old.index(START)]
    suffix = old[old.index(END) + len(END):]
    new = (prefix + suffix).rstrip()
    if new:
        new += '\n'
    if not dry_run:
        dest.write_text(new, encoding='utf-8')
    return 'updated'


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _manifest_path(target: Path) -> Path:
    return target / MANIFEST_RELATIVE


def _load_manifest(target: Path) -> dict:
    path = _manifest_path(target)
    guard_dest(target, path)
    if path.is_symlink():
        raise Conflict('Install manifest must not be a symlink')
    if not path.is_file():
        return {'version': MANIFEST_VERSION, 'files': {}, 'created': [],
                'guidance': [], 'guidance_created': [], 'gitignore': {},
                'platforms': [], 'claude_hooks': {}}
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise Conflict('Install manifest is invalid; refusing unsafe uninstall') from exc
    if not isinstance(value, dict) or value.get('version') != MANIFEST_VERSION:
        raise Conflict('Unsupported install manifest; refusing unsafe uninstall')
    files = value.get('files', {})
    created = value.get('created', [])
    guidance = value.get('guidance', [])
    guidance_created = value.get('guidance_created', [])
    gitignore = value.get('gitignore', {})
    platforms = value.get('platforms', [])
    # Older manifests have no claude_hooks key; a missing key means nothing recorded.
    claude_record = value.get('claude_hooks', {})
    if (not isinstance(files, dict)
            or not all(isinstance(key, str) and isinstance(item, str)
                       for key, item in files.items())
            or not isinstance(created, list)
            or not all(isinstance(item, str) for item in created)
            or not isinstance(guidance, list)
            or not all(isinstance(item, str) for item in guidance)
            or not isinstance(guidance_created, list)
            or not all(isinstance(item, str) for item in guidance_created)
            or not isinstance(gitignore, dict)
            or (gitignore and not isinstance(gitignore.get('path'), str))
            or not isinstance(platforms, list)
            or not all(isinstance(item, str) for item in platforms)
            or not isinstance(claude_record, dict)):
        raise Conflict('Install manifest structure is invalid')
    return {'version': MANIFEST_VERSION, 'files': files,
            'created': created, 'guidance': guidance,
            'guidance_created': guidance_created, 'gitignore': gitignore,
            'platforms': platforms, 'claude_hooks': claude_record}


def _write_manifest(target: Path, value: dict, dry_run: bool) -> None:
    if dry_run:
        return
    path = _manifest_path(target)
    guard_dest(target, path)
    text = json.dumps(value, indent=2, sort_keys=True) + '\n'
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.tmp-{os.getpid()}')
    try:
        temporary.write_text(text, encoding='utf-8')
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _runtime_sources() -> list[Path]:
    sources = [ROOT/'tools/perf.py', ROOT/'tools/hook_bridge.py',
               ROOT/'tools/supervisor.py', ROOT/'tools/router.py', ROOT/'tools/router_eval.py', ROOT/'tools/worktree.py', ROOT/'tools/benchmark.py', ROOT/'tools/quality_gate.py', ROOT/'tools/review_gate.py',
               ROOT/'tools/dashboard.py', ROOT/'tools/project_registry.py',
               ROOT/'tools/event_stream.py', ROOT/'tools/event_model.py',
               ROOT/'tools/office_model.py', ROOT/'tools/capabilities.py',
               ROOT/'tools/telemetry.py', ROOT/'tools/project_planner.py',
               ROOT/'tools/executor.py', ROOT/'tools/teamwork.py',
               ROOT/'tools/teamwork_planner.py', ROOT/'tools/managed_exec.py',
               ROOT/'tools/teamwork_runner.py', ROOT/'tools/teamwork_benchmark.py',
               ROOT/'tools/teamwork_cli.py', ROOT/'tools/teamwork_chat.py',
               ROOT/'tools/scheduler.py', ROOT/'tools/run_owner.py',
               ROOT/'tools/repo_profile.py', ROOT/'tools/project_identity.py',
               ROOT/'tools/project_memory.py', ROOT/'tools/repo_facts.py',
               ROOT/'tools/grill_me.py', ROOT/'tools/universal_teamwork.py']
    # V7.6.1 modules ship when present. A partial source tree must not make a
    # previously working installer unusable. V7.8 adds the read-only IDE
    # handoff module on the same optional basis.
    sources.extend(ROOT/'tools'/name for name in V761_MODULES + V77_MODULES + V78_MODULES + V80_MODULES + V82_MODULES
                   if (ROOT/'tools'/name).is_file())
    # Code navigation (ADR-0005): the graph/grep CLI and its extractors ship to
    # every platform. references/code-navigation.md ships with the skill.
    sources.extend(ROOT/'tools'/name for name in CODE_NAV_MODULES)
    # Claude Code hook merge helpers (pure functions used by this installer).
    sources.append(ROOT/'tools/claude_hooks.py')
    return sources


def vault_plan(target: Path, dry_run: bool, central: Path | None,
               home: Path | None) -> list[tuple[str, str]]:
    """Init the Obsidian-compatible vault, sync the ledger, write MEMORY.md.

    Vault content is user-owned and versioned, so it is not recorded in the
    install manifest and uninstall never removes it.
    """
    results: list[tuple[str, str]] = []
    if dry_run:
        results.append(('.vault/', 'would-initialize'))
        results.append(('.vault/MEMORY.md', 'would-write'))
        results.append(('.vault (ledger sync)', 'would-sync'))
        if central is not None:
            link = central.expanduser() / target.name
            results.append((str(link), 'would-link'))
        return results
    vault_dir = target / '.vault'
    guard_dest(target, vault_dir)
    if vault_dir.exists() and not vault_dir.is_dir():
        raise Conflict(f'Not a directory: {vault_dir}')
    vault_module.init_vault(target)
    counts = vault_module.sync_from_ledger(target)
    vault_module.write_memory_index(target)
    results.append(('.vault/', 'initialized'))
    results.append(('.vault/MEMORY.md', 'written'))
    results.append(('.vault (ledger sync)',
                    f"synced: {counts['created']} created, "
                    f"{counts['updated']} updated, {counts['unchanged']} unchanged"))
    if central is not None:
        info = vault_module.link_central(target, central, home=home)
        results.append((info['link'], info['method']))
    return results


def _project_models_update(target: Path, sets, *, runner=None, which=None):
    """Validate --models-set / luna alias into the project models.toml (no write yet).

    Returns ``(path, data)`` or ``None`` when there is nothing to set.
    """
    if not sets:
        return None
    path = model_registry.project_config_path(target)
    try:
        data, warnings = model_setup.plan_noninteractive(path, sets, [], runner=runner, which=which)
    except model_registry.ModelConfigError as exc:
        raise Conflict(f'models: {exc}; nothing changed.') from exc
    for warning in warnings:
        print(f'warning: {warning}', file=sys.stderr)
    return path, data


def _claude_hooks_plan(target: Path) -> tuple[bool, str | None, str]:
    """Read-only: return (existed, old_text, new_text) for the Claude settings file.

    Raises Conflict before anything is written when the file cannot be merged.
    """
    dest = target / claude_hooks.SETTINGS_RELATIVE
    guard_dest(target, dest)
    if dest.exists() and not dest.is_file():
        raise Conflict(f'Not a normal file: {dest}')
    existed = dest.is_file()
    old = None
    if existed:
        try:
            old = dest.read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError) as exc:
            raise Conflict(f'Claude settings are not readable UTF-8: {dest}; nothing changed.') from exc
    try:
        new = claude_hooks.merged(old, sys.executable,
                                  str(target/'tools'/'hook_bridge.py'), str(target))
    except claude_hooks.ClaudeHooksError as exc:
        raise Conflict(f'Claude settings {dest}: {exc}; nothing changed.') from exc
    return existed, old, new


def install(target: Path, platform: str, codex_model: str, dry_run: bool, force_generated: bool, opencode_version: str = 'v2', *,
            home: Path | None = None, vault: bool = False,
            vault_central: Path | None = None, models_set=(), runner=None, which=None) -> list[tuple[str,str]]:
    if not target.is_dir():
        raise Conflict(f'Target project directory does not exist: {target}')
    if (target / 'tools' / 'install.py').resolve() == Path(__file__).resolve():
        raise Conflict('Install into a separate target project (do not self-install).')
    target = target.resolve()
    if vault_central is not None:
        vault = True
    selected = set(ALL_PLATFORMS) if platform == 'all' else {platform}
    sets = list(models_set or [])
    if codex_model == 'luna-max':
        sets.append(LUNA_ALIAS_SET)
        codex_model = 'registry'
    pending_models = _project_models_update(target, sets, runner=runner, which=which)
    codex_text = codex_model_setting(
        codex_model, target, home, pending=pending_models[1] if pending_models else None
    ) if 'codex' in selected else ''
    def destination(source: Path) -> Path:
        if source in (ROOT/'adapters/opencode-v2/auto_orchestrator.js',
                      ROOT/'adapters/opencode-v1/auto_orchestrator.js'):
            return target/'.opencode/plugins/auto_orchestrator.js'
        return target/source.relative_to(ROOT)
    sources = [ROOT/'.agents/skills/auto-orchestrator/SKILL.md', ROOT/'.agents/skills/models/SKILL.md']
    sources.extend(sorted((ROOT/'.agents/skills/auto-orchestrator/references').glob('*.md')))
    web_research = ROOT/'.agents/skills/web-research'
    sources.extend(sorted(
        p for p in web_research.rglob('*')
        if p.is_file() and not p.is_symlink() and not p.parent.is_symlink()))
    sources.append(TEAMWORK_SKILL)
    if selected & {'codex', 'opencode', 'cursor', 'claude'}:
        sources.append(ROOT/'.agents/skills/grill-me/SKILL.md')
    if 'antigravity' in selected:
        sources.append(ROOT/'.agents/skills/ao-grill-me/SKILL.md')
    sources.extend(_runtime_sources())
    sources.extend(sorted(p for p in (ROOT/'tools/dashboard_assets').rglob('*') if p.is_file()))
    if 'codex' in selected:
        sources.extend(sorted((ROOT/'.codex/agents').glob('*.toml')))
        sources.extend(sorted(p for p in (ROOT/'.codex/skills').rglob('*') if p.is_file()))
        sources.append(ROOT/'.codex/hooks.json')
    if 'opencode' in selected:
        sources.extend(sorted((ROOT/'.opencode/agents').glob('*.md')))
        commands = ROOT/'.opencode/commands'
        if commands.is_dir():
            sources.extend(sorted(commands.glob('*.md')))
        skills = ROOT/'.opencode/skills'
        if skills.is_dir():
            sources.extend(sorted(p for p in skills.rglob('*') if p.is_file()))
        sources.append(ROOT/('adapters/opencode-v2/auto_orchestrator.js' if opencode_version == 'v2' else 'adapters/opencode-v1/auto_orchestrator.js'))
    if 'antigravity' in selected:
        sources.extend(sorted((ROOT/'.agents/agents').glob('*.md')))
        sources.append(ROOT/'.agents/hooks.json')
    if 'cursor' in selected:
        sources.extend(sorted((ROOT/'.cursor/agents').glob('*.md')))
        sources.append(ROOT/'.cursor/hooks.json')

    outputs: list[tuple[Path, str]] = [
        (destination(source), rendered(source, target)) for source in sources]
    if 'claude' in selected:
        # Claude Code reads skills under .claude/skills/. Same files as the
        # shared .agents copy (SKILL.md and references), different root.
        skill_root = ROOT/'.agents/skills/auto-orchestrator'
        claude_skill = target/'.claude/skills/auto-orchestrator'
        claude_sources = [skill_root/'SKILL.md',
                          *sorted((skill_root/'references').glob('*.md'))]
        outputs.extend((claude_skill/source.relative_to(skill_root),
                        rendered(source, target)) for source in claude_sources)
        for name in CLAUDE_SHARED_SKILLS:
            shared = ROOT/'.agents/skills'/name/'SKILL.md'
            outputs.append((target/'.claude/skills'/name/'SKILL.md',
                            rendered(shared, target)))
    web_research_root = ROOT/'.agents/skills/web-research'
    executable_modes = {
        destination(source): source.stat().st_mode & 0o777
        for source in sources
        if source.is_relative_to(web_research_root)
        and source.stat().st_mode & 0o111
    }
    if 'antigravity' in selected:
        grill = ROOT/'.agents/skills/ao-grill-me/SKILL.md'
        if grill.is_file():
            outputs.append((
                target/'.gemini/antigravity-cli/skills/ao-grill-me/SKILL.md',
                grill.read_bytes().decode('utf-8')))

    manifest_path = _manifest_path(target)
    manifest = _load_manifest(target)
    old_files = manifest['files']
    old_created = set(manifest['created'])

    def managed(relative: str, dest: Path) -> bool:
        if not dest.is_file() or relative not in old_files:
            return False
        try:
            return _sha256_file(dest) == old_files[relative]
        except OSError:
            return False

    # Preflight all non-managed destinations, so no partial install on conflict.
    for dest, text in outputs:
        relative = dest.relative_to(target).as_posix()
        guard_dest(target, dest)
        if dest.exists() and not dest.is_file():
            raise Conflict(f'Not a normal file: {dest}')
        if dest.is_file() and not force_generated:
            old = dest.read_text(encoding='utf-8')
            # Line-ending differences are not user content changes.
            old_normalized = old.replace('\r\n', '\n')
            text_normalized = text.replace('\r\n', '\n')
            # Runtime modules, dashboard assets, skills, commands and agent
            # profiles may upgrade in place only when the manifest proves the
            # file is still installer-generated. User-modified files (or files
            # without a manifest entry) keep the stricter opt-in rule.
            managed_update = _managed_relative(relative) and managed(relative, dest)
            if old_normalized != text_normalized and not managed_update:
                raise Conflict(f'Existing file differs: {dest}; nothing changed.')
    conf = target/'.codex/config.toml'
    guard_dest(target,conf)
    guard_dest(target,target/'AGENTS.md')
    guard_dest(target,target/'.gitignore')
    guard_dest(target, manifest_path)
    claude_md = target/'CLAUDE.md'
    if 'claude' in selected:
        guard_dest(target, claude_md)
    if vault:
        guard_dest(target, target / '.vault')
    codex_kept = False
    if 'codex' in selected and conf.exists():
        try:
            current = conf.read_text(encoding='utf-8')
        except UnicodeDecodeError as exc:
            raise Conflict(f'Existing Codex config: {conf} is not UTF-8 text; nothing changed.') from exc
        if not is_managed_codex_config(current):
            # The user's own file is never written. It is kept when it already
            # has the wanted subagent settings (or none are wanted).
            _check_user_codex_config(conf, current, codex_text)
            codex_kept = True
    # Check AGENTS marker structure before mutations.
    g = target/'AGENTS.md'
    if g.exists():
        s=g.read_text(encoding='utf-8')
        if s.count(START)!=s.count(END) or s.count(START)>1:
            raise Conflict(f'Invalid markers in {g}; nothing changed.')
    if 'claude' in selected and claude_md.exists():
        if not claude_md.is_file():
            raise Conflict(f'Not a normal file: {claude_md}')
        s=claude_md.read_text(encoding='utf-8')
        if s.count(START)!=s.count(END) or s.count(START)>1:
            raise Conflict(f'Invalid markers in {claude_md}; nothing changed.')

    hooks_plan = _claude_hooks_plan(target) if 'claude' in selected else None
    if pending_models and not dry_run:
        model_registry.write_scope(pending_models[0], pending_models[1])
    results=[]
    records: dict[str, dict] = {}
    new_relatives = {dest.relative_to(target).as_posix() for dest, _ in outputs}
    if 'codex' in selected:
        new_relatives.add('.codex/config.toml')
    # Obsolete managed integration files can be pruned only when they are
    # still byte-identical to the manifest. Modified files stay on disk and in
    # the manifest so an uninstall can preserve or report them.
    obsolete: list[str] = []
    for relative, checksum in old_files.items():
        if relative in new_relatives or not _managed_relative(relative):
            continue
        if not _prunable_for_selection(relative, selected):
            continue
        dest = target / relative
        guard_dest(target, dest)
        if relative in old_created and dest.is_file() and _sha256_file(dest) == checksum:
            obsolete.append(relative)
    for dest, text in outputs:
        relative = dest.relative_to(target).as_posix()
        existed = dest.is_file()
        managed_update = _managed_relative(relative) and managed(relative, dest)
        state = write_file(dest, text, dry_run, force_generated,
                           managed_update, backup=managed_update,
                           mode=executable_modes.get(dest))
        results.append((relative, state))
        records[relative] = {
            'sha256': _sha256_bytes(text.encode('utf-8')),
            'created': bool(not existed or relative in old_created),
        }
    if 'codex' in selected and codex_kept:
        results.append(('.codex/config.toml', 'kept (your own file)'))
    elif 'codex' in selected:
        existed = conf.is_file()
        state = write_file(conf, codex_text, dry_run, True,
                           managed('.codex/config.toml', conf))
        results.append(('.codex/config.toml', state))
        records['.codex/config.toml'] = {
            'sha256': _sha256_bytes(codex_text.encode('utf-8')),
            'created': bool(not existed or '.codex/config.toml' in old_created),
        }
    for relative in obsolete:
        if not dry_run:
            (target / relative).unlink()
        results.append((relative,
                        'would-remove-obsolete' if dry_run else 'removed-obsolete'))
    g_existed = g.is_file()
    ignore_path = target/'.gitignore'
    ignore_existed = ignore_path.is_file()
    ignore_lines = (ignore_path.read_text(encoding='utf-8').splitlines()
                    if ignore_existed else [])
    ignore_had_lines = all(line in ignore_lines for line in IGNORE_LINES)
    guidance_state = patch_guidance(g, dry_run)
    results.append(('AGENTS.md', guidance_state))
    claude_md_existed = claude_md.is_file()
    if 'claude' in selected:
        results.append(('CLAUDE.md', patch_guidance(claude_md, dry_run, CLAUDE_POINTER)))
    results.append(('.gitignore', patch_ignore(ignore_path, dry_run)))
    claude_record = dict(manifest.get('claude_hooks') or {})
    if hooks_plan is not None:
        settings_existed, settings_old, settings_new = hooks_plan
        settings_path = target / claude_hooks.SETTINGS_RELATIVE
        if settings_old is not None and (
                settings_old.replace('\r\n', '\n') == settings_new.replace('\r\n', '\n')):
            state = 'unchanged'
        elif dry_run:
            state = 'would-update' if settings_existed else 'would-create'
        else:
            state = 'updated' if settings_existed else 'created'
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(settings_new, encoding='utf-8')
        results.append((claude_hooks.SETTINGS_RELATIVE, state))
        # Not in the manifest "files" list: the user may edit this file freely.
        claude_record = {
            'path': claude_hooks.SETTINGS_RELATIVE,
            'created': bool((not settings_existed) or claude_record.get('created')),
        }

    new_files = dict(old_files)
    for relative in obsolete:
        new_files.pop(relative, None)
    new_created = set(old_created)
    for relative, record in records.items():
        new_files[relative] = record['sha256']
        if record['created']:
            new_created.add(relative)
        else:
            new_created.discard(relative)
    new_created.difference_update(obsolete)
    if codex_kept:
        # A file the user owns is not ours: drop any old record, so uninstall leaves it.
        new_files.pop('.codex/config.toml', None)
        new_created.discard('.codex/config.toml')
    new_guidance = set(manifest['guidance'])
    if g.is_file() or not dry_run:
        new_guidance.add('AGENTS.md')
    guidance_created = set(manifest.get('guidance_created', []))
    if not g_existed:
        guidance_created.add('AGENTS.md')
    if 'claude' in selected:
        if claude_md.is_file() or not dry_run:
            new_guidance.add('CLAUDE.md')
        if not claude_md_existed:
            guidance_created.add('CLAUDE.md')
    old_gitignore = manifest.get('gitignore')
    old_gitignore = old_gitignore if isinstance(old_gitignore, dict) else {}
    gitignore_info = {
        'path': '.gitignore',
        'created': bool(not ignore_existed or old_gitignore.get('created')),
        'added': bool(not ignore_had_lines or old_gitignore.get('added')),
    }
    manifest_value = {
        'version': MANIFEST_VERSION,
        'files': new_files,
        'created': sorted(new_created),
        'guidance': sorted(new_guidance),
        'guidance_created': sorted(guidance_created),
        'gitignore': gitignore_info,
        'platforms': sorted(set(manifest.get('platforms', [])) | selected),
        'updated_at': time.time(),
    }
    if claude_record:
        manifest_value['claude_hooks'] = claude_record
    _write_manifest(target, manifest_value, dry_run)
    if vault:
        results.extend(vault_plan(target, dry_run, vault_central, home))
    return results


def _uninstall_claude_hooks(path: Path, created: bool, dry_run: bool) -> tuple[str, str]:
    """Remove only our Claude handlers; never fail on a settings file the user broke."""
    relative = claude_hooks.SETTINGS_RELATIVE
    text = path.read_text(encoding='utf-8')
    if not text.strip():
        return relative, 'unchanged'
    try:
        remaining = claude_hooks.removed(text)
    except (claude_hooks.ClaudeHooksError, ValueError):
        return relative, 'problem: not valid settings JSON; our hooks left in place'
    if remaining is None and created:
        if not dry_run:
            path.unlink()
        return relative, 'would-remove' if dry_run else 'removed'
    wanted = remaining if remaining is not None else '{}\n'
    if wanted.replace('\r\n', '\n') == text.replace('\r\n', '\n'):
        return relative, 'unchanged'
    if not dry_run:
        path.write_text(wanted, encoding='utf-8')
    return relative, 'would-update' if dry_run else 'updated'


def uninstall(target: Path, dry_run: bool = False) -> list[tuple[str, str]]:
    """Remove only files this project installer created, preserving user edits."""
    if not target.is_dir():
        raise Conflict(f'Target project directory does not exist: {target}')
    target = target.resolve()
    manifest_path = _manifest_path(target)
    guard_dest(target, manifest_path)
    if not manifest_path.is_file():
        # Without a manifest ownership is unknown; remove nothing.
        return []
    manifest = _load_manifest(target)
    # Validate every recorded path before deleting anything, so one corrupt
    # manifest entry cannot cause a partial uninstall.
    for relative in (set(manifest['created']) | set(manifest['guidance'])):
        guard_dest(target, target / relative)
    for relative in set(manifest['guidance']):
        path = target / relative
        if path.is_file():
            text = path.read_text(encoding='utf-8')
            if text.count(START) != text.count(END) or text.count(START) > 1:
                raise Conflict(f'Invalid managed markers in {path}; nothing was removed.')
    gitignore_preflight = manifest.get('gitignore') or {}
    if isinstance(gitignore_preflight.get('path'), str):
        guard_dest(target, target / gitignore_preflight['path'])
    claude_record = manifest.get('claude_hooks') or {}
    settings_path = target / claude_hooks.SETTINGS_RELATIVE
    if claude_record:
        guard_dest(target, settings_path)
    results: list[tuple[str, str]] = []
    for relative in sorted(set(manifest['created'])):
        dest = target / relative
        guard_dest(target, dest)
        if not dest.is_file():
            results.append((relative, 'missing'))
            continue
        expected = manifest['files'].get(relative)
        if expected is not None and _sha256_file(dest) != expected:
            results.append((relative, 'preserved'))
            continue
        if not dry_run:
            dest.unlink()
        results.append((relative, 'would-remove' if dry_run else 'removed'))
    guidance_created = set(manifest.get('guidance_created', []))
    for relative in sorted(set(manifest['guidance'])):
        dest = target / relative
        guard_dest(target, dest)
        if not dest.is_file():
            results.append((relative, 'missing'))
            continue
        state = remove_guidance(dest, dry_run)
        if (not dry_run and relative in guidance_created
                and dest.is_file() and not dest.read_text(encoding='utf-8').strip()):
            dest.unlink()
            state = 'removed'
        results.append((relative, 'would-update'
                        if dry_run and state == 'updated' else state))
    if claude_record and settings_path.is_file():
        results.append(_uninstall_claude_hooks(
            settings_path, bool(claude_record.get('created')), dry_run))
    elif claude_record:
        results.append((claude_hooks.SETTINGS_RELATIVE, 'missing'))
    gitignore = manifest.get('gitignore') or {}
    if ((gitignore.get('created') or gitignore.get('added'))
            and isinstance(gitignore.get('path'), str)):
        dest = target / gitignore['path']
        guard_dest(target, dest)
        if dest.is_file():
            lines = dest.read_text(encoding='utf-8').splitlines()
            kept = [line for line in lines if line.strip() not in IGNORE_LINES]
            if any(line.strip() for line in kept):
                if not dry_run:
                    dest.write_text('\n'.join(kept).rstrip() + '\n',
                                    encoding='utf-8')
                results.append((gitignore['path'],
                                'would-update' if dry_run else 'updated'))
            else:
                if not dry_run:
                    dest.unlink()
                results.append((gitignore['path'],
                                'would-remove' if dry_run else 'removed'))
    # A settings file we could not safely edit keeps the manifest, so a retry can
    # still remove our handlers once the user has repaired the file.
    preserved = any(state == 'preserved' or state.startswith('problem')
                    for _, state in results)
    if not dry_run and not preserved:
        manifest_path.unlink()
    results.append((MANIFEST_RELATIVE.as_posix(),
                    ('preserved' if preserved else
                     ('would-remove' if dry_run else 'removed'))))
    return results


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--target',required=True,type=Path)
    p.add_argument('--platform',choices=['all',*ALL_PLATFORMS],default='all')
    p.add_argument('--codex-model',choices=list(CODEX_MODEL_CHOICES),default='registry',help='registry (default): render [agents] subagent model from .auto-orchestrator/models.toml (inherit when no codex subagent is configured); luna-max is deprecated (writes codex.subagent=gpt-6-luna:max to the project models.toml)')
    p.add_argument('--models-set',action='append',default=[],metavar='PLATFORM.ROLE=MODEL[:EFFORT]',help='set a model in the project .auto-orchestrator/models.toml before rendering (repeatable; validated against the CLI model list)')
    p.add_argument('--skip-models',action='store_true',help='do not run the model setup wizard after install')
    p.add_argument('--opencode-version',choices=['v1','v2'],default='v2')
    p.add_argument('--dry-run',action='store_true')
    p.add_argument('--force-generated',action='store_true',help='Back up and replace generated profiles/skill files; not existing Codex config')
    p.add_argument('--uninstall',action='store_true',help='Remove files recorded by this project installer')
    p.add_argument('--vault',action='store_true',help='Create .vault/ (Obsidian-compatible memory), sync the ledger and write .vault/MEMORY.md')
    p.add_argument('--vault-central',type=Path,default=None,metavar='DIR',help='Also link the vault into DIR (implies --vault); symlink, junction fallback on Windows')
    args=p.parse_args(argv)
    try:
        if args.uninstall:
            results = uninstall(args.target.resolve(),args.dry_run)
            if not results:
                print('No project install manifest was found; nothing was removed.')
                return 0
            for path,state in results:
                print(f'{state:13s} {path}')
            print('DRY RUN — no files written' if args.dry_run else 'Uninstalled project-local files recorded in the install manifest.')
            return 0
        target=args.target.resolve()
        if args.codex_model=='luna-max':
            print('note: --codex-model luna-max is deprecated; it writes codex.subagent=gpt-6-luna:max to '
                  f'{model_registry.project_config_path(target)} and renders via the registry',file=sys.stderr)
        install_args=dict(vault=args.vault,vault_central=args.vault_central,models_set=args.models_set)
        for path,state in install(target,args.platform,args.codex_model,args.dry_run,args.force_generated,args.opencode_version,
                                  **install_args):
            print(f'{state:9s} {path}')
        if not args.dry_run and not args.skip_models and _stdin_is_tty():
            changed=model_setup.interactive_setup(root=target)
            effective_codex='registry' if args.codex_model=='luna-max' else args.codex_model
            if changed and 'codex' in _selected_platforms(args.platform):
                # Re-render the Codex [agents] block from the models the wizard just saved.
                for path,state in install(target,args.platform,effective_codex,False,args.force_generated,args.opencode_version,
                                          vault=args.vault,vault_central=args.vault_central):
                    if path=='.codex/config.toml':
                        print(f'{state:9s} {path}')
    except (Conflict,OSError,model_registry.ModelConfigError,vault_module.VaultError) as e:
        print(f'INSTALL ERROR: {e}',file=sys.stderr)
        return 1
    print('DRY RUN — no files written' if args.dry_run else 'Installed. Restart your client/session if it does not discover the skill.')
    return 0

def _selected_platforms(platform):
    return set(ALL_PLATFORMS) if platform=='all' else {platform}

def _stdin_is_tty():
    stream=sys.stdin
    return stream is not None and bool(getattr(stream,'isatty',lambda:False)())

if __name__=='__main__':
    raise SystemExit(main())
