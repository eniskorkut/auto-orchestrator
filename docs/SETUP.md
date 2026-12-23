# Setup (English)

Short guide. The full guide, with the Windows notes, troubleshooting and a Windows test checklist, is in [KURULUM.md](KURULUM.md) (Turkish).

## What you get

Auto-Orchestrator drives the agents of Codex, OpenCode, Antigravity (`agy`), Cursor and Claude Code from one place. It adds:

- agent roles and rules per IDE, with a separate orchestrator and subagent model per platform (checked against each CLI's own model list; no model is called);
- a per-project Obsidian-compatible vault (`.vault/`) for decisions, tasks and agent inbox notes, optionally linked into a central Obsidian folder;
- small task cards (2 KB) as the subagent context, and an inbox you review before anything reaches memory;
- ACP to drive the CLIs, a local A2A gateway (127.0.0.1 only, bearer token) and an MCP bridge so one IDE agent can delegate to another on the same machine.

Architecture, goals and what is not yet proven: see KURULUM.md, section 1.

## Requirements

- Python 3.11 or newer (`py -3.11` on Windows, `python3` on macOS/Linux).
- git (recommended).
- At least one IDE CLI: `codex`, `opencode`, `agy`, `agent` (Cursor). Claude Code (`claude`) is optional.

The wizard never downloads or installs anything. It prints the official install command for your OS and you run it.

Prefer that your AI agent does the setup? Paste this to the agent in your IDE chat. Replace the folder with the place where you cloned or unzipped this repository:

> Read <auto-orchestrator folder>/docs/AI_INSTALL.md and install Auto-Orchestrator into this project.

The agent asks you one question at a time and runs the steps in [AI_INSTALL.md](AI_INSTALL.md).

To show the project notes in Obsidian (optional), paste this to the agent: `Read <auto-orchestrator folder>/docs/AI_OBSIDIAN.md and set up Obsidian for this project.` The agent works only through the `register-obsidian` command and never touches your personal Obsidian vaults. Steps: [AI_OBSIDIAN.md](AI_OBSIDIAN.md).

## Install with the wizard

Windows (double-click or from cmd):

```
setup.cmd
```

or

```
powershell -ExecutionPolicy Bypass -File setup.ps1
```

macOS / Linux:

```
./setup.sh
```

The wizard runs five steps, each one explained and confirmed before it changes anything:

1. Environment check: Python version, git, every CLI (version and sign-in state).
2. Project install: runs `tools/install.py` into your project (`--skip-models`); optional vault and central Obsidian link.
3. Models: the model wizard, global or project scope, then a status table.
4. MCP bridge: dry run first; registration only with `--apply` after your yes.
5. Gateway: shows the start command; starts it detached only when you say so.

Useful flags: `--dry-run` (plan only, writes nothing), `--yes` (accept defaults, no prompts), `--root DIR` (project), `--home DIR` (home for global files and state), `--platforms codex,opencode,antigravity,cursor,claude|all`, `--no-vault`, `--vault-central DIR`, `--register-mcp`, `--start-gateway`, `--restart`, `--verbose`.

Progress is saved in `<home>/.auto-orchestrator/setup-state.json`. Run the wizard again to resume; finished steps are skipped.

## Manual install (no wizard)

```
python3 tools/install.py --target /path/to/project --platform codex --skip-models --vault
python3 tools/model_setup.py --platform codex
python3 tools/doctor.py --models --root /path/to/project
python3 tools/mcp_bridge.py register --platform all --root /path/to/project            # dry run
python3 tools/mcp_bridge.py register --platform codex --root /path/to/project --apply
```

On Windows use `py -3.11 tools\...` in place of `python3 tools/...`.

`install.py --platform` accepts `codex`, `opencode`, `antigravity`, `cursor`, `claude` or `all`. Pass one value per call.

`doctor.py --root <project>` checks the project install when `<project>/.auto-orchestrator/install-manifest.json` exists: every file in the manifest must be present under the project. Without a manifest it checks the global home install, and prints a line saying so. Claude Code is installed per project only. Check it with `doctor.py --root <project>`. `doctor.py --platform claude --root <project>` also works, and fails when the project has no Claude Code install.

Claude Code installs four observation hooks in `<project>/.claude/settings.local.json` (SessionStart, SubagentStart, SubagentStop, SessionEnd) for the dashboard Office view. They store opaque ids, times and the platform only. Your other settings are kept, and uninstall removes only these hooks.

The MCP bridge (`mcp_bridge.py`) also exposes `code_grep` and `code_graph`, besides the delegation and vault tools. See [CODE_NAVIGATION.md](CODE_NAVIGATION.md).

## Changing models later

```
python3 tools/model_setup.py                      # interactive, asks for the scope
python3 tools/model_setup.py --show --root /path/to/project
```

Changes take effect at the next dispatch; the lock file re-checks the entry automatically.

## Gateway

```
python3 tools/a2a_gateway.py serve --root /path/to/project
python3 tools/a2a_gateway.py status
python3 tools/a2a_gateway.py stop
```

The gateway is off until you start it. On Windows the wizard can start it detached; its log is `<home>/.auto-orchestrator/a2a/gateway.log`. It does not restart itself after a reboot.

## Known limits

- Windows: the vault link uses a symlink first and falls back to a directory junction (local folders only).
- Windows: a `.cmd` launcher's child processes may survive a cancel; end them in Task Manager if needed.
- Windows: the OpenCode global config path `%APPDATA%\opencode` is not verified (the docs only list `~/.config/opencode`).
- Cursor needs `agent login` before its models can be listed.
- The Antigravity Windows install command must be checked on Google's install page.
- The Windows background gateway start is implemented but not yet tested end to end.
- Nothing here proves live delegation or a speedup; the status output says so too.

## Windows test checklist

The Windows test status and the checklist are in [WINDOWS.md](WINDOWS.md). Start with: `py -3.11 --version`, then `setup.cmd --dry-run --yes`, then a real run in a project folder with a space in its path.
