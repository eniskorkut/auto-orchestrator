# Install Auto-Orchestrator with your AI agent

This file is for the AI agent. The user gave you this file so you install Auto-Orchestrator into
their project. Do the setup with the commands below. Do not ask the user to run `setup.cmd`,
`setup.ps1` or `setup.sh`.

Talk to the user in the user's language. Keep commands, flags and file names in English.

## Placeholders

- `<AO_ROOT>`: absolute path of the folder that holds this file (the folder with `tools/`).
- `<PROJECT>`: absolute path of the user's project folder.
- `<IDE>`: one of `claude`, `codex`, `opencode`, `antigravity`, `cursor`.
- `python`: the Python command that passed the preflight (`py -3.11` or `python`).

Always quote paths with `"..."`.

## 1. Rules

1. Ask one question at a time. Give the recommended option first. Wait for the answer.
2. Never guess an answer. If the answer is not clear, ask again.
3. Run every dry run first. Summarize it for the user: the file count and the shared files that
   change (`AGENTS.md`, `CLAUDE.md`, `.gitignore`). For a `claude` install, also say that
   `.claude/settings.local.json` gets four observation hooks. Ask for a yes before the real run.
4. Never sign in for the user. Never type, read, store or print a password, token or API key.
5. Never overwrite a file the user changed. Never use `--force-generated` without a clear yes.
   A user's own `.codex/config.toml` is never overwritten. See
   [Codex only: ask about the subagent settings](#codex-only-ask-about-the-subagent-settings).
6. Do not run the setup wizard (`setup.cmd`, `setup.ps1`, `setup.sh`) or `tools/model_setup.py`.
   They need an interactive terminal.
7. Do not install anything, with one exception: Obsidian, and only after a yes to question 4 (see
   [AI_OBSIDIAN.md](AI_OBSIDIAN.md)). If Python 3.11+ or git is missing, show the official page and stop.
8. If a command fails, stop. Show the exact error text and the step. Do not try other fixes.
   One exception: the Codex subagent question in
   [Codex only: ask about the subagent settings](#codex-only-ask-about-the-subagent-settings).
9. Run `--apply`, `--uninstall` and `consent --set` only after the matching yes.

## 2. Preflight (read only)

Windows PowerShell 5.1 (run in the project's PowerShell):

```
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if ($LASTEXITCODE -eq 0) { "python ok" } else { "python 3.11+ missing" }
git --version
foreach ($c in 'codex','opencode','agy','agent','claude') { if (Get-Command $c -ErrorAction SilentlyContinue) { "$c found" } else { "$c not found" } }
```

macOS, Linux or Git Bash:

```
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" && echo "python ok"
git --version
for c in codex opencode agy agent claude; do command -v "$c" >/dev/null && echo "$c found" || echo "$c not found"; done
```

On Windows, first run `py -3.11 --version`. If it works, use `py -3.11` in place of `python` in every
later command. Otherwise keep `python`. `agy` is Antigravity. `agent` is the Cursor CLI.

If Python 3.11+ or git is missing, show the user https://www.python.org/downloads/ or
https://git-scm.com/downloads and stop. A missing IDE CLI does not block the install. Say that the
CLI is needed later for model checks and MCP registration. Official install pages: [KURULUM.md](KURULUM.md), section 2 (in Turkish, with the same links).

## 3. Questions (one at a time, in this order)

1. **Project folder.** Recommended: the folder you are working in now. Stop if it does not exist.
2. **IDE.** Options: Claude Code, Codex, OpenCode, Antigravity, Cursor. Recommended: the IDE you run in
   now. For two IDEs, run step 4 once per IDE.
3. **Vault.** "Create the `.vault` project memory (decisions, tasks, notes)?" Recommended: yes.
4. **Obsidian (optional).** "Show the project notes in Obsidian? It installs Obsidian if it is missing
   and adds this project to one projects folder that Obsidian opens." Recommended: yes. If yes, follow
   [AI_OBSIDIAN.md](AI_OBSIDIAN.md) after step B. If no, skip it.
5. **Models.** "Keep the IDE's default models?" Recommended: yes. If no, tell the user to run
   `python "<AO_ROOT>/tools/model_setup.py" --root "<PROJECT>" --scope project` in their own terminal.
6. **MCP bridge.** "Register the MCP bridge in <IDE>? It changes that IDE's configuration and lets its
   agent call `code_grep` and `code_graph`." Recommended: no. It can be done later.
7. **Graph consent.** Ask this text exactly:
   > Build the code graph of this project so agents can find code faster?
   > 1. Only this project (recommended)  2. Every project I open  3. No
8. **Commit hook.** Ask only if question 7 is 1 or 2 and the project is a git repository: "Refresh the
   graph at each commit and merge?" Say that each commit then waits for the update (about 1.4 s on a
   360-file repository with no changes). Recommended: no.

## 4. Steps

Run A and B for each IDE, with the same `--vault` choice in every call.

### A. Dry run (writes nothing)

```
python "<AO_ROOT>/tools/install.py" --target "<PROJECT>" --platform <IDE> --skip-models [--vault] --dry-run
```

Add `--vault` only if question 3 is yes. Expected: exit code 0 and a last line that starts with
`DRY RUN` and says that no files were written. Show the summary and wait for a yes.

### Codex only: ask about the subagent settings

**When.** The IDE is `codex` and the dry run (step A) stops with `INSTALL ERROR: Existing Codex config`.
This means the user has their own `.codex/config.toml`. This is the one exception to rule 8: do not
stop with only the error. Ask the user the question below.

The same question applies to a global install (`tools/install_global.py --platform codex`). Its file is
`~/.codex/config.toml`. Its error starts with `INSTALL ERROR: Existing Codex config requires manual subagent settings`.
Use the path from that error message as `<CONFIG PATH>`.

**Ask.** Never decide this alone and never skip it silently. Ask this text, translated to the user's
language. Take the values from the error message:

> Your Codex config has no setting for subagents. The model settings ask for <MODEL> with <EFFORT> effort. Without it, subagents use your main Codex model and effort. Should I add it to <CONFIG PATH>?
> 1. Yes, make a backup and add only these lines (recommended)  2. No, leave my config as it is

If there is no effort, leave that part out. If the file already has another subagent model or effort,
say which one and ask whether to replace it. Then list "No" first and mark it as recommended.

**On 1 (yes).**

1. Copy the file to `config.toml.bak-<YYYYMMDD-HHMMSS>` in the same folder.
2. Add the lines from the error message to the existing `[agents]` table. If there is no `[agents]`
   table, add one at the end of the file. Never write a second `[agents]` header. If a subagent setting
   already exists, change only its value. Change no other line, not `model` and not `model_reasoning_effort`.
3. The file can hold secrets. Do not print it. Show the user only the lines you added.
4. Check the file:
   ```
   python -c "import sys,tomllib; tomllib.load(open(sys.argv[1],'rb')); print('config ok')" "<CONFIG PATH>"
   ```
   Expected: `config ok`. On an error, copy the backup back over the file, stop, and show the error text.
5. Run step A again (the dry run). Ask for a yes before step B.

**On 2 (no).** Add `--codex-model inherit` to the dry run and the real run (for a global install, to
`tools/install_global.py --platform codex --codex-model inherit`). The file is not changed.

**Subagents switched off.** If `[agents]` has `enabled = false`, tell the user that subagents are
switched off in Codex. Do not change it without a yes.

### B. Real run (after a yes)

```
python "<AO_ROOT>/tools/install.py" --target "<PROJECT>" --platform <IDE> --skip-models [--vault]
```

Expected: exit code 0 and the last line `Installed. Restart your client/session if it does not discover the skill.`
If a line starts with `INSTALL ERROR:`, stop and report it.

For `claude`, the installer also adds four hooks (`SessionStart`, `SubagentStart`, `SubagentStop`,
`SessionEnd`) to `.claude/settings.local.json` for the dashboard Office view. The user's other
settings stay. If that file is not valid JSON, the installer stops with `INSTALL ERROR:` and changes
nothing; report it to the user.

### C. MCP bridge (only if question 6 is yes)

Dry run first. It prints the command and changes nothing:

```
python "<AO_ROOT>/tools/mcp_bridge.py" register --platform <IDE> --root "<PROJECT>"
```

Show the command to the user. On a yes, run the same command with `--apply`. This changes the IDE
configuration: Codex writes its global config, Claude Code runs `claude mcp add` (or merges
`.mcp.json`), Cursor merges `.cursor/mcp.json`. Tell the user which one changed.

### D. Graph consent (always, from question 7)

```
python "<AO_ROOT>/tools/code_graph.py" --root "<PROJECT>" consent --set project
```

Use `--set all` for answer 2 (this also writes a file in the user's home folder) and `--set never`
for answer 3. Expected: the stored value is printed (`project`, `all` or `never`).

### E. Build the graph (answers 1 and 2 only)

```
python "<AO_ROOT>/tools/code_graph.py" --root "<PROJECT>" update
```

Expected: exit code 0 and a line such as `scanned N, changed N, ... errors 0`.

### F. Commit hook (only if question 8 is yes, after step D and B)

```
python "<AO_ROOT>/tools/code_graph.py" --root "<PROJECT>" install-hook --dry-run
python "<AO_ROOT>/tools/code_graph.py" --root "<PROJECT>" install-hook
python "<AO_ROOT>/tools/code_graph.py" --root "<PROJECT>" hook-status
```

Expected: `hook-status` shows `installed` for `post-commit` and `post-merge`. The hook runs the
project's `tools/code_graph.py`, so step B must be done first.

## 5. Verification

```
python "<AO_ROOT>/tools/doctor.py" --root "<PROJECT>"
```

Expected: exit code 0. The JSON has `"missing": []` and the `platforms` list. The last lines are
`READY FOR MANUAL IDE SMOKE TEST` and `Does not prove live delegation, actual model, or benchmark speedup.`
If the last line is `MISSING INSTALLED FILES` (exit code 1), list the missing paths and stop.

If the IDE is `claude`, check the hooks (the settings file is not in the manifest, so doctor does not check it):

```
python -c "import json,sys; print(sorted(json.load(open(sys.argv[1])).get('hooks',{})))" "<PROJECT>/.claude/settings.local.json"
```

Expected: a list that contains `'SessionEnd', 'SessionStart', 'SubagentStart', 'SubagentStop'`.
Other keys in the list (for example `'PreToolUse'`) belong to the user and are fine.

If question 3 was yes: `python "<AO_ROOT>/tools/vault.py" --root "<PROJECT>" list` exits 0 and prints
`no notes` in a new vault.

If question 7 was 1 or 2: `python "<AO_ROOT>/tools/code_graph.py" --root "<PROJECT>" status` prints
`files N, nodes N, edges N, unresolved N (external N, ambiguous N)`. If question 7 was 3, no graph
exists and `status` exits 1 with `no code graph`. That is correct.

## 6. What to tell the user at the end

- Restart the IDE, or open a new chat session, so it finds the skill.
- Daily use needs no terminal. Write requests in the IDE chat as usual, for example "add feature X".
  The agent reads `CLAUDE.md` or `AGENTS.md` and the skill, and runs the vault and graph commands itself.
- The IDE session where the user writes is the Lead (orchestrator). It plans, checks results and starts
  the Workers (subagents).
- For Codex, tell the user which subagent model and effort is active, or that subagents use the main
  Codex model. Use `.auto-orchestrator/models.toml` or the user's own `config.toml` to tell which one.
- The dashboard is optional: `python "<AO_ROOT>/tools/dashboard.py" --root "<PROJECT>" --open`.
- Installing does not test a live IDE. The doctor check only checks that the files exist.

## 7. Uninstall (only on a clear request)

Remove the hook first if it was installed: `python "<AO_ROOT>/tools/code_graph.py" --root "<PROJECT>" uninstall-hook`.

```
python "<AO_ROOT>/tools/install.py" --target "<PROJECT>" --uninstall --dry-run
python "<AO_ROOT>/tools/install.py" --target "<PROJECT>" --uninstall
```

For `claude`, the four hooks are removed from `.claude/settings.local.json`; the other settings stay.
Run the real command only after a yes. Expected: `removed` lines and the last line
`Uninstalled project-local files recorded in the install manifest.` `.vault/` and the graph cache in
`.auto-orchestrator/graph/` stay. Delete the graph folder only if the user asks, after asking first,
because it cannot be undone.
