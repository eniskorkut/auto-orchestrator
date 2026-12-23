# Memory, Models and Transport

Auto-Orchestrator keeps three kinds of project state: model choices, an
Obsidian-compatible vault, and short task cards for subagents. All of it is
stdlib Python and runs on macOS, Linux and Windows.

## Architecture

- **Models**: `models.toml` at two scopes. Global is `~/.auto-orchestrator/models.toml`;
  project is `<project>/.auto-orchestrator/models.toml` and overrides global per
  platform and role. Roles are `orchestrator` (the Lead) and `subagent` (the Worker),
  each with a `model` and optional `effort`.
- **Verification and dispatch gate**: `tools/model_registry.py check` validates
  each configured model against the platform's own list and writes
  `models.lock.json`. `resolve()` returns a model only when its lock entry is
  `verified` and still matches the config. A missing, stale or unverified entry is
  re-checked for that platform first (local CLI list, no model call). It is still
  refused unless the re-check verifies it. `auto_check=False` keeps the strict behaviour.
- **Setup**: `tools/model_setup.py` is an interactive wizard, or scripted with
  `--set codex.subagent=gpt-6-luna:max`, `--unset`, `--scope global|project`, `--check`.
  `--show` prints the effective config and lock state without running any CLI.
- **Codex rendering**: `install.py --codex-model registry` (the default) writes
  `[agents]` in `.codex/config.toml` from the Codex `subagent` entry. With no entry
  it writes the same block as `inherit`. No model id is hard-coded.
  A user's own `.codex/config.toml` is never overwritten: the installer keeps it when its
  `[agents]` table already has the wanted lines (or with `inherit`); otherwise it stops
  before any write and prints the lines to add.
- **Transport**: `tools/agent_runner.py` is ACP-first (see below), with a CLI fallback.

## Model list commands

| Platform | Command | Notes |
|---|---|---|
| codex | `codex debug models` | Local CLI, no login needed for the list |
| opencode | `opencode models` | Provider/model ids (`provider/model`) |
| cursor | `agent models` | Needs `agent login` first |
| antigravity | `agy models` | Needs sign-in with the Google account linked to Antigravity |
| claude | documented aliases (no list command) | `default`, `best`, `sonnet`, `opus`, `haiku`, `claude-*-5-5`, `[1m]` variants |

`model_registry list <platform>` prints the list. It spends no model tokens.

Claude has no model-list command, so its aliases are the documented list. With the
`claude` CLI on PATH they are verified against that list; sign-in is not checked. Without
the CLI the aliases are still listed and can be saved, but they stay `unverified`, are not
dispatched and are not published by the A2A gateway until the CLI is installed. A
`claude` role that was verified and whose CLI is later removed is refused at the next
dispatch, and the gateway stops publishing it at its next re-check.

## Changing models later

Choices are dynamic. Change them at any time, from any entry point:

| Entry point | Command | Notes |
|---|---|---|
| Terminal wizard | `python3.11 tools/model_setup.py --root . --platform codex` | Numbered list; blank keeps the current value, `-` clears it. Asks the scope when `--root` is given. Needs a terminal. |
| Show state | `python3.11 tools/model_setup.py --root . --show` | Effective config and lock status. Read-only. |
| Script or IDE | `python3.11 tools/model_setup.py --root . --scope project --set <platform>.<role>=<model>[:<effort>]` | Works without a terminal. Invalid values are refused and nothing is written. |
| Dashboard | `python3.11 tools/dashboard.py --root . --open`, then the **Models** screen | Picks the Lead (`orchestrator`) and Worker (`subagent`) model and effort per platform, for all projects or one project. Saving writes the same `models.toml`. Read-only in `--demo` mode. |
| OpenCode | `/models` (`.opencode/commands/models.md`) | Runs `--show`, then `--set` after you confirm. |
| Skill | `models` (`.agents/skills/models/SKILL.md`) | Same flow for Codex, Cursor and Antigravity. |
| Installer | `install.py --models-set codex.subagent=gpt-6-luna:max` | Writes the project `models.toml` before rendering. The wizard runs after install on a terminal unless `--skip-models`. |
| One run only | `agent_runner.py --platform codex --model M --effort E "task"` | Validated against the live list. Nothing is saved. The result has `"model_source": "override"`. |
| Health check | `python3.11 tools/doctor.py --models --root .` | Read-only. Stale entries show as `stale (auto-recheck on next dispatch)`. `--refresh` re-runs the checks and rewrites the lock. |

What happens after a change: the next dispatch sees the lock entry no longer
matches the config, runs the local list check for that platform, and proceeds only
when the result is `verified`. Nothing needs to be re-run by hand.

`--codex-model luna-max` is deprecated. It still works and writes
`codex.subagent=gpt-6-luna:max` into the project `models.toml` (global for
`install_global.py`), then renders via the registry. Prefer `--models-set`.

## Vault layout

```
<project>/.vault/             # Markdown is the source of truth; versioned
  .vault.json  .obsidian/app.json
  decisions/   ADR-0001-<slug>.md
  tasks/       T-0001-<slug>.md
  inbox/       <new notes>      .processed/  .rejected/  .processing/
  log/         MEMORY.md        # generated index, capped at 200 lines / 8 KB
<project>/.auto-orchestrator/vault-index.sqlite3   # disposable search cache, ignored
```

Notes are Markdown with YAML-style frontmatter. Decision keys are `type, id,
title, project, status, supersedes, superseded_by, depends_on, related, date, deciders,
source_task, ledger_id, ledger_status, confidence, agent, session_id, created,
updated`. Task keys are `type, id, title, project, status, platform, role,
model, effort, session_id, branch, decisions, created, updated`. Decision
statuses are `proposed, accepted, rejected, deprecated, superseded`; task
statuses are `todo, doing, blocked, done`.

`rebuild-index` recreates the SQLite index from the Markdown files at any time.

## Decision links

A decision can name the decisions it builds on (`depends_on`) and the ones it is
loosely tied to (`related`). Both are lists of wikilinks in the frontmatter, so
Obsidian draws them in its graph. They are stored in one direction; Obsidian
shows the backlinks. Accepted decision text stays unchanged; links can be added
later.

```
python tools/vault.py --root . new-decision --title "Graph store" --status accepted --depends-on ADR-0001 --related ADR-0002 --body "..."
python tools/vault.py --root . link ADR-0002 --depends-on ADR-0001        # add a link later
python tools/vault.py --root . link ADR-0002 --remove ADR-0001           # drop a link
python tools/vault.py --root . affected ADR-0001                         # what to re-check if it changes
```

`affected` lists the direct dependents (decisions whose `depends_on` names it),
the indirect ones (dependents of dependents), the related decisions and the
tasks that use them. `supersede` prints the same list as "Re-check" after it
creates the new decision. A link that would close a cycle is refused.

The Lead sets `--depends-on` when a new decision builds on an earlier one, and
runs `affected` before it supersedes a decision.

## Inbox and promote flow

1. A subagent records a finding with `vault.py inbox-add --agent NAME --body ...`
   (the card's protocol section says so). The note lands in `inbox/`; subagents do
   not create decisions or tasks directly.
2. The orchestrator lists pending items with `vault.py inbox-list` or
   `task_card.py review`.
3. `vault.py promote <item> [--kind decision|task]` turns the note into a note in
   `decisions/` or `tasks/`; the original moves to `inbox/.processed/`. `vault.py
   reject <item> --reason TEXT` moves it to `inbox/.rejected/`.
4. `sync-ledger` imports `ProjectMemory` decisions as ADR notes, keyed by
   `ledger_id`. It is idempotent and never creates a ledger.

## Task cards (2 KB)

Before a card is made, the Lead saves the answers from its planning questions as
accepted decisions (`vault.py new-decision --status accepted`), so the Worker can
read them. See "Plan and questions (grill-me)" in the auto-orchestrator skill.

`task_card.py` renders each Worker card to at most 2048 UTF-8 bytes. Each Worker
task gets one card with: the goal, the Markdown files to read first (`--doc`, a
project-relative path or a vault id such as `ADR-0003`), constraints, acceptance
checks (`--accept`), the tests to run (`--test`, repeatable), exactly one E2E
scenario (`--e2e "<scenario>"`, or `none: <reason>` for docs or read-only work),
the model and effort, relevant decision summaries and the file list. The card
has an `E2E test` section (a generic default when `--e2e` is omitted) and
`Read first`, `Tests` and `Worker rules` sections when they apply. The Worker runs
the tests and the E2E scenario itself and reports `E2E: passed`,
`E2E: failed - <reason>` or `E2E: not run - <reason>`. For tasks delegated through
the MCP `delegate` tool, the gateway marks the card `done` only with E2E `passed`
or `not_required`, otherwise `blocked`. `task_card.py finish` refuses `done` for a
subagent task unless its reply (`--report-file`) or `--e2e` gives E2E `passed`, or the
scenario is `none: <reason>`. It checks the reported line and does not run the test.
The card points at `vault.py search`
for more context instead of pasting a memory dump. If a card does not fit, the renderer
shortens the goal and lists fewer decisions and files, then raises an error if
it still exceeds the limit.

## ACP-first transport

`agent_runner.py --transport auto` (default) picks ACP when the platform has a
launch command, else CLI.

- **ACP** (Zed Agent Client Protocol, JSON-RPC over stdio): `initialize`,
  `session/new`, set the model option, set the effort option, then
  `session/prompt`. If the model cannot be applied, no prompt is sent. An
  effort the agent does not offer is a warning, not an error.
- **CLI fallback**: one-shot command, prompt passed as an argv element, never
  through a shell. Use `--transport cli` to force it.
- **OpenCode isolation**: a user's global MCP servers or plugins can block
  `session/new`. The ACP child therefore runs with `XDG_CONFIG_HOME` set to
  `~/.auto-orchestrator/opencode-acp`, keeping only provider and model keys from
  the user's config. Auth stays in `XDG_DATA_HOME`, unchanged.

## Windows notes

What was tested on Windows, with the result: [WINDOWS.md](WINDOWS.md). The notes below are general.

- Central vault link: a symlink is tried first. If symlinks are not permitted,
  the installer falls back to a directory junction (no admin rights needed).
- `.cmd` and `.bat` shims: launch arguments are wrapped by `resolve_argv`.
  CLI runs refuse a `.cmd` launcher because it would route the prompt through
  `cmd.exe`; use ACP or call the real executable.
- Interpreter: use `py -3.11` or `python` where `python3` is not on PATH. The
  generated hook commands use the interpreter that ran the installer.

## Quickstart

```sh
# 1. Choose models (interactive, or scripted); the model names are examples
python3.11 tools/model_setup.py --root /path/to/project --scope project
python3.11 tools/model_setup.py --root /path/to/project --scope project \
  --set codex.subagent=gpt-6-luna:max

# 2. Verify them (writes models.lock.json)
python3.11 tools/model_registry.py check --root /path/to/project

# 3. Install with registry-rendered Codex subagents (default) and a vault
python3.11 tools/install.py --target /path/to/project --platform codex --vault
# Also link the vault into a central Obsidian folder
python3.11 tools/install.py --target /path/to/project --vault-central ~/Obsidian/projects --dry-run

# 4. Check readiness and models
python3.11 tools/doctor.py --models --root /path/to/project --strict

# 5. Use the vault
python3.11 tools/vault.py search "auth decision" --root /path/to/project
python3.11 tools/vault.py inbox-add --agent worker --body "Finding ..." --root /path/to/project
```

`install.py --uninstall` removes installer-owned files and the managed
`.gitignore` lines. It never removes `.vault/` or `models.toml`.
