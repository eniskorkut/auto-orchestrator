---
name: auto-orchestrator
description: Two-role coordination for non-trivial coding tasks. The Lead (orchestrator) reads the project Markdown, explores, splits the job and checks results; Workers (subagents) each do one task, run its tests and E2E scenario, and report evidence. Reports measured wall time and qualified parallelism benefit only.
license: MIT
---

# Auto-Orchestrator

Read this skill whenever a coding task is non-trivial, spans components, needs investigation + verification, or can be split into independent worker tasks. Do not force delegation for simple single-file tasks. Honor user instructions and higher-priority system rules.

## Default workflow: two roles (canonical)

This section is the only definition of the default workflow. Other files point here.

The default workflow has exactly two roles. No separate explorer, reviewer or tester agent is started by default.

- **Lead** (Turkish: *Yönetici*; registry role `orchestrator`) is the main session. The Lead:
  - reads the project Markdown first: the vault `.vault/` (decisions, tasks) and the docs relevant to the request;
  - does the exploration and research itself;
  - plans the job and asks the user about the gray areas, one question at a time, before any Worker starts (see "Plan and questions (grill-me)");
  - decides whether the job is small (one worker) or must be split, and splits it when the parts are independent;
  - gives each worker ONE task with: the related Markdown files, acceptance criteria, the tests to run, and one E2E scenario specific to that task (`none: <reason>` only for docs or read-only tasks);
  - checks the returned result and its evidence itself and makes the final decision;
  - does not write the code of a delegated task.
- **Worker** (Turkish: *İşçi*; registry role `subagent`) does exactly one task. The Worker:
  - reads the given Markdown files first;
  - does only that task, writes and runs its tests, and runs the E2E scenario it was given;
  - reports evidence: changed files, test results, E2E result;
  - starts no agents; if blocked, stops and says why;
  - ends its reply with one line: `E2E: passed`, `E2E: failed - <reason>` or `E2E: not run - <reason>`, and lists each assumption on its own line starting `Assumption:`.

The Lead writes each E2E scenario as exact steps plus a concrete expected result (for example, "run X, expect `108.00 TL`"), never "compare with the document", clarifies any ambiguous rule in the Markdown first (asking the user if needed), and checks every `Assumption:` line before accepting a result.

### Plan and questions (grill-me)

This step is part of the default workflow. It runs before any code is written, any task card is created and any Worker starts. It also applies to a small job that the Lead does itself. The questions are asked in chat. The engine commands of `grill-me` are for managed Teamwork (`/teamwork`) only.

1. **Plan.** After reading the Markdown and the code, the Lead writes a short plan: the goal, what is out of scope, the tasks with their files, and the acceptance criteria and E2E scenario of each task.
2. **Gray areas.** The Lead lists the gray areas: points where two reasonable readings would give a different result, and which the request, the code, the docs and the accepted decisions do not answer. It never asks what it can find out itself.
3. **One question at a time.** The Lead asks the user one question at a time, in the user's language, in dependency order: a question that depends on another one comes after it. Each question gives 2-4 options. The recommended option comes first, marked as recommended, with a short reason. A recommendation is never treated as the answer. Use the IDE's own question tool if there is one; otherwise ask in plain text. After each question the Lead stops and waits.
4. **Important questions block work.** No code is written and no Worker starts while an important question is open. The Lead does not build several variants to avoid the question. A question is important when its answer changes behaviour, data, security, cost, a public interface or the E2E expected result. If the user says "you decide", the Lead takes the recommended option and records that the user left the choice to it. A small detail with a conventional default is not asked; the Lead names the default in the plan.
5. **Answers become accepted decisions.** Each answer is saved as one accepted decision, so Workers can read it:
   `python tools/vault.py new-decision --title "..." --status accepted --body "..."`
   A question that must wait is saved with `--status proposed` and accepted later with `python tools/vault.py update <id> --status accepted --body "<the answer>"` (the answer goes in the body). If an answer changes a decision that is already accepted, use `python tools/vault.py supersede <old-id> --title "..." --body "..." --set status=accepted`. The Lead passes only accepted decision ids in the task's `docs`; `task_card.py` and `delegate` refuse any other decision. When a new decision builds on an earlier one, add `--depends-on <id>` (and `--related <id>` for a loose link). Before you supersede a decision, run `python tools/vault.py affected <old-id>` and re-check each listed decision and task.
6. **Approval.** The Lead shows the final plan and gets the user's go-ahead when it asked any question, when the job is split into two or more tasks, or when it is risky (data loss, security, migration, public interface). A clear, small job needs no question and no approval: the Lead states the plan in one or two lines and starts.
7. **No answer, no guess.** If the user cannot answer (for example, in a non-interactive run), the Lead does not guess. It returns the open question and stops.
8. **Only the Lead asks.** A Worker never interviews the user. It stops as blocked, or lists an `Assumption:` line. A new gray area that a Worker finds goes back to the Lead, which asks the user.

Flow:

1. The Lead reads `.vault/` and the relevant docs, and explores the code itself.
2. The Lead plans and asks, as set out in "Plan and questions (grill-me)" above. No Worker starts while an important question is open.
3. The Lead decides small or split. Workers run in parallel only when they do not touch the same files or shared contracts.
4. The Lead creates each task with the brief fields (`task_card.py new --doc ... --accept ... --test ... --e2e ...`, or the MCP `delegate` inputs `docs`, `acceptance`, `tests`, `e2e`) and hands the card to the Worker.
5. The Worker does the task. The Lead checks the result and the E2E status.
6. On a failed result, the Lead sends the same Worker task back with the concrete failure. At most two retries, then the Lead asks the user.
7. A task is `done` only when its E2E status is `passed` or `not_required`; otherwise it is `blocked`. `task_card.py finish` refuses `done` for a subagent task without `E2E: passed` or `none: <reason>`; it checks the reported line, not the test itself, so the Lead still checks the evidence.

Managed teamwork roles (planner, implementer, tester, reviewer, explorer and the other profiles, and the `/teamwork` modes) are opt-in. Use them only when the user explicitly asks for them or for that mode. See V7.7 below.

## Code navigation (grep vs graph)

Use `python tools/code_graph.py --root .` for code navigation. Full guide: `references/code-navigation.md`.

- **Grep:** error-log text, exception messages, exact strings, config keys, a name already known in one file, any single-step lookup. Needs no graph.
- **Graph:** who calls X, what X calls, what breaks if a signature changes, call chains across 3+ files, indirect impact, refactors.
- **Consent first:** run `consent --status`. If `unset`, ask the human before any graph command; if `never`, use grep only. Never build the graph without agreement. After consent, run `update`; install the commit hook (`install-hook`) only on the human's yes.
- **Bug from a log:** grep the message, get the enclosing symbol, graph `callers` or `impact` on it, then read only the needed functions.
- **Switch:** if grep hits span more than about 3 files and you need the relationships, use graph.
- **Fallback:** if graph returns nothing (name not indexed, other language, dynamic call), use grep and say so. The graph is name-based: verify important graph results by reading the code.

## Decision policy

1. Classify as **small** (one isolated change, little uncertainty: one Worker, or a trivial single-step edit by the Lead) or **split** (2+ independent tasks: one Worker per task).
2. The Lead explores and researches itself; do not start separate exploration or research agents. Identify scope and dependency edges. Never treat 'different files' as sufficient if API/schema contracts overlap; keep such tasks sequential.
3. Split by real coupling (shared files/contracts), not by a fixed count. At most three Workers run at the same time by default.
4. Use native subagent delegation capabilities only when available; do NOT simulate concurrency, claim unavailable agents were spawned, or fork hidden external processes.
5. Give each Worker a self-contained brief: the related Markdown files to read first, the goal, the exact write scope, acceptance criteria, the tests to run, one E2E scenario (or `none: <reason>`), and the result format.
6. Assign write ownership for every file or use approved isolated worktrees. Serialize writes to shared configs, migrations, shared interfaces.
7. Let independent tasks progress without blocking one another. Wait for all required upstream dependencies before integration.
8. The Worker runs the task's tests and E2E and reports the evidence. The Lead checks that evidence itself, runs the final tests after integration, and surfaces unresolved errors. No separate reviewer agent.
9. Retry only on an actionable new signal: resend the same Worker task with the concrete failure. Limit retries to two, then ask the user. Respect user permissions, stop requests and quotas.
10. **Re-plan at every milestone.** At each milestone boundary (task finished, gate passed, or a Worker returns), re-split the *remaining* work into Worker tasks and re-check dependency edges.
11. Report the task result first. Add **one short performance line only** if `perf.py report` returns a valid result; never claim measured user time savings without a matched baseline benchmark.
12. **Plan and ask first.** Before any Worker starts, the Lead writes the plan and asks the user about the important gray areas, one question at a time, then saves the answers as accepted decisions (see "Plan and questions (grill-me)").

## Platform dispatch

In the default workflow a Worker is a generic subagent that receives one task card. The named profiles (`auto_explorer`, `auto_reviewer`, `auto_tester`, and the others) are opt-in and are used only when the user asks for them.

- **Codex:** `spawn_agent`, `wait` and supported native delegation. Use agent definitions `.codex/agents/`; model is inherited unless target `.codex/config.toml` explicitly selects `gpt-6-luna` + `max`. Explicit model override may take precedence; check actual availability.
- **OpenCode:** delegate to `.opencode/agents/*` through native task/subagent tool; no model key in profiles so model inherits from calling agent. Respect the installed OpenCode version.
- **Antigravity 2.0/CLI:** use `invoke_subagent` and `.agents/agents/*` where actually supported. Profiles use `model: inherit`. The official lifecycle hooks do not attest each subagent's stop; do not unlock supervised leases from tool dispatch alone.
- **Cursor:** use native subagents in `.cursor/agents/*` and project-local `.cursor/hooks.json`. The documented `subagentStart` hook has `subagent_id`, but `subagentStop` does not guarantee it; never infer a matching agent from task text.

## Instrumentation

If the optional native hooks/plugin were installed and trusted, they capture platform lifecycle events automatically. Codex emits authoritative subagent spans via SubagentStart/SubagentStop. The OpenCode classic plugin measures the native synchronous `task` tool span. Antigravity's hooks track total execution duration but **do not** claim subagent runtimes without authoritative completion signals.

If Python is available and the installed project has `tools/perf.py`:

1. Hooks/plugin start and finish a run automatically when supported. **Do not manually duplicate** those events. For installs without active hooks, use the V1 CLI events manually with real timestamps.
2. On OpenCode V2, if the project owner explicitly enabled a V5 verification policy, run only the appropriate *approved* tests before finishing and let the plugin observe actual exit codes. Do **not** issue a redundant `verified --latest`: post-finish automatic evidence checks handle the status. Without this policy, preserve the V4 manual verification procedure only after real validation (with an exact `--run-id` for concurrent sessions).
3. Inspect the final `python tools/perf.py report --run-id ID` when the real run ID is known. Append one performance sentence **only if** `has_valid_estimate` is true. Never infer a valid estimate merely from a successful native execution. A lack of a verified estimate is not evidence of savings.
4. Codex hook-derived run IDs are opaque SHA-256 prefixes of session/turn. OpenCode plugin derives opaque run IDs from its session and nonce; don't infer these IDs from task text.
5. If native hooks are not trusted/active, do not claim they captured timing. No prompts, code, raw session or agent IDs go to the telemetry log.

If installation lacks `perf.py` or the agent cannot reliably track timing, omit metrics. You can always report what actually ran.


## V4: native task supervision, context routing and safe integration

Only when the user explicitly asks for supervised DAG execution (the default workflow above does not use it), use the installed `tools/supervisor.py` to track DAG dependencies, task IDs, attempt leases, timeouts, limited retries, confirmed cancellation, and structured results. Use `tools/router.py` to prepare task-scoped context and select only relevant installed skills. Use `tools/worktree.py` for **independent parallel writing** when explicit workspace isolation is needed.

Read `references/supervision.md` for the exact protocol. Keep trivial tasks single-agent, and do not manufacture a plan to justify subagents. These are coordination helpers: they do **not** spawn/kill native clients and a claimed task is not proof of a spawned agent. Never free a timed-out task's write scope until the client confirms its termination. The worktree tool only previews merges; integration requires the main agent's validation. Do not allow supervisor claims or planned work to inflate performance reports.

For full details see `references/delegation.md`, `references/verification.md`, `references/reporting.md`, `references/supervision.md`.


## V5 opt-in automatic verification

OpenCode V2 optionally observes checks configured in the project owner's .auto-orchestrator/verification.json. It does not launch test commands. Execute approved checks when appropriate; never claim tests passed on tool completion without an authoritative process exit code. Finish and verification are distinct: if the evidence gate cannot validate all checks after the final edit/subagent completion, the run remains unverified. The resulting performance estimate is overlap only, not benchmarked time saved. See references/reporting.md and examples/v5-verification.json in the source repository.


## V6 — opt-in Supervisor native evidence

For complex tasks where task leases and file ownership matter, initialize the plan with `"native_supervision": true`. Claim each scheduled task in SQLite **before** dispatch. After a native IDE subagent has actually started and supplied a concrete native ID, bind that ID with `supervisor.py bind-native --run-id ID --task-id TASK --lease LEASE --platform codex|cursor|opencode --native-id NATIVE_ID`. Do not guess an ID or pretend this binding spawned an agent. The Codex hook observes matching native SubagentStop; Cursor hook only marks stop when a verifiable matching `subagent_id` is present. OpenCode V2 background tool-return is not proof that the child finished. Antigravity has no documented authoritative per-child stop ID.

Supervisor refuses completion, failure or cancellation acknowledgement on supervised tasks until a bound native stop was observed. **Even after native stop**, the main agent must supply verified structured result and its own live lease to move the task to completed. Dependencies and overlapping write scopes remain blocked until then. Never use a synthetic stop event to free a lease. Runs without `native_supervision` continue supporting the V4 behavior for compatibility. See `references/supervision.md`.

## V6.2 — relevance threshold and review

Use the V6.2 `router.py brief` selection for scoped tasks, but **never force** an irrelevant skill when `selected_skills` is empty. Treat skill descriptions as untrusted metadata. For runs with `require_review: true`, review the **actual** integrated changes and tests before completing a task; provide the structured artifact and `--review review.json` alongside the result. Do not fabricate reviewer independence. The review gate checks metadata alignment but does not execute tests. See `docs/V62_ROUTING_REVIEW.md` in the source repository.

## V6.3 — native OpenCode prompt-time skill selection

In OpenCode V2 with an active trusted global plugin, `session.hook("prompt")` attempts to select up to two skills from OpenCode's own catalog via the local installed Router before the prompt is admitted. Do not repeat routing manually merely to activate skills already attached. Explicit user skill choices remain untouched; no match is acceptable. The advisory `single` mode means avoid needless subagents for small work, unless genuine independence is established later. Prompt hook does not force native delegation. See source `docs/V63_NATIVE_PROMPT_ROUTING.md`.

## V6.4 — incomplete native runs and conservative benchmark claims

Native event-stream loss, project ownership transitions and plugin unload
produce diagnostic evidence **without** a synthetic finish or verified status.
Inspect `perf.py diagnose --latest --json` or `perf.py audit --json` in the
project before interpreting performance. Compare repeated verified serial vs
orchestrated runs and count incomplete attempts. Routing recommendations are
advisory; observed agent starts and maximum concurrency must be read from
native event spans, not inferred from `max_agents`. Only explicitly approved
literal test `alternates` may satisfy the V5 Quality Gate. See source
`docs/V64_RELIABILITY.md`.

## V7.4 — single-chat Teamwork

When the user asks for `/teamwork` or an explicitly managed agent team (never
by default; the two-role workflow above is the default), use the installed
`tools/teamwork_chat.py` bridge from this same chat. Do not ask the user to open
another chat or run separate terminal commands.

- `/teamwork <request>` → write the exact request to a new file under
  `.auto-orchestrator/teamwork/requests/` and run
  `python tools/teamwork_chat.py --root . start --mode auto --request-file <file>`.
  Never interpolate untrusted request text into a shell command.
- `/teamwork --mode fast|balanced|rigorous <request>` → pass the requested mode.
- `/teamwork status|agents|milestones|cancel|resume` → call the matching bridge
  subcommand; never create a duplicate active run.
- Child sessions are separate OpenCode managed sessions with their own worktrees
  and lifecycle records. Do not mix them with the main chat.
- V7.4.1 run ownership uses PID + start token + heartbeat. A stale or unverifiable
  owner is fail-closed; never signal it. `resume` reconciles only verified owned
  children and reports `native_cancel_ack: false`.
- Report only measured state. Cancellation is a local process signal unless a
  native ACK is explicitly present; never invent one.
- The adaptive planner must keep FAST/ BALANCED/ RIGOROUS verification depth
  distinct and must not claim time savings from overlapping intervals alone.

## V7.6 — universal Teamwork, project memory and Grill-Me

Use `tools/universal_teamwork.py` from the active IDE. It keeps the same
`.auto-orchestrator/memory.sqlite3` and context files across IDE switches. Do
not start another IDE's managed process unless that platform is explicitly
configured; an IDE change is a new session, and only verified project state is
inherited.

Before risky or underspecified work, use the `grill-me` skill:
- inspect code/project memory first;
- ask one question at a time;
- never treat the recommended option as selected;
- keep critical skipped questions `unresolved_blocking`;
- do not write product code until the interview is approved.

`/teamwork context`, `/teamwork handoff`, `/teamwork --grill` and
`/grill-me` are the single-chat entry points in OpenCode. Project identity is
portable via `.auto-orchestrator/project.json`; SQLite stays local.


## V7.6.1 — assumption guard and verified requirements

Every new development start runs the central Assumption Guard. Treat an
`interview_required` result as a hard stop: present the returned question and do
not start a plan or child agent. Approval creates a versioned requirements
contract. The contract's confirmed decisions and acceptance criteria are injected
into prompts and checked against real code/test evidence; unverifiable criteria
must remain `not_verified`, never a pass.

Use `memory capture` when no managed Git hook is installed. The opt-in hook is
installed with `memory install-hook` and preserves existing hooks. Cross-IDE
context includes decisions, open blockers, active interview, contract version,
last milestone, stale reasons and verified handoff status.

## V7.7 — Native Teamwork 2.0 entry points

The IDE remains the parent of its own agents. The universal CLI shares memory,
interviews, contracts and handoffs; it does not launch another IDE's process.

### Managed teamwork roles (opt-in)

Only when the user asks for `/teamwork` or a managed team may a plan use these
four roles. They are not part of the default two-role workflow, and no plan
starts them by default. Choose only the roles that add independent value; they
are not a mandatory roster.

- **planner** — dependency graph, file ownership, acceptance checks and risks.
  Planning only; never edits files or claims a spawn.
- **implementer** — one bounded, non-overlapping write scope. Reports changed
  files and targeted test outcomes.
- **tester** — runs the approved checks and records real exit codes. A
  self-report or tool-return is not a pass.
- **reviewer** — independent correctness/regression/security review. Review
  attestation is recorded; reviewer independence is not fabricated.

At most three concurrent subagents by default. Serialize shared files and
contracts. The parent session verifies the integrated result.

### Platform entry points

- **Every IDE:** `teamwork` and `grill-me` with the same content (ADR-0008). Call them as `/teamwork` and `/grill-me` in Claude Code and Cursor, as `$teamwork` and `$grill-me` in Codex, through the command files in OpenCode, and with the native `/grill-me` plus the `teamwork` skill by name in Antigravity. The Cursor and Codex calls come from their docs; they were not run live.
- **Claude Code:** the `teamwork` and `grill-me` skills. Observation hooks in `.claude/settings.local.json` feed the dashboard Office view (subagent start and stop, session end); no prompts or messages are stored.
- **OpenCode:** `/teamwork` and `/grill-me` command files plus the V2 plugin. `/teamwork` keeps its managed default.
  Report `origin_platform`, `execution_provider` and `native_or_managed`.
  Foreground tool-call spans are native evidence; managed sessions are separate
  managed evidence. Background dispatch is not child completion.
- **Codex:** the `teamwork` skill and `.codex/agents/*.toml`. Use Codex-native
  subagent delegation. Sandbox and approval are parent-session settings; the
  shipped agent files do not claim per-agent `sandbox_mode`. Codex has no
  slash command for them; call the skills as `$teamwork` and `$grill-me`.
- **Cursor:** `.cursor/agents/*` plus this shared skill. Planner, implementer,
  tester and reviewer roles are file contracts; no managed adapter or live
  Cursor run is claimed. Use the universal CLI for durable state.
- **Antigravity:** native `/teamwork-preview` and native `/grill-me` are
  authoritative. The non-native interview is installed as `ao-grill-me` so it
  cannot shadow the native command. Our layer stores memory, contracts and
  handoffs; it does not create a second supervisor.

### Reporting

Report the mode as SOLO, FAST, BALANCED, RIGOROUS or AUTO. Report contract
status (`verified`, `partially_verified`, `not_verified`, `failed`, `absent`),
verified vs estimated progress, measured tokens/cost or explicit `unknown`,
recovery state and stale reasons. A missing measurement is never zero. A plan,
skill file or handoff is not proof of a native session, cancel ACK or resume.
