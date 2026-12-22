# Code navigation: grep or graph

Use `tools/code_graph.py` for code navigation. Two tools exist and they answer
different questions. Pick by the question, not by habit.

## Decision rule

- **Grep:** error-log text, exception messages, exact strings, config keys, a
  name already known in one file, any single-step lookup. Grep needs no graph.
- **Graph:** who calls X, what X calls, what breaks if a signature changes,
  call chains across 3+ files, indirect impact, refactors.
- **Bug from a log:** grep the message, get the enclosing symbol, graph
  `callers` or `impact` on it, then read only the needed functions.
- **Switch:** if grep hits span more than about 3 files and you need the
  relationships between them, use graph.
- **Fallback:** if graph returns nothing (name not indexed, other language,
  dynamic call), use grep and say so. The graph is name-based: verify
  important graph results by reading the code.

## Consent before the graph

An agent never builds the graph before the human agrees.

1. Run `python tools/code_graph.py --root . consent --status` before any graph command.
2. If it prints `unset`, ask the human once, in their language:
   "Build the code graph of this project so agents can find code faster?
   1. Only this project (recommended)  2. Every project I open  3. No"
   In a non-interactive run, do not ask: return the open question and stop.
3. If it prints `never`, use grep only.
4. After consent (`project` or `all`), run `update` so the graph is current. Then ask the human:
   "Refresh the code graph at each commit?" If yes, run `install-hook`; if no, do not install it.
   The hook runs `update --if-consented` after each commit and merge. It keeps the existing hook
   content. `uninstall-hook` removes it; `hook-status` shows whether it is installed.
   Run `update` again before and after a task when the hook is not installed.

Set the answer with `consent --set project|all|never`.

## Decision table

| Question | Use | Command |
|---|---|---|
| Where does this error message come from? | grep | `grep "exact message"` |
| Which function contains this line? | grep, then read | `grep PATTERN --lang py` |
| Where is symbol X defined? | graph | `find NAME` |
| Who calls X? | graph | `callers NAME` |
| What does X call? | graph | `callees NAME` |
| If I change X's signature, what breaks? | graph | `impact NAME --depth 3` |
| Config key or string literal in the repo | grep | `grep "key" --no-tests` |
| Single-file question, name already known | grep or Read | `grep NAME` |
| Refactor: every indirect caller | graph | `impact NAME --depth N` |

## Commands

All commands use the same form:

```
python tools/code_graph.py --root DIR <command>
```

- `grep PATTERN [--regex] [--lang py|ts|js] [--limit N] [--no-tests]`: text
  search. Literal by default; `--regex` for patterns. Needs no graph.
- `find NAME`: locate where a symbol is defined.
- `callers NAME [--depth N]`: symbols that call NAME, up to N levels.
- `callees NAME [--depth N]`: symbols that NAME calls, up to N levels.
- `impact NAME_OR_PATH [--depth N]`: callers at every level, including indirect
  ones. Use this before changing a signature.
- `advise "QUESTION"`: suggests which tool fits a question. It does not answer
  the question.
- `symbols PATH`: list the symbols defined in one file.
- `consent --status | --set project|all|never`: read or store the consent answer.
- `update`: build or refresh the graph incrementally (unchanged files are skipped).
  `update --if-consented` does nothing unless consent is `project` or `all`.
- `status`: show graph state.
- `install-hook`, `uninstall-hook`, `hook-status`: manage the commit hook block
  (`post-commit` and `post-merge`). Run `install-hook` only after consent and only
  on the human's yes.

The MCP tools `code_grep` and `code_graph` offer the same searches to IDE agents.
`code_graph` refreshes the graph itself after consent; the CLI does not.

Add `--json` to a query command when another tool or script will parse the output.

## Worked examples

### 1. Single-step lookup (grep)

Question: a log shows `ConfigError: missing key 'api_base'`. Where is it raised?

```
python tools/code_graph.py --root . grep "missing key 'api_base'"
```

One grep hit in one file, then read that function. Graph adds nothing here.

### 2. Change impact (graph)

Question: I want to change `parse_config(path)` to take a `Settings` object.
Which callers break, including callers of callers?

```
python tools/code_graph.py --root . consent --status
python tools/code_graph.py --root . update
python tools/code_graph.py --root . find parse_config
python tools/code_graph.py --root . impact parse_config --depth 3
```

`find` confirms the definition. `impact` lists direct and indirect callers in
one query. Read each listed caller before changing it. If two same-named
functions exist, check the `find` output to confirm which one is meant.

### 3. Bug from a log (grep, then graph)

Question: the log says `Timeout waiting for worker lease`. Why does the lease
expire, and who is involved?

```
python tools/code_graph.py --root . grep "Timeout waiting for worker lease"
python tools/code_graph.py --root . callers renew_lease --depth 2
```

Grep finds the message in `supervisor.py`. It sits in `wait_for_lease`, so that
is the enclosing symbol. `callers` on `wait_for_lease` (or on the function that
renews the lease) shows the chain across files. Read only those functions, not
the whole package.

## Limits

- Name-based resolution: a call is matched by name. Edges are marked `exact`
  (read from the syntax) or `inferred` (resolved by name). A name with several
  candidates stays unresolved instead of being guessed, so some edges are
  missing on common names such as `get`, `run` or `main`. Confirm with `find`.
- No type inference: calls made through variables of unknown type, callbacks,
  and dynamic dispatch may be missing.
- Python is parsed with the stdlib `ast` module.
- JavaScript and TypeScript need the optional tree-sitter install in a dedicated venv, because
  `pip install --user` fails on Homebrew and uv Pythons (PEP 668):
  `python3 -m venv ~/.auto-orchestrator/graph-venv` then
  `~/.auto-orchestrator/graph-venv/bin/python -m pip install tree-sitter tree-sitter-javascript tree-sitter-typescript`
  (Windows: `py -3.11 -m venv "$HOME\.auto-orchestrator\graph-venv"`, then `Scripts\python.exe`).
  Run `update` and `install-hook` with that Python. A Python without tree-sitter keeps the last indexed
  JS/TS data and reports that those files were not refreshed. See `docs/GRAPH.md`.
- Other languages are not in the graph. For them, use grep.
- Benchmark evidence is limited; see `docs/CODE_NAVIGATION.md`.
