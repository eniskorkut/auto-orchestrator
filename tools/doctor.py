#!/usr/bin/env python3
"""Offline readiness check. Does not pretend to run an IDE or subagent.

--models also validates .auto-orchestrator/models.toml through model_registry
(refreshing models.lock.json, as `model_registry check` does). --strict makes
an unverified or invalid model configuration a non-zero exit.
"""
import argparse
import json
from pathlib import Path
try:
    from tools import model_registry
except ImportError:  # run as ``python tools/doctor.py``: tools/ is sys.path[0]
    import model_registry  # type: ignore
CHECKS={
'codex':['.codex/skills/auto-orchestrator/SKILL.md','.codex/AGENTS.md','.codex/agents/auto_explorer.toml'],
'opencode':['.config/opencode/skills/auto-orchestrator/SKILL.md','.config/opencode/AGENTS.md','.config/opencode/plugins/auto_orchestrator.js'],
'antigravity':['.gemini/config/skills/auto-orchestrator/SKILL.md','.gemini/config/rules/auto-orchestrator.md'],
'cursor':['.cursor/skills/auto-orchestrator/SKILL.md','.cursor/agents/auto_explorer.md']}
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
def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--home',type=Path,default=Path.home())
    ap.add_argument('--platform',choices=['all',*CHECKS],default='all')
    ap.add_argument('--models',action='store_true',help='also validate configured models and print their table')
    ap.add_argument('--root',type=Path,default=Path.cwd(),help='project root for project-level models.toml (with --models)')
    ap.add_argument('--strict',action='store_true',help='with --models: exit non-zero unless every configured model is verified')
    ap.add_argument('--refresh',action='store_true',help='with --models: re-run the CLI model checks and rewrite models.lock.json')
    a=ap.parse_args(argv)
    result=check(a.home,a.platform)
    print(json.dumps(result,indent=2))
    ok=all(all(v.values()) for v in result.values())
    print('READY FOR MANUAL IDE SMOKE TEST' if ok else 'MISSING INSTALLED FILES')
    print('Does not prove live delegation, actual model, or benchmark speedup.')
    code=0 if ok else 1
    if a.models:
        models_code,text=models_check(a.root,a.home,refresh=a.refresh)
        print('\nMODELS')
        print(text)
        if a.strict and models_code:
            code=models_code
    return code
if __name__=='__main__':raise SystemExit(main())
