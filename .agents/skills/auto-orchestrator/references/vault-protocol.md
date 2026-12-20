# Subagent memory protocol (two roles)

The Lead (`orchestrator`) and the Worker (`subagent`) share the vault. Workers
never receive a memory dump. They receive a **task card**: a Markdown block of
at most 2048 UTF-8 bytes that names the Markdown files to read first, the goal,
the constraints, the acceptance criteria, the tests, the one E2E scenario and
the relevant accepted decisions.

## Lead steps

1. Read the vault and the relevant docs first (`.vault/` decisions and tasks). Then plan and ask the user about gray areas; the answers become accepted decisions (see `SKILL.md`, "Plan and questions (grill-me)").
2. Create the task. Each Worker task gets ONE card:
   `python tools/task_card.py new --title "..." --goal "..." --platform <p> --role subagent --doc <path-or-ADR-id> --file <path> --constraint "..." --accept "..." --test "<command>" --e2e "<scenario>"`
   Repeat `--doc`, `--file`, `--accept`, `--test` as needed. `--e2e` takes the
   one scenario for this task, or `none: <reason>` for docs or read-only work.
   Always pass `--e2e`: without it a subagent card gets a generic default
   scenario, and a bare `none` without a reason is refused.
   The command resolves the model through the model registry and prints the
   card. If no model is verified for that platform, it fails. Run model setup
   first.
3. Hand the printed card to the Worker as its entire briefing.
4. Mark the work: `python tools/task_card.py start T-0007 --session <id>`.
5. When the Worker returns, close it:
   `python tools/task_card.py finish T-0007 --status done --summary "..."`
   Use `--status blocked` when the work could not be completed. The command
   records the status you pass; it does not check E2E. For tasks delegated
   through the MCP `delegate` tool, the gateway sets the card to `done` only
   when the E2E status is `passed` or `not_required`, otherwise to `blocked`.
6. Check the evidence yourself, then review findings:
   `python tools/task_card.py review`, then for each item
   `promote <name> [--kind decision|task]` or `reject <name> --reason "..."`.

## Worker rules

- Read the card first, starting with its `Read first` list. Do not ask for a
  memory dump.
- For more context, use the vault search and get commands shown in the card's
  `Memory protocol` section (the interpreter is `python3` on macOS/Linux and
  `python` on Windows; the script path is absolute when the project has no
  `tools/` folder). Open only the hits you need.
- Run the card's `Tests` and its `E2E test` yourself and report the results.
- Record findings and proposed decisions only in the inbox, with the inbox-add
  command shown in the card's `Memory protocol` section (body on stdin).
- Never write to `.vault/decisions` or `.vault/tasks` directly.
- Do not contradict "Relevant decisions". If one is wrong, say so in the inbox.
- List each assumption you made on its own line starting `Assumption:`.
- Start no agents. If blocked, stop and say why.
- Keep the final reply short: what changed, what is verified, what is open, and
  as the last line `E2E: passed`, `E2E: failed - <reason>` or
  `E2E: not run - <reason>`.

## Lead rules

- Only the Lead promotes inbox items. Worker output is evidence, not an accepted
  decision.
- Accepted decisions are immutable. Change them with `supersede`, not `update`.
- A card is rebuilt from the vault on every `card` call, so re-issuing it after
  new decisions land is safe.

## Card layout

The sections appear in this order. `Acceptance`, `Read first` and `Tests` appear
only when the task gives them; `E2E test` always appears.

```
# T-0007 <title>
platform: <p> · role: subagent · model: <m> · effort: <e>
## Goal
## Constraints
## Acceptance              (when given)
## Read first              (when --doc is given)
## Tests                   (when --test is given)
## E2E test
## Relevant decisions (do not contradict)
## Files
## Memory protocol
## Worker rules            (subagents only)
```

When the card would exceed 2048 bytes, the renderer shortens the goal, the
decision summaries, the number of decisions and the file list, step by step,
and marks each cut with `…`. `Read first`, `Tests` and `E2E test` are never
shortened. Constraints and acceptance are not shortened either. If the card
still does not fit, creation fails and the error names what to shorten.

## Limits

- Decisions come from `vault search`, capped at 5, accepted first. Proposed
  decisions appear only when no accepted decision matches, marked `(proposed)`.
- Platform and model values are checked against the model registry. Nothing is
  guessed when a platform is unverified.
