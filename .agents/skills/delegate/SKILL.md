---
name: delegate
description: Hand one worker task to another verified agent through the local A2A gateway, with its Markdown docs, acceptance criteria, tests and E2E scenario; poll it and record the outcome in the vault. Use when a worker task fits another platform, or when the user asks to delegate, hand off, or run work on another agent.
---

# Delegate

The default workflow has two roles (see `auto-orchestrator/SKILL.md`, "Default
workflow: two roles"). You are the **Lead** (`orchestrator`). The agent you
delegate to is a **Worker** (`subagent`) and does exactly one task.

Use the `auto-orchestrator` MCP tools. The gateway must be running
(`python tools/a2a_gateway.py serve --root <project>`). Never start it yourself
and never call a model directly.

## When to delegate

- A worker task fits a different verified platform.
- The user asks for another agent to do the work.
- Do not delegate a trivial edit you can make in one step, and do not delegate
  exploration or review: the Lead does those itself.

## Steps

1. Read the project Markdown yourself first (`.vault/` and the relevant docs),
   and explore the code yourself.
2. Call `list_agents` to see the verified agents (id `platform.role`, model,
   effort). Pick a `platform.subagent` Worker. If it reports the gateway is
   down, tell the user the start command and stop.
3. Plan and ask first. Follow `auto-orchestrator/SKILL.md`, section "Plan and
   questions (grill-me)": write the short plan, ask the user about the important
   gray areas one question at a time (recommended option first, never treated as
   the answer), and save each answer as an accepted decision in `.vault/`. Do not
   call `delegate` while an important question is open.
4. Call `delegate` with one task:
   - `to`: the Worker id, for example `<platform>.subagent`.
   - `goal`: one or two sentences.
   - `files`: project-relative write scope.
   - `docs`: the Markdown the Worker reads first (project-relative paths or vault
     ids such as `ADR-0003`). For vault decisions, name only accepted ones.
   - `acceptance`: the acceptance criteria, as a list.
   - `tests`: the test commands to run, as a list.
   - `e2e`: ONE E2E scenario for this task (600 characters at most), as exact steps with a concrete expected result (for example, "run X, expect `108.00 TL`"), never "compare with the document". Required for
     `<platform>.subagent`. Use `none: <reason>` only for docs or read-only work;
     a bare `none` without a reason is refused. While the task runs the result
     shows `E2E: pending`.
   - `wait`: `true` only for short work; otherwise poll.
   Do not paste long context. Never pass secrets, tokens or full file contents.
5. Poll with `task_status` until the state is `TASK_STATE_COMPLETED`,
   `TASK_STATE_FAILED`, `TASK_STATE_CANCELED` or `TASK_STATE_INPUT_REQUIRED`.
   Read the result text (truncated at 4000 characters) and the E2E status:
   `passed`, `failed`, `not_run`, `not_reported` or `not_required`.
6. Check the evidence yourself. Re-run the key tests after integration. A task
   counts as done only when the E2E status is `passed` or `not_required`.
   Otherwise send the same task back with the concrete failure, at most two
   retries, then ask the user. Check every `Assumption:` line in the reply before accepting; clarify any ambiguous Markdown rule before delegating.
7. Record the outcome: call `inbox_add` with the title and a short body (what was
   asked, what came back, E2E status, what to decide next). Do not write
   decisions silently.
8. Use `cancel_task` if the work is no longer needed.

## Rules

- Depth is inherited from `AO_A2A_DEPTH`. Do not re-delegate beyond what the
  gateway allows; a depth error means stop and do the work yourself.
- Check `models_status` if a platform or model looks wrong before delegating.
