# Code graph

A local graph of the code base (files, classes, functions, methods and the `defines`, `imports` and
`calls` edges between them) that agents query instead of grepping. It is a rebuildable cache, never a
source of truth.

## Decisions (accepted by the owner)

1. **Updated by a git hook plus an agent call.** Incremental: the optional `post-commit`/`post-merge`
   hook and the agent before and after each task run `python tools/code_graph.py update`. No file-watcher
   process.
2. **Pluggable extractors over one SQLite store.** The shared contract is `tools/graph_types.py`.
   Each language has an extractor (`name`, `extensions`, `available()`, `extract(path, text)`); the
   core never parses code. A SCIP or LSP extractor can be added later without a schema change.
3. **First extractors:** Python (stdlib `ast`, `tools/graph_python.py`) and JS/TS
   (tree-sitter, `tools/graph_treesitter.py`, optional install).
4. **Every edge carries a confidence:** `exact` (read from the syntax) or `inferred` (resolved by name).
5. **Storage:** `.auto-orchestrator/graph/graph.db`, not in git. The vault gets summary notes only.
6. **Ask before building:** an agent must ask the human first. See "Consent" below.

## Use

```
python tools/code_graph.py --root . update                  # incremental: unchanged files are skipped by sha256
python tools/code_graph.py --root . update --if-consented   # does nothing unless consent is project or all
python tools/code_graph.py --root . status [--json]
python tools/code_graph.py --root . callers NAME
python tools/code_graph.py --root . impact PATH [--depth N]
python tools/code_graph.py --root . symbols PATH
python tools/code_graph.py --root . consent --status | --set project|all|never
python tools/code_graph.py --root . install-hook | uninstall-hook | hook-status
```

The full command list is in `docs/CODE_NAVIGATION.md`.

Skipped: `.git`, `node_modules`, `.auto-orchestrator`, `.vault`, `__pycache__`, venvs, `dist`, `build`,
any dot-directory, files over 1 MiB, binary files. Files that the installer put in a user project
(the list in `.auto-orchestrator/install-manifest.json`) are not in the graph. `grep` still searches them.

## Refresh

- **MCP tool `code_graph`:** after consent (`project` or `all`) the tool runs an incremental `update`
  before each query. With consent `unset` it builds nothing and returns the open question. With `never`
  it builds nothing.
- **CLI:** the CLI does not refresh by itself. Run `update` by hand, or install the commit hook (below).
- **Commit hook (optional):** `install-hook` writes a managed block into `post-commit` and `post-merge`.
  The block runs `update --if-consented`. Existing hook content is kept. The command needs consent first
  and is installed only by this explicit command. `uninstall-hook` removes the managed block; `hook-status`
  shows whether it is there.
- The hook runs in the foreground, so a commit waits for the update. On this 360-file repository an
  update with no changes takes about 1.4 s.

## JS/TS (optional)

Homebrew, uv and other system-managed Pythons refuse `pip install --user` (PEP 668,
`externally-managed-environment`). Use a dedicated virtual environment instead.

macOS / Linux:

```
python3 -m venv ~/.auto-orchestrator/graph-venv
~/.auto-orchestrator/graph-venv/bin/python -m pip install tree-sitter tree-sitter-javascript tree-sitter-typescript
```

Windows (PowerShell):

```
py -3.11 -m venv "$HOME\.auto-orchestrator\graph-venv"
& "$HOME\.auto-orchestrator\graph-venv\Scripts\python.exe" -m pip install tree-sitter tree-sitter-javascript tree-sitter-typescript
```

Run `update` and `install-hook` with that Python. The hook records the Python that installed it and
tries it first. Register the MCP bridge with the same Python (add `--apply` to run it):

```
~/.auto-orchestrator/graph-venv/bin/python tools/code_graph.py --root <project> update
~/.auto-orchestrator/graph-venv/bin/python tools/code_graph.py --root <project> install-hook
~/.auto-orchestrator/graph-venv/bin/python tools/mcp_bridge.py register --platform <IDE> --root <project> --python ~/.auto-orchestrator/graph-venv/bin/python
```

A Python without tree-sitter keeps the last indexed JS/TS data and reports that those files were not
refreshed. Without tree-sitter at all, `update` still works and reports `tree-sitter-js: tree-sitter not installed`.
Verified on macOS (Darwin 27.3, Python 3.15, tree-sitter 0.27.0, javascript 0.25.0, typescript 0.23.2) and on
Windows 11 (tree-sitter 0.27.0, javascript 0.25.0, typescript 0.23.2): imports such as
`./utils/fmt.js` resolve to `fmt.ts`, and calls resolve to the defining method.

## Known limit: name-based resolution

A `calls` edge points to `sym:<name>`. The core resolves it only when exactly one node has that name;
with several candidates it stays unresolved instead of guessing. Names resolve only inside one language
family: Python with Python, and JS and TS together. A JS call never resolves to a Python function.

`status` splits the unresolved edges into two groups:

- **external:** calls to builtins and libraries. This is the normal case, and most unresolved edges are
  in this group.
- **ambiguous:** the name has several candidates in the project. Check these with `find`.

## Consent

The graph is built only after the human agrees. Whoever installs the project (a person or an agent) is
asked once, in the user's language:

> Build the code graph of this project so agents can find code faster?
> 1. Only this project (recommended)  2. Every project I open  3. No

- The answer is stored per project in `.auto-orchestrator/graph/consent.json` and, for "every project",
  globally in `~/.auto-orchestrator/graph-consent.json`. The home directory can be changed with the
  `AUTO_ORCHESTRATOR_HOME` environment variable.
- `python tools/code_graph.py consent --status` prints `unset | project | all | never`. An agent that
  sees `unset` asks the human and never builds on its own. In a non-interactive run it returns the
  open question and stops (same rule as grill-me).
- `consent --set project|all|never` stores the answer. `never` means grep only.
- The plain CLI `update` run by hand does not check consent. `update --if-consented` does nothing unless
  consent is `project` or `all`. The commit hook uses this form.
- The git hook is installed only after consent, and only by an explicit `install-hook` command.
