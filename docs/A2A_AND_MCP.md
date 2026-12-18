# A2A and MCP: how IDE agents reach the orchestrator

## Layers

| Layer | Question it answers | Where |
|---|---|---|
| MCP (stdio) | How does an IDE agent (Codex, OpenCode, Antigravity, Cursor, Claude Code) call us? | `tools/mcp_bridge.py serve` |
| A2A (loopback HTTP) | Which verified agent gets the work, and what is its status? | `tools/a2a_gateway.py`, client in `tools/a2a_protocol.py` |
| ACP | How is a CLI driven once a task starts? | `tools/acp_client.py`, `tools/agent_runner.py` |

A2A is a local protocol here, not a network service: agents on this machine talk
to the gateway on 127.0.0.1. MCP is how an IDE agent triggers that flow.

## Security model

- The gateway binds 127.0.0.1 (or `localhost`). A non-loopback `--host` is refused
  unless `--allow-remote` is passed, and even then a token is still required.
- Bearer token: generated per run, written to `~/.auto-orchestrator/a2a/token`
  with mode 0600 on POSIX. `token` prints the path, never the token.
- Host and Origin headers are checked against the loopback names (DNS rebinding guard).
- Delegation depth: `metadata.ao_depth` is enforced against `--max-depth`
  (default 2). The MCP bridge sends `AO_A2A_DEPTH` as the current depth.
- Concurrency: at most `--max-concurrent` tasks run (default 3); extra tasks queue.
- Each task has `--task-timeout` seconds (default 1800) before it is marked failed.
- The bridge never auto-starts the gateway and never runs `mcp add` unless `--apply`.

## Start, stop, status

```
python tools/a2a_gateway.py serve --root <project> [--max-concurrent 3] [--max-depth 2]
python tools/a2a_gateway.py status --json
python tools/a2a_gateway.py stop
python tools/a2a_gateway.py token        # prints the token file path
```

State lives in `~/.auto-orchestrator/a2a/gateway.json` (url, pid). The bridge
discovers the gateway from that file and returns a `start:` hint when it is missing.

## MCP tools (server name `auto-orchestrator`)

`list_agents`, `delegate`, `task_status`, `cancel_task`, `vault_search`,
`vault_note`, `inbox_add`, `models_status`. Outputs are compact: long results are
truncated to 4000 characters with a `truncated` flag. Tool failures are returned as
results with `isError: true`, not as JSON-RPC errors.

Environment read by the bridge: `AO_PLATFORM` (caller id), `AO_AGENT` (inbox author,
default `mcp-client`), `AO_A2A_DEPTH` (current delegation depth, default 0).

## Registration (dry run by default)

```
python tools/mcp_bridge.py register --platform all --root <project>            # print only
python tools/mcp_bridge.py register --platform codex --root <project> --apply  # run it
python tools/mcp_bridge.py unregister --platform cursor --root <project> --apply
```

| Platform | What `--apply` does |
|---|---|
| codex | `codex mcp add --env AO_PLATFORM=codex auto-orchestrator -- <cmd>` (global `~/.codex/config.toml`) |
| opencode | `opencode mcp add ...` in the project dir; unregister is manual (no `remove` subcommand here) |
| antigravity | `agy mcp add --env ... auto-orchestrator -- <cmd>` |
| cursor | merges `<root>/.cursor/mcp.json` (other servers kept, atomic write) |
| claude | `claude mcp add --scope project ...` if `claude` is on PATH, else merges `<root>/.mcp.json` |

`<cmd>` is `<python> <abs path>/tools/mcp_bridge.py serve --root <abs root>`.
Invalid existing JSON is reported and left untouched.

## Troubleshooting

- "A2A gateway not running": start it with the command above, then retry.
- "depth ... exceeds the limit": the delegation chain is too deep; do the work locally.
- `isError` with `A2A error -32001`: the task id is unknown to the running gateway.
- Platform does not list the server: run `register ... --apply` again and restart the IDE.
- Windows: no shell is used, so `.cmd` shims are resolved with `shutil.which`.
  If a platform CLI still fails to start, check the command with `where <name>`.
- Manual protocol check: run `python tools/mcp_bridge.py serve --root <project>` and
  send one JSON-RPC line per request on stdin (`initialize` first).

## Verification

`python3.11 -m unittest tests.test_mcp_bridge -v`. Tests use temp directories, a
real in-process gateway with fake registry and executor, and injected runners
for registration. No real model or user config is used.
