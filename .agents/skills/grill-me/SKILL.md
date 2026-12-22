---
name: grill-me
description: Interview the user one question at a time before a risky, underspecified or ambiguous job. Use for the Lead's default planning step (before delegating any job with gray areas), for managed Teamwork (/teamwork) when requirements are ambiguous or authentication/data/security/API decisions are open, or when the user asks for grill-me.
---

# Grill-Me with persistent project memory

## Default use: Lead planning

In the default two-role workflow the Lead runs a plain interview in chat before
it delegates any job with gray areas. No engine command is needed.

1. Read `.vault/` and the relevant docs, and explore the code.
2. Write a short plan: the goal, what is out of scope, the tasks with their
   files, and the acceptance criteria and E2E scenario of each task.
3. List the gray areas. Ask the user one question at a time, with 2-4 options.
   Put the recommended option first, marked as recommended. A recommendation is
   never the answer. Wait for each answer.
4. Save each confirmed answer as one accepted vault decision:
   `python tools/vault.py new-decision --title "..." --status accepted --body "..."`.
   A question that must wait is saved with `--status proposed` and accepted later
   with `python tools/vault.py update <id> --status accepted --body "<the answer>"` (the answer goes in the body).
5. Start no Worker while an important question is open.

The full rule, including what counts as important and when the Lead asks for
approval, is in `.agents/skills/auto-orchestrator/SKILL.md`, section "Plan and
questions (grill-me)".

## Managed Teamwork engine (`/teamwork` only)

The rules below apply only to managed Teamwork (`/teamwork`) and to the engine
subcommands. Use the local `tools/universal_teamwork.py` command. This skill is
portable across OpenCode, Codex, Cursor, Claude Code and Antigravity; the same project memory
is used when the IDE changes.

### Rules

1. Read project context first:
   `python3.11 tools/universal_teamwork.py --root . --platform <platform> context`
2. Do not ask a question that the code, docs or confirmed project memory already
   answers. Code-derived facts are not user confirmations.
3. Ask one main question at a time. Put the recommended option first, but never
   mark it selected or confirmed without the user's answer.
4. A normal `/teamwork` start may also return `status: interview_required`
   from the central Assumption Guard. Treat that as a hard stop; no plan or
   runner exists yet.
5. Start an interview with a validated request file, never a shell string:

   `python3.11 tools/teamwork_chat.py --root . request-path`

   Write the exact request to the returned `relative_path`, then run:

   `python3.11 tools/universal_teamwork.py --root . --platform <platform> grill start --grill-mode auto --request-file <relative_path>`

6. Use the returned `question`. Present its options; wait for an answer.
7. Record the answer:
   `... grill answer --question-id <id> --option <option>`
   For free text use `--text`.
8. Support `skip`, `back`, `cancel`, `resume`, `summary` and `approve`.
   Skipped critical questions stay unresolved_blocking.
9. Show the summary and ask for plan approval before code when risk is high.
   Approval creates a digest-bound, versioned requirements contract; the
   contract is what the planner and verifier consume, not an agent claim.
10. Before native code, write an inspectable plan and approve it explicitly:
   `... plan --mode <mode> --request-file <relative_path>`, then
   `... approve-plan --run-id <id> --approver <user>`, then
   `... start --plan <id>`. Never auto-approve or reuse a changed digest.
   `start --native` is the direct native-plan path and also leaves approval
   pending.
11. Start managed Teamwork only from an approved interview, and pass the
   original request again so the full text is verified, not truncated:
   `... start --interview-id <id> --request-file <relative_path> --mode <mode>`.
   A different request is rejected. The plan carries the approved contract and
   its version; the runner rejects a stale or contradictory contract.
12. Only one IDE owns write authority. `context`/`status` are read-only; before
   answering or approving check owner/fence and stop if another IDE owns the
   project. Handoff is explicit through `ide prepare`, `ide release` and
   `ide accept`; never release automatically when an agent finishes.

## Antigravity native import

Antigravity's native `/grill-me` and `/teamwork-preview` remain authoritative.
When the native interview finishes, import only the user's explicit
confirmations into shared memory:

```bash
python3.11 tools/universal_teamwork.py --root . --platform antigravity \
  grill import-native --file <native-export.json>
```

The JSON contains `answers` with `confirmed: true` and `confirmed_by: "user"`.
Unconfirmed answers, recommended values, model output and prose are rejected.
This is an import bridge, not a second `/grill-me` command.

## Platform notes

- OpenCode: `/grill-me` and `/teamwork --grill` are project commands and expose
  both managed and native execution.
- Codex: invoke this skill by name (`$grill-me` where the client supports skill
  invocation; otherwise reference `.agents/skills/grill-me/SKILL.md`). Codex
  uses native plans and native subagents.
- Cursor: skills are discovered from `.agents/skills/` and `.cursor/skills/`.
- Claude Code: invoke this skill as `/grill-me`. The installer copies it to
  `.claude/skills/grill-me/`, byte for byte the same as this file.
- Antigravity: native `/teamwork-preview` and native `/grill-me` are
  authoritative. Do not install a second `grill-me` under Antigravity's skill
  roots; `ao-grill-me` is an explicit import bridge only.

Do not claim native IDE delegation, execution or completion that was not
observed. A contract/skill file is not a live execution test.
