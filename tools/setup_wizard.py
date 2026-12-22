#!/usr/bin/env python3
"""Guided, resumable setup wizard for Auto-Orchestrator (Windows, macOS, Linux; stdlib only).

Run it from the repository root::

    python3 tools/setup_wizard.py                 # macOS / Linux (or ./setup.sh)
    py -3.11 tools\\setup_wizard.py               # Windows (or setup.cmd / setup.ps1)

Steps. Each one says what it will do and asks first:

  1 env      Python >= 3.11, git, and each CLI (version, sign-in state). Read-only.
             Missing CLIs get the official install command for this OS. Nothing is installed.
  2 install  tools/install.py into the project (always with --skip-models). Vault optional.
  3 models   the model wizard (tools/model_setup.py), global or project scope, then a table.
  4 mcp      tools/mcp_bridge.py register: dry run first, --apply only after a yes.
  5 gateway  explains the local A2A gateway; starts it detached only when you say so.

Flags. --yes accepts every default and asks nothing (no MCP registration, no gateway start,
no model prompts). --dry-run prints the plan, changes nothing and only runs read-only checks
and install.py --dry-run. Progress is saved in <home>/.auto-orchestrator/setup-state.json, so
a re-run skips finished steps. --restart ignores the saved state.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, TextIO

if __package__ in (None, ""):  # run as a script: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import mcp_bridge  # noqa: E402
from tools import model_registry as registry  # noqa: E402
from tools import model_setup  # noqa: E402

MIN_PYTHON = (3, 11)
PY_DOWNLOAD = "https://www.python.org/downloads/"
GIT_DOWNLOAD = "https://git-scm.com/downloads"
TOOLS = Path(__file__).resolve().parent
INSTALL_PLATFORMS = ("codex", "opencode", "antigravity", "cursor", "claude")
STATE_NAME = "setup-state.json"
YES_ANSWERS = ("y", "yes", "e", "evet")
NO_ANSWERS = ("n", "no", "h", "hayir", "hayır")
STATUS_LABEL = {"ok": "ready", "auth_required": "sign-in needed", "missing": "not installed",
                "error": "error"}

# Official install commands per CLI and OS family. The wizard only prints them.
# Commands that the vendor page did not confirm in our search are marked in the docs
# (docs/KURULUM.md, "Doğrulanmamış noktalar"); always check the linked page.
INSTALL_HINTS = {
    "codex": {
        "page": "https://developers.openai.com/codex/cli",
        "commands": {
            "macos": ("brew install --cask codex", "npm install -g @openai/codex"),
            "linux": ("npm install -g @openai/codex",),
            "windows": ("npm install -g @openai/codex",
                        'powershell -ExecutionPolicy Bypass -c "irm https://chatgpt.com/codex/install.ps1 | iex"'),
        },
        "signin": "codex login",
    },
    "opencode": {
        "page": "https://opencode.ai/docs",
        "commands": {
            "macos": ("npm install -g opencode-ai",),
            "linux": ("npm install -g opencode-ai",),
            "windows": ("npm install -g opencode-ai", "choco install opencode (community package)"),
        },
        "signin": "opencode auth login",
    },
    "cursor": {
        "page": "https://cursor.com/docs/cli/installation",
        "commands": {
            "macos": ("curl https://cursor.com/install -fsS | bash",),
            "linux": ("curl https://cursor.com/install -fsS | bash",),
            "windows": ("powershell -ExecutionPolicy Bypass -c \"irm 'https://cursor.com/install?win32=true' | iex\"",),
        },
        "signin": "agent login",
    },
    "antigravity": {
        "page": "https://antigravity.google/docs/cli/install",
        "commands": {
            "macos": ("brew install --cask antigravity-cli",),
            "linux": ("see the install page for Linux",),
            "windows": ("powershell -ExecutionPolicy Bypass -c \"irm https://antigravity.google/cli/install.ps1 | iex\"  "
                        "(verify on Google's install page)",),
        },
        "signin": "sign in with your Google account (see the install page)",
    },
    "claude": {
        "page": "https://code.claude.com/docs/en/setup",
        "commands": {
            "macos": ("curl -fsSL https://claude.ai/install.sh | bash",),
            "linux": ("curl -fsSL https://claude.ai/install.sh | bash",),
            "windows": ("powershell -ExecutionPolicy Bypass -c \"irm https://claude.ai/install.ps1 | iex\"",),
        },
        "signin": "run `claude` and then /login",
    },
}


class Stop(Exception):
    """Ends the wizard with an exit code and a message (nothing else is changed)."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Context:
    root: Path
    home: Path
    home_override: bool
    os_name: str
    sys_platform: str
    python_version: tuple
    dry_run: bool
    yes: bool
    interactive: bool
    restart: bool
    verbose: bool
    register_mcp: bool
    start_gateway: bool
    out: TextIO
    input_fn: Callable[[str], str]
    which: Callable
    model_runner: Callable | None
    cmd_runner: Callable
    mcp_runner: Callable | None
    popen: Callable
    sleep: Callable
    state_path: Path
    state: dict

    @property
    def family(self) -> str:
        return os_family(self.os_name, self.sys_platform)

    def say(self, text: str = "") -> None:
        print(text, file=self.out, flush=True)


# -- small helpers -------------------------------------------------------------------------

def os_family(os_name: str, sys_platform: str) -> str:
    """'windows' when os.name is nt, else macos for darwin and linux for everything else."""
    if os_name == "nt":
        return "windows"
    if sys_platform == "darwin":
        return "macos"
    return "linux"


def show_cmd(argv, os_name: str) -> str:
    """Printable command. Windows uses list2cmdline quoting, POSIX uses shlex (spaces stay one argument)."""
    parts = [str(part) for part in argv]
    return subprocess.list2cmdline(parts) if os_name == "nt" else shlex.join(parts)


def python_parts(ctx: Context) -> list[str]:
    """How a user types the interpreter in a terminal on this OS.

    On Windows the launcher is pinned to the version running this wizard (already checked to be
    3.11+): a hard-coded ``py -3.11`` fails on machines that only have, say, Python 3.14. Without
    the ``py`` launcher, ``python`` is what setup.ps1 itself fell back to.
    """
    if ctx.family != "windows":
        return ["python3"]
    if not ctx.which("py"):
        return ["python"]
    major, minor = ctx.python_version[:2]
    return ["py", f"-{major}.{minor}"]


def rel_tool(ctx: Context, name: str) -> str:
    return ("tools\\" if ctx.family == "windows" else "tools/") + name


def parse_platforms(raw: str) -> list[str]:
    text = (raw or "").strip().lower()
    if text in ("all", "*"):
        return list(INSTALL_PLATFORMS)
    names: list[str] = []
    for part in text.split(","):
        part = part.strip()
        if part and part not in names:
            names.append(part)
    bad = [name for name in names if name not in INSTALL_PLATFORMS]
    if bad or not names:
        raise ValueError(f"unknown platform(s): {', '.join(bad) or '(none)'}; "
                         f"choose from {', '.join(INSTALL_PLATFORMS)} or all")
    return names


def detached_kwargs(os_name: str) -> dict:
    """Popen options that keep a child running after the wizard exits."""
    if os_name == "nt":
        flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                 | getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


def child_env(ctx: Context) -> dict | None:
    """With --home, child processes see that home (install.py uses Path.home())."""
    if not ctx.home_override:
        return None
    env = dict(os.environ)
    env["HOME"] = str(ctx.home)
    env["USERPROFILE"] = str(ctx.home)
    return env


def install_argv(platform: str, target: Path, vault: bool, central: Path | None,
                 dry_run: bool) -> list[str]:
    argv = [sys.executable, str(TOOLS / "install.py"), "--target", str(target),
            "--platform", platform, "--skip-models"]
    if central is not None:
        argv += ["--vault-central", str(central)]  # implies --vault
    elif vault:
        argv.append("--vault")
    if dry_run:
        argv.append("--dry-run")
    return argv


def run_install(ctx: Context, platform: str, vault: bool, central: Path | None) -> int:
    argv = install_argv(platform, ctx.root, vault, central, ctx.dry_run)
    return ctx.cmd_runner(argv, None, child_env(ctx), summarize=not ctx.verbose)


# -- prompts (answers come from the terminal; --yes and --dry-run take the defaults) -------

def ask(ctx: Context, question: str, default: bool) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    if not ctx.interactive:
        why = "dry-run" if ctx.dry_run else "--yes"
        ctx.say(f"  {question} {hint} -> {'yes' if default else 'no'} (default, {why})")
        return default
    while True:
        raw = ctx.input_fn(f"  {question} {hint}: ").strip().lower()
        if not raw:
            return default
        if raw in YES_ANSWERS:
            return True
        if raw in NO_ANSWERS:
            return False
        ctx.say("  answer y (evet) or n (hayir)")


def ask_text(ctx: Context, question: str, default: str) -> str:
    if not ctx.interactive:
        ctx.say(f"  {question}: {default or '(none)'} (default)")
        return default
    shown = f" [{default}]" if default else ""
    raw = ctx.input_fn(f"  {question}{shown}: ").strip()
    return raw or default


# -- state (resume) -------------------------------------------------------------------------

def load_state(path: Path, restart: bool) -> dict:
    empty = {"version": 1, "steps": {}}
    if restart or not path.is_file():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict) or not isinstance(data.get("steps"), dict):
        return empty
    return data


def save_state(ctx: Context) -> None:
    if ctx.dry_run:
        return
    path = ctx.state_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(ctx.state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def step_done(ctx: Context, name: str) -> bool:
    return ctx.state["steps"].get(name, {}).get("done") is True


def mark_done(ctx: Context, name: str, **info) -> None:
    if ctx.dry_run:
        return
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ctx.state["steps"][name] = {"done": True, "at": stamp, **info}
    save_state(ctx)


def heading(ctx: Context, title: str) -> None:
    ctx.say("")
    ctx.say(f"== {title} ==")


# -- steps -----------------------------------------------------------------------------------

def step_env(ctx: Context) -> dict | None:
    """Return {platform: state} or None when Python is too old."""
    heading(ctx, "1/5 Environment check (read-only)")
    major, minor, micro = ctx.python_version[:3]
    ok = (major, minor) >= MIN_PYTHON
    ctx.say(f"Python {major}.{minor}.{micro} at {sys.executable}: "
            f"{'OK' if ok else 'TOO OLD, Python 3.11 or newer is required'}")
    if not ok:
        ctx.say(f"  download: {PY_DOWNLOAD}")
        if ctx.family == "windows":
            ctx.say("  then run the wizard with: py -3.11 tools\\setup_wizard.py")
        return None

    git = ctx.which("git")
    ctx.say(f"git: {git or 'NOT FOUND'}")
    if not git:
        ctx.say(f"  install git: {GIT_DOWNLOAD}")

    results = {}
    for platform in registry.PLATFORMS:
        results[platform] = registry.list_models(platform, runner=ctx.model_runner,
                                                 which=ctx.which, timeout=10.0)
    detected: dict[str, str] = {}
    for platform, res in results.items():
        if platform == "claude":  # static alias list: "installed" only when the CLI answers --version
            detected[platform] = "ok" if res.get("cli_version") else "missing"
        else:
            detected[platform] = res["status"]

    ctx.say("")
    ctx.say(f"{'CLI':<13}{'status':<17}{'version':<17}detail")
    for platform, res in results.items():
        label = STATUS_LABEL.get(detected[platform], detected[platform])
        if platform == "claude" and detected[platform] == "ok":
            label = "ready (aliases)"
        version = str(res.get("cli_version") or "-")[:15]
        detail = (res.get("detail") or "")[:90]
        ctx.say(f"{platform:<13}{label:<17}{version:<17}{detail}")

    ctx.say("")
    for platform, state in detected.items():
        hint = INSTALL_HINTS[platform]
        if state == "missing":
            optional = " (optional)" if platform == "claude" else ""
            ctx.say(f"{platform}: not installed{optional}. Official install for this OS:")
            for command in hint["commands"][ctx.family]:
                ctx.say(f"    {command}")
            ctx.say(f"    details: {hint['page']}")
        elif state == "auth_required":
            ctx.say(f"{platform}: not signed in. Sign in with: {hint['signin']}")
        elif state == "error":
            ctx.say(f"{platform}: {results[platform].get('detail', 'error')}")
    return detected


def step_install(ctx: Context, detected: dict, args) -> dict:
    heading(ctx, "2/5 Install into your project")
    if step_done(ctx, "install") and ctx.state["steps"]["install"].get("target") == str(ctx.root):
        saved = ctx.state["steps"]["install"]
        ctx.say(f"already done for {saved.get('target')} (platforms: {', '.join(saved.get('platforms', []))}). "
                "Skipped; use --restart to redo it.")
        return saved
    if not ctx.root.is_dir():
        raise Stop(2, f"target project folder does not exist: {ctx.root}. Create it or pass --root.")
    ctx.say(f"Target project: {ctx.root}")
    ctx.say("Copies the orchestrator skills, agents, hooks and rules for the chosen IDEs into this project. "
            "install.py refuses to overwrite files it does not own.")

    installed = [p for p in INSTALL_PLATFORMS if detected.get(p) not in (None, "missing")]
    default_text = ",".join(installed) if installed else "all"
    raw = args.platforms or ask_text(ctx, "IDE platforms to install (comma list of "
                                     + ",".join(INSTALL_PLATFORMS) + ", or all)", default_text)
    try:
        platforms = parse_platforms(raw)
    except ValueError as exc:
        raise Stop(2, str(exc)) from exc

    if args.no_vault:
        vault = False
    else:
        vault = ask(ctx, "Enable project memory (.vault/, Obsidian-compatible)?", True)
    central: Path | None = Path(args.vault_central).expanduser() if args.vault_central else None
    if central is None and vault and ctx.interactive:
        ctx.say("  Optional: link the vault into a central Obsidian folder. macOS/Linux use a symlink. "
                "Windows tries a symlink first (needs Developer Mode or admin) and falls back to a "
                "directory junction, which needs no admin rights but only works for local folders.")
        typed = ask_text(ctx, "Central Obsidian folder (empty = skip)", "")
        central = Path(typed).expanduser() if typed else None
    if central is not None:
        vault = True

    runs = ["all"] if set(platforms) == set(INSTALL_PLATFORMS) else platforms
    ctx.say("Will run install.py:")
    for run in runs:
        ctx.say("  " + show_cmd(install_argv(run, ctx.root, vault, central, ctx.dry_run), ctx.os_name))
    if not ask(ctx, "Run install.py now?", True):
        raise Stop(0, "install skipped by you; nothing was changed. Run the wizard again when ready.")

    for run in runs:
        code = run_install(ctx, run, vault, central)
        if code != 0:
            raise Stop(1, f"install.py failed for {run} (exit {code}). Fix the message above and run the "
                          "wizard again; finished steps are skipped.")
    opts = {"target": str(ctx.root), "platforms": platforms, "vault": vault,
            "vault_central": str(central) if central else None}
    mark_done(ctx, "install", **opts)
    return opts


def step_models(ctx: Context, opts: dict) -> bool:
    heading(ctx, "3/5 Models (orchestrator and subagent per platform)")
    ctx.say("Each model is checked against that CLI's own model list. No model is called, so no tokens are spent.")
    platforms = opts["platforms"]
    if step_done(ctx, "models"):
        ctx.say("already configured; skipped. Change models any time with tools/model_setup.py.")
        return False
    py = python_parts(ctx)
    if not ctx.interactive:
        ctx.say("Interactive choice is skipped in this mode (it needs a terminal). Do it later:")
        for platform in platforms:
            ctx.say("  " + show_cmd(py + [rel_tool(ctx, "model_setup.py"), "--platform", platform],
                                    ctx.os_name))
    project = ask(ctx, "Choose models for this project only (instead of global)?", False)
    scope = "project" if project else "global"
    changed = False
    if ctx.interactive:
        ended = []

        def input_fn(prompt: str) -> str:
            # model_setup swallows EOF, so record it here before re-raising.
            try:
                return ctx.input_fn(prompt)
            except EOFError:
                ended.append(True)
                raise

        changed = model_setup.interactive_setup(root=ctx.root, home=ctx.home, scope=scope,
                                                platforms=platforms, runner=ctx.model_runner,
                                                which=ctx.which, input_fn=input_fn)
        if ended:
            ctx.say("models not saved: input ended during the model wizard. Run the wizard again to choose them.")
        else:
            mark_done(ctx, "models", platforms=platforms, scope=scope, changed=changed)
    ctx.say("Current settings:")
    ctx.say(registry.render_status(registry.status_rows(root=ctx.root, home=ctx.home), show_unset=True))
    return changed


def step_mcp(ctx: Context, platforms: list[str]) -> None:
    heading(ctx, "4/5 MCP bridge (IDE agents delegate to this project)")
    if step_done(ctx, "mcp"):
        ctx.say("already registered; skipped. Remove with: tools/mcp_bridge.py unregister --apply")
        return
    ctx.say("Registers the auto-orchestrator MCP server with the chosen IDEs, so their agents can delegate "
            "through the local A2A gateway and search the vault. Dry run first; nothing is written yet.")
    mcp_bridge.run_registration("register", platforms, ctx.root, sys.executable, False,
                                out=ctx.out, which=ctx.which)
    if ctx.dry_run:
        ctx.say("dry-run: not applied.")
        return
    if not ask(ctx, "Apply this registration now? (edits the IDE configs listed above)", ctx.register_mcp):
        ctx.say("not applied. Later, run: " + show_cmd(
            python_parts(ctx) + [rel_tool(ctx, "mcp_bridge.py"), "register", "--platform", "all",
                                 "--root", str(ctx.root), "--apply"], ctx.os_name))
        return
    code = mcp_bridge.run_registration("register", platforms, ctx.root, sys.executable, True,
                                       out=ctx.out, which=ctx.which, runner=ctx.mcp_runner)
    if code == 0:
        mark_done(ctx, "mcp", platforms=platforms)
    else:
        ctx.say(f"registration reported failures (exit {code}); see the lines above. Not marked done.")


def step_gateway(ctx: Context) -> None:
    heading(ctx, "5/5 Local A2A gateway")
    ctx.say("What it is: a loopback-only HTTP service (127.0.0.1) that hands a task from one IDE agent to one "
            "verified model. It needs a bearer token kept under <home>/.auto-orchestrator/a2a/ "
            "(owner-only on macOS/Linux). Nothing runs unless you start it.")
    gateway = str(TOOLS / "a2a_gateway.py")
    shown = python_parts(ctx) + [rel_tool(ctx, "a2a_gateway.py"), "serve", "--root", str(ctx.root)]
    if ctx.home_override:
        shown += ["--home", str(ctx.home)]
    ctx.say("Start command: " + show_cmd(shown, ctx.os_name))
    status_argv = [sys.executable, gateway, "status", "--root", str(ctx.root)]
    if ctx.home_override:
        status_argv += ["--home", str(ctx.home)]
    if ctx.dry_run:
        ctx.say("dry-run: not started.")
        return
    if not ask(ctx, "Start the gateway now, detached in the background?", ctx.start_gateway):
        ctx.say("not started. Start it later with the command above, or check it with: "
                + show_cmd(python_parts(ctx) + [rel_tool(ctx, "a2a_gateway.py"), "status"], ctx.os_name))
        return
    log = ctx.home / ".auto-orchestrator" / "a2a" / "gateway.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    serve_argv = [sys.executable, gateway, "serve", "--root", str(ctx.root)]
    if ctx.home_override:
        serve_argv += ["--home", str(ctx.home)]
    with log.open("ab") as handle:
        proc = ctx.popen(serve_argv, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
                         env=child_env(ctx), **detached_kwargs(ctx.os_name))
    ctx.say(f"started (pid {getattr(proc, 'pid', '?')}); log: {log}")
    ctx.sleep(2.0)
    ctx.cmd_runner(status_argv, None, child_env(ctx))


def step_summary(ctx: Context, opts: dict) -> None:
    heading(ctx, "Done: next steps for this OS")
    py = python_parts(ctx)
    root = str(ctx.root)
    commands = [
        ("show models", py + [rel_tool(ctx, "model_setup.py"), "--show", "--root", root]),
        ("change models", py + [rel_tool(ctx, "model_setup.py"), "--root", root]),
        ("readiness check", py + [rel_tool(ctx, "doctor.py"), "--models", "--root", root]),
        ("gateway status", py + [rel_tool(ctx, "a2a_gateway.py"), "status", "--root", root]),
        ("MCP registration (dry run)", py + [rel_tool(ctx, "mcp_bridge.py"), "register", "--platform", "all",
                                             "--root", root]),
    ]
    for label, argv in commands:
        ctx.say(f"  {label}: {show_cmd(argv, ctx.os_name)}")
    if opts.get("vault_central"):
        ctx.say(f"  Obsidian: open the folder {opts['vault_central']} as a vault.")
    ctx.say(f"  Setup notes for this project: {ctx.root / '.auto-orchestrator'} (install manifest, models).")
    if ctx.dry_run:
        ctx.say("This was a dry run: nothing was written or started. Run again without --dry-run.")
    else:
        ctx.say(f"Progress is saved in {ctx.state_path}. Re-running skips finished steps; --restart redoes them.")


def print_plan(ctx: Context) -> None:
    mode = ("dry-run (nothing is written or started)" if ctx.dry_run
            else "--yes (defaults, no prompts)" if ctx.yes else "interactive")
    ctx.say("Auto-Orchestrator setup wizard")
    ctx.say(f"  OS: {ctx.family} (os.name={ctx.os_name}, sys.platform={ctx.sys_platform})")
    ctx.say(f"  project: {ctx.root}")
    ctx.say(f"  home: {ctx.home}")
    ctx.say(f"  mode: {mode}")
    ctx.say("")
    ctx.say("Plan (each step asks before it changes anything):")
    ctx.say("  1 env      check Python, git and the CLIs (read-only)")
    ctx.say("  2 install  run tools/install.py into the project (vault optional)")
    ctx.say("  3 models   choose models per platform")
    ctx.say("  4 mcp      register the MCP bridge (dry run first)")
    ctx.say("  5 gateway  explain the local A2A gateway; start only on a yes")


def _run(ctx: Context, args) -> int:
    print_plan(ctx)
    detected = step_env(ctx)
    if detected is None:
        raise Stop(2, "Python 3.11+ is required; nothing was changed.")
    opts = step_install(ctx, detected, args)
    changed = step_models(ctx, opts)
    if changed and "codex" in opts["platforms"] and not ctx.dry_run:
        central = Path(opts["vault_central"]) if opts.get("vault_central") else None
        code = run_install(ctx, "codex", opts["vault"], central)
        if code != 0:
            raise Stop(1, f"re-rendering codex config failed (exit {code}).")
    if opts["platforms"]:
        step_mcp(ctx, opts["platforms"])
    step_gateway(ctx)
    step_summary(ctx, opts)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Guided setup for Auto-Orchestrator (Windows, macOS, Linux).")
    parser.add_argument("--root", help="target project directory (default: current directory)")
    parser.add_argument("--home", help="home for global models, the state file and gateway files "
                                       "(default: your home directory)")
    parser.add_argument("--platforms", help="comma list of codex,opencode,antigravity,cursor,claude, or all "
                                            "(default: the CLIs found on this machine)")
    parser.add_argument("--no-vault", action="store_true", help="do not create .vault/")
    parser.add_argument("--vault-central", metavar="DIR", help="also link the vault into DIR (implies a vault)")
    parser.add_argument("--yes", action="store_true",
                        help="accept defaults and ask nothing (no MCP apply, no gateway start, no model prompts)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; write and start nothing")
    parser.add_argument("--restart", action="store_true", help="ignore the saved progress and redo every step")
    parser.add_argument("--verbose", action="store_true", help="print every file line install.py reports")
    parser.add_argument("--register-mcp", action="store_true", help="with --yes: apply the MCP registration")
    parser.add_argument("--start-gateway", action="store_true", help="with --yes: start the gateway")
    return parser


def main(argv=None, *, out=None, input_fn=None, which=None, model_runner=None, cmd_runner=None,
         mcp_runner=None, popen=None, sleep=None, os_name=None, sys_platform=None,
         python_version=None) -> int:
    """Entry point. Keyword arguments are injection points for tests and must not be used by users."""
    args = build_parser().parse_args(argv)
    out = out if out is not None else sys.stdout
    home_override = bool(args.home)
    home = Path(args.home).expanduser() if args.home else Path.home()
    root = Path(args.root).expanduser().resolve() if args.root else Path.cwd().resolve()
    interactive = not (args.yes or args.dry_run)
    if interactive and input_fn is None:
        if not (sys.stdin is not None and sys.stdin.isatty()):
            print("setup wizard needs a terminal for its questions. Run it in a terminal, or pass --yes "
                  "(defaults) or --dry-run (plan only).", file=sys.stderr)
            return 2
        input_fn = input
    ctx = Context(
        root=root, home=home, home_override=home_override,
        os_name=os_name if os_name is not None else os.name,
        sys_platform=sys_platform if sys_platform is not None else sys.platform,
        python_version=tuple(python_version) if python_version is not None else tuple(sys.version_info[:3]),
        dry_run=args.dry_run, yes=args.yes, interactive=interactive, restart=args.restart,
        verbose=args.verbose, register_mcp=args.register_mcp, start_gateway=args.start_gateway,
        out=out, input_fn=input_fn or input, which=which or shutil.which,
        model_runner=model_runner, cmd_runner=cmd_runner or _default_cmd_runner,
        mcp_runner=mcp_runner, popen=popen or subprocess.Popen, sleep=sleep or time.sleep,
        state_path=home / ".auto-orchestrator" / STATE_NAME,
        state=load_state(home / ".auto-orchestrator" / STATE_NAME, args.restart),
    )
    try:
        return _run(ctx, args)
    except Stop as stop:
        ctx.say("")
        ctx.say(stop.message)
        return stop.code
    except KeyboardInterrupt:
        ctx.say("")
        ctx.say("interrupted. Finished steps are saved; run the wizard again to resume.")
        return 130
    except EOFError:
        ctx.say("")
        ctx.say("input ended before the wizard finished. Finished steps are saved; run the wizard again "
                "in a terminal, or use --yes / --dry-run.")
        return 2


INSTALL_STATE_WORDS = ("created", "updated", "unchanged", "initialized", "written", "would-")


def _default_cmd_runner(argv, cwd, env, *, summarize: bool = False) -> int:
    """Run one child with a list argv (no shell).

    summarize=False: output goes straight to the terminal (status checks, gateway).
    summarize=True: install.py output is collapsed into per-state counts; the full
    list is shown with --verbose. Failures always print the child's stderr tail.
    """
    try:
        if not summarize:
            return subprocess.run(argv, cwd=cwd, env=env, check=False).returncode
        proc = subprocess.run(argv, cwd=cwd, env=env, check=False, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"error: could not start {argv[0]}: {exc}", file=sys.stderr)
        return 127
    counts: dict[str, int] = {}
    other: list[str] = []
    for line in (proc.stdout or "").splitlines():
        head = line.split(None, 1)[0] if line.strip() else ""
        if head and (head in INSTALL_STATE_WORDS or head.startswith("would-")):
            counts[head] = counts.get(head, 0) + 1
        elif line.strip():
            other.append(line)
    summary = ", ".join(f"{word} {count}" for word, count in sorted(counts.items())) or "no file lines"
    print(f"  install.py: {summary}  (use --verbose for the full list)")
    for line in other:
        print(f"  {line}")
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-20:]
        for line in tail:
            print(f"  {line}", file=sys.stderr)
    return proc.returncode


def _configure_console() -> None:
    """UTF-8 output so Turkish text prints correctly on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    _configure_console()
    raise SystemExit(main())
