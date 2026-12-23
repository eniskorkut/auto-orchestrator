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

## Permission modes (ACP)

When an ACP agent asks permission for a tool call, the client decides from the gateway's
permission mode. The mode is set once when the gateway starts (`serve --permissions read|edit|full`,
default `edit`). A request cannot raise it: `metadata` is ignored for this setting.

| Mode | Allowed without asking | Asks a human | Denied |
|---|---|---|---|
| `read` | read, search, fetch, think | nothing | everything else (edit, move, delete, execute, unknown or missing kinds) |
| `edit` (default) | read kinds; edit and move when every path is inside the session cwd | execute; delete; edit or move outside the cwd or with no usable path; unknown or missing kinds | nothing else |
| `full` | read kinds; execute and other kinds; edit, move and delete inside the cwd | edit, move or delete outside the cwd or with no usable path | missing kind |

**Protected paths are never offered.** `.git`, `.vault/decisions`, `.vault/tasks` and
`.auto-orchestrator` are protected at any depth under the cwd (case-insensitive path components,
symlinks resolved). Agents may read them, but any other request that names one is denied in every
mode and no human is asked. Agent file writes to these paths are refused as well. In `read` mode agent file
writes are disabled.

Paths are resolved before any check: each path the request names (locations, diff content and
`rawInput.Path`) is resolved against the session cwd with symlinks followed.

The client always answers `allow_once` or `reject_once`, never `allow_always`.

## Human approvals

A request that the mode cannot decide alone (the "asks a human" column) becomes an approval:

1. The task moves to `TASK_STATE_INPUT_REQUIRED` with a status text such as
   `waiting for approval: execute (python3 -m unittest)`. It still counts as running and can be cancelled.
2. The approval is listed by `GET /admin/approvals` (oldest first, pending only).
3. A human answers in the dashboard: run `python tools/dashboard.py --root <root> --open` from this
   repository and open "Permission requests" (the shield button in the top toolbar). The copy placed by the
   global installer cannot reach the gateway. The dashboard relays the answer to
   `POST /admin/approvals/<id>`. Only `allow` lets the action run. Any other
   outcome is a denial.
4. When the task's last pending approval is answered, the state returns to `TASK_STATE_WORKING`.

Defaults and limits:

- `serve --approval-timeout SECONDS` (default 300). An approval with no answer in time is denied, and
  the task's final status says `approval timed out for <kind>: <command or title>`.
  `0` turns approvals off: every request that would ask is denied at once.
- Several approvals can be pending for one task. Cancelling the task, finishing it, or shutting the
  gateway down denies its pending approvals, so no agent thread stays blocked.
- A blocking SendMessage returns on `INPUT_REQUIRED` as well as on terminal states. An SSE stream
  stays open until the task is terminal.
- Every decision (allow, deny or timeout) is written to the vault log with the agent, kind, title
  and outcome.
- The approval shows the kind, title, command (cut at 4000 characters), the paths, the reason
  (`command`, `delete`, `outside_project` or `other`) and the diff. Each diff text is cut at 20000
  characters and at most 20 diffs are sent; a cut diff has `truncated: true`.

HTTP contract (bearer token required, same Host and Origin checks as the other routes, not part of A2A):

- `GET /admin/approvals` returns `{"approvals": [...], "timeout_seconds": N, "root": "..."}`. Each
  approval has `id`, `task_id`, `vault_task_id`, `agent` (`platform.role`), `platform`, `role`,
  `created_at`, `expires_at`, `kind`, `title`, `command`, `command_truncated`, `paths`, `reason`,
  `outside_project` and `diff`.
- `POST /admin/approvals/<id>` with `{"decision": "allow"|"deny"}` returns
  `{"id", "decision", "status": "resolved"}`. Errors are `{"error": "..."}`: 400 for a bad body or
  decision, 401 without the token, 404 for an unknown id, 409 when the approval is already decided or
  has expired. The body limit is 1 MiB (413 above it).
- Decisions are single use and race safe: of two concurrent posts for one id, one gets 200 and the
  other 409. The gateway remembers the last 512 resolved ids for the 409.
- There is no approve tool in MCP. An agent cannot approve its own request.

Limits, stated plainly:

- This is a request-level gate with human answers, not a sandbox. Agents that never send
  permission requests are not restricted by it. OpenCode's isolated config (the default) asks for
  `edit`, `bash` and `external_directory`, so its edits and commands reach this gate. With
  `isolate` turned off, the user's own opencode config applies and may not ask. Codex has its own
  sandbox, described in the next limit.
- `fs/write_text_file` outside the session cwd stays refused by the client even after an approval.
- Codex runs over ACP when `npx` is on PATH (the default `auto` transport). `npx -y` downloads
  `@agentclientprotocol/codex-acp` from npm on first use. The adapter starts in `read-only` (`read`) or
  `workspace-write` (`edit`) mode and must report that mode after session/new; if it does not, the task
  fails before the prompt is sent. In `edit`, Codex writes freely inside the project folder and a private
  temp folder; anything outside the project, and network access, asks on the approval screen. In `read`,
  Codex is read-only. `full` uses the user's own Codex settings. Without `npx` the CLI transport applies
  the same read-only and workspace-write limits, but asks nothing: a blocked action simply fails for
  Codex. In workspace-write Codex cannot write to `.git`, so it cannot commit. Files inside the project,
  such as `.vault/` notes, are not protected from it. This limit was tested on native Windows 11 on 2026-12-21 with Codex 0.175.0: Test A (inside the project) wrote its file, Tests B and C (outside the project, and read-only mode) did not. Results: [WINDOWS.md](WINDOWS.md), test status table. An older Codex version was reported to block writes inside the project
  there as well ([openai/codex#34958](https://github.com/openai/codex/issues/34958), closed). Other CLIs do not enforce the mode; a non-default
  mode adds a warning. If the adapter ends a turn as cancelled after a denial, with no cancel requested,
  the task fails with `agent was denied permission for: ...`; it is not reported as cancelled.
- Claude runs over ACP when `npx` is on PATH. The adapter starts in its `auto` mode, where Claude approves
  its own tool calls and never asks this gate. After the model and effort are set, the task switches the
  session to manual (`default`) mode and checks that the adapter reports it; if the switch fails or is not
  reported, the task fails before the prompt is sent. Even in manual mode Claude Code runs read-only commands
  without asking, and it still honours `permissions.allow` rules in the user's or the project's Claude
  settings, so this is a request gate, not a sandbox. The Claude CLI transport (`claude -p`) refuses edits and
  commands because nobody can answer, so it is of little use for coding tasks.
- A denied request is listed in the result as `permission_denials`. If the agent then produces no
  text, the task fails with `agent was denied permission for: ...`. If it produces text, the task
  completes and the denial is in the status message.
- Approvals are held in memory. A gateway restart denies every pending approval.
- A process running as the same OS user can read the gateway token file (mode 0600 on POSIX) and
  so can call the admin routes. The token only stops other users and remote hosts.

## Start, stop, status

```
python tools/a2a_gateway.py serve --root <project> [--max-concurrent 3] [--max-depth 2] [--permissions edit] [--approval-timeout 300]
python tools/a2a_gateway.py status --json
python tools/a2a_gateway.py stop
python tools/a2a_gateway.py token        # prints the token file path
```

State lives in `~/.auto-orchestrator/a2a/gateway.json` (url, pid). The bridge
discovers the gateway from that file and returns a `start:` hint when it is missing.

## MCP tools (server name `auto-orchestrator`)

`list_agents`, `delegate`, `task_status`, `cancel_task`, `vault_search`,
`vault_note`, `inbox_add`, `models_status`, `code_grep`, `code_graph`.

Tool results are plain text in `content`, which is what the IDE shows the model. Machine data (task id, state, counts, consent) is under `_meta` (key `auto-orchestrator/data`). `structuredContent` is never sent: Claude Code shows the model only `structuredContent` when it is present, so a text answer next to it was lost.

`code_grep` searches project text (literal by default) and reports the enclosing symbol. It needs no
graph. `code_graph` takes `action` = `find`, `callers`, `callees`, `impact` or `advise`. It needs the
human's graph consent. While consent is `unset` it builds nothing and returns the question; with `never`
it builds nothing. After consent it refreshes the graph before each query. See
[CODE_NAVIGATION.md](CODE_NAVIGATION.md).

Outputs are compact: long results are
truncated to 4000 characters with a `truncated` flag. Tool failures are returned as
results with `isError: true`, not as JSON-RPC errors.

`delegate` sends one Worker task (`to` = `<platform>.subagent`) with `goal`, `files`,
and the brief fields `docs` (Markdown the Worker reads first; for vault decisions, accepted ones only: an open or replaced decision is refused), `acceptance`,
`tests` (lists) and `e2e` (one E2E scenario, string). `e2e` is required for
`<platform>.subagent`; `none: <reason>` is allowed for docs or read-only work. The
string is limited to 600 characters, and a bare `none` without a reason is refused.
While the task runs, its result shows `E2E: pending`.
The result reports the E2E status: `passed`, `failed`, `not_run` (the task ended
without an E2E verdict), `not_reported` (the reply has no E2E line and the scenario
is not `none`) or `not_required` (`none: <reason>`). The gateway sets the linked
vault card to `done` only with `passed` or `not_required`, otherwise `blocked`.

`delegate` with `wait=true` keeps polling through `TASK_STATE_INPUT_REQUIRED` until the task finishes or
`wait_seconds` passes. A task that is waiting for approval is reported with its state, the status text
(what is waited for) and a note that a human must approve or deny it in the dashboard. `task_status`
says the same. The bridge never approves anything.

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
