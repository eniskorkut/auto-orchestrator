---
name: teamwork
description: Opt-in only, when the user asks for Teamwork. Native Teamwork coordination with the universal Auto-Orchestrator CLI: the IDE's own subagents, a written plan the user approves, persistent project memory and explicit sequential IDE handoffs. The default workflow is the two-role flow in auto-orchestrator.
---

# Teamwork

Opt-in only. Use this skill when the user asks for Teamwork or managed native
subagent teams. The default workflow is the two-role flow (Lead and Worker) in
`.agents/skills/auto-orchestrator/SKILL.md`. Do not start Teamwork by default.

The IDE you run in is the parent session. It owns its subagents, sandbox,
approvals and permissions. Teamwork here is **native execution**: the universal
CLI writes an inspectable plan and state, your IDE starts its own subagents, and
the parent session reports real evidence. One IDE never launches another IDE or a
second provider. Never launch OpenCode or another IDE from this session, and never
start an external orchestrator process.

## Which IDE you run in

Replace `<platform>` in every command below with the name of the IDE you run in:
`codex`, `cursor`, `claude`, `antigravity` or `opencode`.

The commands use `python`. On macOS or Linux use `python3`. On Windows, if
`python` is missing, use `py -3.11`.

## Common rules (all IDEs)

- One Lead (the parent session) and Workers. The Lead plans, checks and reports.
  A Worker does one task only.
- At most three Workers run at a time.
- Each task has one E2E scenario. A task is not done without `E2E: passed` or
  `none: <reason>`. `none` is only for docs or read-only tasks.
- Workers start no agents.
- Never approve a plan for the user. Approval is explicit, by the user.

## Steps

1. Read `AGENTS.md` and `.agents/skills/auto-orchestrator/SKILL.md`.
2. Load durable state before planning. These commands are read-only:

   ```bash
   python tools/universal_teamwork.py --root . --platform <platform> context
   python tools/universal_teamwork.py --root . --platform <platform> ide status
   python tools/universal_teamwork.py --root . --platform <platform> brief
   ```

   `brief` returns the current objective, run and milestone, completed and
   pending tasks, failed tests, open question and the next action. It does not
   grant write authority.

3. Write the exact request to a validated request file. Do not put the request
   text into a shell line:

   ```bash
   python tools/teamwork_chat.py --root . request-path
   # write the exact text to the returned relative_path
   python tools/universal_teamwork.py --root . --platform <platform> \
     start --native --mode auto --request-file <relative_path>
   ```

   `start --native` returns `status: native_plan_ready`. It writes the plan and
   the engine state and starts no provider, runner or process. The plan approval
   block is `pending`. An `interview_required` result is a hard stop until the
   interview is approved and the request hash matches.

4. Show the plan to the user. After the user approves the exact plan digest,
   record the approval and accept the plan. Nothing is spawned by these steps:

   ```bash
   python tools/universal_teamwork.py --root . --platform <platform> \
     approve-plan --run-id <run_id> --approver <human identity>
   python tools/universal_teamwork.py --root . --platform <platform> \
     start --plan <run_id>
   ```

   `start --plan` refuses a missing approval, a changed digest or a stale
   contract. There is no implicit approval. A small, low-risk solo job may use
   `plan --mode solo --request-file <relative_path>`, then the same explicit
   approval and `start --plan`.

5. Delegate with your IDE's native subagent tools. Give each Worker one bounded
   task with its exact read and write files, its dependencies, its acceptance
   checks and its E2E scenario. Never let two Workers edit the same file. Run
   Workers in parallel only on disjoint files.

6. Record the evidence of each task. A Worker's self-report is not test
   evidence. Run the tests and the E2E scenario yourself, then record:

   ```bash
   python tools/universal_teamwork.py --root . --platform <platform> \
     native-report --run-id <run_id> --task-id <task_id> \
     --status passed --verdict passed --tests <tests.json>
   ```

   `native-report` rejects prose-only success. It stores the evidence and leaves
   the task unverified until the Supervisor accepts it.

7. Sequential IDE handoff. Only one IDE owns write authority at a time. Read-only
   commands are always allowed. A foreign owner must be respected, never raced.
   Prepare the handoff only when the user asks for it:

   ```bash
   python tools/universal_teamwork.py --root . --platform <platform> \
     ide prepare --target-platform <opencode|cursor|claude|antigravity|codex> \
     --confirm-idle user --summary "<next action>"
   python tools/universal_teamwork.py --root . --platform <platform> \
     ide release --handoff <handoff_id> --confirm-idle user
   ```

   The target IDE accepts the exact snapshot digest with `ide accept`. A
   handoff is valid only after `ide release`. Never release because a subagent
   finished. `ide status`, `ide heartbeat` and `ide recover` inspect or repair the
   ownership record.

## Differences between IDEs

- OpenCode: its `/teamwork` command keeps the managed default, which starts the
  OpenCode managed bridge. For the same native flow as the other IDEs, pass
  `--native` to `start`.
- How to call this skill:
  - Claude Code and Cursor: `/teamwork`.
  - OpenCode: `/teamwork` (its own command file).
  - Codex: `$teamwork`, or `/skills` to pick it.
  - Antigravity: the skill by name (`teamwork`). Antigravity's native
    `/teamwork-preview` stays authoritative.

## State and reporting

Report the origin platform, the execution mode (native or managed), the run id,
the current milestone and the contract status (`verified`, `partially_verified`,
`not_verified` or `failed`). Report verified progress only. Never invent
progress, timing or token numbers; say `unknown` when a value is not measured.

## No unsupported claims

The IDE you run in never launches OpenCode for you, and no command adds a managed
provider as a fallback.

A skill file, a plan or a handoff is not proof that the IDE launched, finished,
cancelled or resumed a subagent. Say only what a real command or a real event
showed. Do not claim a native subagent id, a sandbox or a verification that you
did not observe.
