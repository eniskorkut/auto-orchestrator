---
name: delegate
description: Hand a coding subtask to another verified agent through the local A2A gateway, poll it, and record decisions in the vault. Use when a task is better done by another platform or model role, or when the user asks to delegate, hand off, or run work on another agent.
---

# Delegate

Use the `auto-orchestrator` MCP tools. The gateway must be running
(`python tools/a2a_gateway.py serve --root <project>`). Never start it yourself
and never call a model directly.

## When to delegate

- A subtask fits a different verified platform or role (for example a review
  or a long implementation pass).
- The user asks for another agent to do the work.
- Do not delegate a trivial edit you can make in one step.

## Steps

1. Call `list_agents` to see the verified agents (id, model, effort). Pick one.
   If it reports the gateway is down, tell the user the start command and stop.
2. Write a short `goal` (one or two sentences). Do not paste long context. The
   task card in the vault holds the details: search with `vault_search` and
   point the agent at the card by id inside the goal.
3. Call `delegate` with `to`, `goal`, and `files` (project-relative paths).
   Use `wait: true` only for short work; otherwise continue and poll.
4. Poll with `task_status` until the state is `TASK_STATE_COMPLETED`,
   `TASK_STATE_FAILED`, `TASK_STATE_CANCELED`, or `TASK_STATE_INPUT_REQUIRED`.
   Read the returned result text; it is truncated at 4000 characters.
5. Record the outcome: call `inbox_add` with the title and a short body (what was
   asked, what came back, what to decide next). Do not write decisions silently.
6. Use `cancel_task` if the work is no longer needed.

## Rules

- Depth is inherited from `AO_A2A_DEPTH`. Do not re-delegate beyond what the
  gateway allows; a depth error means stop and do the work yourself.
- Never pass secrets, tokens, or full file contents in `goal` or `files`.
- Check `models_status` if a platform or model looks wrong before delegating.
