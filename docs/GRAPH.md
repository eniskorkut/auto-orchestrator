# Code graph

A local graph of the code base (files, classes, functions, methods and the `defines`, `imports` and
`calls` edges between them) that agents query instead of grepping. It is a rebuildable cache, never a
source of truth.

## Decisions (accepted by the owner)

1. **Updated by a git hook plus an agent call.** Incremental: `post-commit`/`post-merge` hook and the
   agent before and after each task run `python tools/code_graph.py update`. No file-watcher process.
2. **Pluggable extractors over one SQLite store.** The shared contract is `tools/graph_types.py`.
   Each language has an extractor (`name`, `extensions`, `available()`, `extract(path, text)`); the
   core never parses code. A SCIP or LSP extractor can be added later without a schema change.
3. **First extractors:** Python (stdlib `ast`, `tools/graph_python.py`) and JS/TS
   (tree-sitter, `tools/graph_treesitter.py`, optional install).
4. **Every edge carries a confidence:** `exact` (read from the syntax) or `inferred` (resolved by name).
5. **Storage:** `.auto-orchestrator/graph/graph.db`, not in git. The vault gets summary notes only.
6. **Ask before building** (decided, not yet implemented): an agent must ask the human first, see
   "Consent" below.

## Use

```
python tools/code_graph.py --root . update            # incremental: unchanged files are skipped by sha256
python tools/code_graph.py --root . status [--json]
python tools/code_graph.py --root . callers NAME
python tools/code_graph.py --root . impact PATH [--depth N]
python tools/code_graph.py --root . symbols PATH
```

Skipped: `.git`, `node_modules`, `.auto-orchestrator`, `.vault`, `__pycache__`, venvs, `dist`, `build`,
any dot-directory, files over 1 MiB, binary files.

## JS/TS (optional)

```
python -m pip install --user tree-sitter tree-sitter-javascript tree-sitter-typescript
```

Without these, `update` still works and reports `tree-sitter-js: tree-sitter not installed`.
Verified on Windows 11 (tree-sitter 0.27.0, javascript 0.25.0, typescript 0.23.2): imports such as
`./utils/fmt.js` resolve to `fmt.ts`, and calls resolve to the defining method.

## Known limit: name-based resolution

A `calls` edge points to `sym:<name>`. The core resolves it only when exactly one node has that name;
with several candidates it stays unresolved instead of guessing. On this repository about two thirds of
the edges are unresolved for that reason (common names such as `get`, `run`, `main`).

## Consent (design, to implement)

The graph is built only after the human agrees. Whoever installs the project (a person or an agent) is
asked once, in the user's language:

> Build the code graph of this project so agents can find code faster?
> 1. Only this project (recommended)  2. Every project I open  3. No

- The answer is stored per project in `.auto-orchestrator/graph/consent.json` and, for "every project",
  globally in `~/.auto-orchestrator/graph-consent.json`.
- `python tools/code_graph.py consent --status` prints `unset | project | all | never`. An agent that
  sees `unset` asks the human and never builds on its own; in a non-interactive run it returns the
  open question and stops (same rule as grill-me).
- The git hook is installed only after consent, and only by an explicit `install-hook` command.
