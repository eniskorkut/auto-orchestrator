#!/usr/bin/env python3
"""Offline readiness check. Does not pretend to run an IDE or subagent.

With --root, if <root>/.auto-orchestrator/install-manifest.json exists (a project install),
that project install is checked instead of the home install: every file in the manifest
must exist under <root>. --platform selects a platform of the home install, except
--platform claude: Claude Code is installed per project only, so it is checked with
--root <project> (a manifest that lists claude); without that it prints a message and exits 2.

--models also validates .auto-orchestrator/models.toml through model_registry
(refreshing models.lock.json, as `model_registry check` does). --strict makes
an unverified or invalid model configuration a non-zero exit.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
try:
    from tools import install as install_module
    from tools import model_registry
except ImportError:  # run as ``python tools/doctor.py``: tools/ is sys.path[0]
    import install as install_module  # type: ignore
    import model_registry  # type: ignore
CHECKS={
'codex':['.codex/skills/auto-orchestrator/SKILL.md','.codex/AGENTS.md','.codex/agents/auto_explorer.toml'],
'opencode':['.config/opencode/skills/auto-orchestrator/SKILL.md','.config/opencode/AGENTS.md','.config/opencode/plugins/auto_orchestrator.js'],
'antigravity':['.gemini/config/skills/auto-orchestrator/SKILL.md','.gemini/config/rules/auto-orchestrator.md'],
'cursor':['.cursor/skills/auto-orchestrator/SKILL.md','.cursor/agents/auto_explorer.md']}
# Claude Code has no home (global) install: its files live under each project (see project_check).
PROJECT_ONLY_PLATFORMS=('claude',)
CLAUDE_HOME_MESSAGE=('Claude Code is installed per project, not in the home install, so there is nothing to check in the home. '
    'Check a project with: python tools/doctor.py --root <project> --platform claude')
def check(home,platform):
    selected=CHECKS if platform=='all' else {platform:CHECKS[platform]}
    return {p:{item:(home/item).is_file() for item in paths} for p,paths in selected.items()}
def models_check(root,home,refresh=False):
    """Return (exit_code, text) for the configured models; never raises.

    Default is read-only: the lock is shown as it is, and a configured entry whose
    lock is missing or older than the config is shown as stale (it is re-checked
    automatically on the next dispatch). ``refresh`` runs the check and rewrites the lock.
    """
    try:
        if refresh:
            results=model_registry.check(root=root,home=home)
            if not results:
                return 1,'no models configured; run model_setup to choose orchestrator and subagent models'
            text=model_registry.render_check(results,color=model_registry.use_color())
            return model_registry.check_exit_code(results),text
        rows=model_registry.status_rows(root=root,home=home)
    except model_registry.ModelConfigError as exc:
        return 2,f'MODELS INVALID: {exc}'
    if not any(row['model'] for row in rows):
        return 1,'no models configured; run model_setup to choose orchestrator and subagent models'
    text=model_registry.render_status(rows,color=model_registry.use_color(),show_unset=False)
    return model_registry.status_exit_code(rows),text
class ProjectManifestError(Exception):
    pass
def _safe_relative(rel:str)->bool:
    """Manifest paths are relative and stay inside the project: no absolute path, drive or ``..``."""
    win=PureWindowsPath(rel)
    if not rel or PurePosixPath(rel).is_absolute() or win.drive or win.root:
        return False
    return '..' not in re.split(r'[\\/]',rel)
def project_manifest(root:Path):
    """The project install manifest under ``root``, or None when there is none.

    Reuses the installer's loader (same version, structure and symlink rules). Raises
    ProjectManifestError when the manifest exists but is not usable.
    """
    path=root/install_module.MANIFEST_RELATIVE
    if not os.path.lexists(path):
        return None
    if not path.is_file() and not path.is_symlink():
        raise ProjectManifestError(f'{path} is not a file')
    try:
        manifest=install_module._load_manifest(root)
    except install_module.Conflict as exc:
        raise ProjectManifestError(f'{path}: {exc}') from exc
    bad=sorted(rel for rel in manifest['files'] if not _safe_relative(rel))
    if bad:
        raise ProjectManifestError('manifest paths must be relative and inside the project: '+', '.join(bad))
    return manifest
def project_check(root:Path,manifest:dict)->dict:
    files=sorted(manifest['files'])
    missing=[rel for rel in files if not (root/rel).is_file()]
    return {'project':{'root':str(root),'platforms':manifest['platforms'],'files':len(files),'missing':missing}}
def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--home',type=Path,default=Path.home())
    ap.add_argument('--platform',choices=['all',*CHECKS,*PROJECT_ONLY_PLATFORMS],default=None,help='check this platform in the home install (default: all); an explicit --platform uses the home install, except claude, which is checked with --root <project>')
    ap.add_argument('--models',action='store_true',help='also validate configured models and print their table')
    ap.add_argument('--root',type=Path,default=None,help='project root: models.toml for --models (default: cwd); if it holds an install manifest, the project install is checked')
    ap.add_argument('--strict',action='store_true',help='with --models: exit non-zero unless every configured model is verified')
    ap.add_argument('--refresh',action='store_true',help='with --models: re-run the CLI model checks and rewrite models.lock.json')
    a=ap.parse_args(argv)
    root=a.root if a.root is not None else Path.cwd()
    manifest=None
    if a.platform=='claude':
        # Claude Code is never in the home install: it needs a project manifest that lists claude.
        try:
            manifest=project_manifest(a.root.resolve()) if a.root is not None else None
        except ProjectManifestError as exc:
            print(f'PROJECT INSTALL MANIFEST INVALID: {exc}',file=sys.stderr)
            return 2
        if manifest is None or 'claude' not in manifest['platforms']:
            where=f' (no Claude Code project install under {a.root})' if a.root is not None else ''
            print(CLAUDE_HOME_MESSAGE+where,file=sys.stderr)
            return 2
    elif a.root is not None and a.platform is None:
        try:
            manifest=project_manifest(a.root.resolve())
        except ProjectManifestError as exc:
            print(f'PROJECT INSTALL MANIFEST INVALID: {exc}',file=sys.stderr)
            return 2
    if manifest is not None:
        report=project_check(a.root.resolve(),manifest)
        print(json.dumps(report,indent=2))
        ok=not report['project']['missing']
        print('READY FOR MANUAL IDE SMOKE TEST' if ok else 'MISSING INSTALLED FILES')
        print('Does not prove live delegation, actual model, or benchmark speedup.')
        code=0 if ok else 1
    else:
        if a.root is not None and a.platform is None:
            print(f'no project install found at {a.root}; checked the home install instead',file=sys.stderr)
        result=check(a.home,a.platform or 'all')
        print(json.dumps(result,indent=2))
        ok=all(all(v.values()) for v in result.values())
        print('READY FOR MANUAL IDE SMOKE TEST' if ok else 'MISSING INSTALLED FILES')
        print('Does not prove live delegation, actual model, or benchmark speedup.')
        code=0 if ok else 1
    if a.models:
        models_code,text=models_check(root,a.home,refresh=a.refresh)
        print('\nMODELS')
        print(text)
        if a.strict and models_code:
            code=models_code
    return code
if __name__=='__main__':raise SystemExit(main())
