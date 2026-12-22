# Code navigation: grep or graph

## Purpose

Agents answer code questions with two tools: plain text search (grep) and a
code graph (callers, callees, impact). This document states when to use each,
how to call them, what the benchmark showed, and what they cannot do.

The canonical guidance for agents is `.agents/skills/auto-orchestrator/references/code-navigation.md`.
The graph itself is described in `docs/GRAPH.md`.

## The rule

- **Grep:** error-log text, exception messages, exact strings, config keys, a name already known in one file, any single-step lookup.
- **Graph:** who calls X, what X calls, what breaks if a signature changes, call chains across 3+ files, indirect impact, refactors.
- **Bug from a log:** grep the message, get the enclosing symbol, graph `callers` or `impact` on it, then read only the needed functions.
- **Switch:** if grep hits span more than about 3 files and you need the relationships, use graph.
- **Fallback:** if graph returns nothing (name not indexed, other language, dynamic call), use grep and say so. The graph is name-based: verify important graph results by reading the code.

## Consent

The graph is built only after the human agrees. An agent asks once (`unset`),
never builds on its own, and uses grep only if the answer is `never`. Grep needs
no graph and no consent. Details: `docs/GRAPH.md`, section "Consent".

## Command reference

```
python tools/code_graph.py --root DIR <command>
```

| Command | Purpose |
|---|---|
| `grep PATTERN [--regex] [--lang py\|ts\|js] [--limit N] [--no-tests]` | Text search. Literal by default. Needs no graph. |
| `find NAME` | Locate where a symbol is defined. |
| `callers NAME [--depth N]` | Symbols that call NAME. |
| `callees NAME [--depth N]` | Symbols that NAME calls. |
| `impact NAME_OR_PATH [--depth N]` | Callers at every level, including indirect ones. |
| `advise "QUESTION"` | Suggests which tool fits a question. |
| `consent --status \| --set project\|all\|never` | Read or store the consent answer. |
| `update [--if-consented]` | Build or refresh the graph incrementally. `--if-consented` does nothing unless consent is `project` or `all`. |
| `status` | Show graph state. |
| `symbols PATH` | List the symbols defined in one file. |
| `install-hook` / `uninstall-hook` / `hook-status` | Add, remove or check the managed block in the `post-commit` and `post-merge` hooks. `install-hook` needs consent first. |

`--json` on the query commands gives machine-readable output for scripts and other tools.

## Benchmark evidence

Setup: one private application repository of about 2,900 files. Two rounds of five
questions each. One Haiku worker used only grep and Read. A second Haiku worker
used a graph CLI. Token counts and times were measured by the harness.

| Round | Question type | Grep | Graph |
|---|---|---|---|
| 1 | Single-file | 70,378 tokens, 8 tool calls, about 25 s | 87,024 tokens, 22 tool calls, about 234 s |
| 2 | Cross-file | 98,192 tokens, 26 tool calls, about 58 s | 84,436 tokens, 11 tool calls, about 180 s |
| Total | | 168,570 tokens | 171,460 tokens |

Both workers answered all ten questions correctly. The graph also found
indirect callers that grep did not.

Limits of this evidence:

- One repository and ten questions.
- The graph in the benchmark was a different third-party tool
  (codebase-memory-mcp), not the graph in `tools/code_graph.py`.
- Both workers were Haiku.

Treat this as direction, not proof. The totals are about equal, so the benefit
of the graph is coverage of indirect callers and fewer tool calls on
cross-file questions, not lower token cost. Do not claim that `tools/code_graph.py`
is faster or cheaper than grep until it is measured on this project.

## How it is exposed

- **CLI:** `python tools/code_graph.py` as above.
- **MCP tools:** `code_grep` and `code_graph` exist in `tools/mcp_bridge.py`.
  `code_grep` needs no graph. `code_graph` supports `find`, `callers`, `callees`,
  `impact` and `advise`. After consent it refreshes the graph before each query.
  The MCP tool enforces consent; the CLI does not refresh by itself.
- **Platforms:** the installer ships this guidance for all five platforms: Codex,
  OpenCode, Antigravity, Cursor and Claude Code.
- **Tests:** platform checks are simulated contract and install tests in the
  repository style. No live IDE run is claimed.

## Limits

- Name-based resolution: same-named symbols in different modules can be
  confused. Edges are marked `exact` or `inferred`; ambiguous names stay
  unresolved. Confirm with `find`. Names resolve only inside one language
  family (Python; JS and TS together).
- Files that the installer put in a user project are not in the graph. `grep`
  still searches them.
- No type inference: calls through variables of unknown type, callbacks and
  dynamic dispatch may be missing.
- Python is parsed with the stdlib `ast` module.
- JavaScript and TypeScript need the optional tree-sitter install. Without it
  they are not in the graph; grep still works on them.
- Other languages are not in the graph. Use grep for them.
