# Subagent memory protocol

Subagents never receive a memory dump. They receive a **task card**: a
Markdown block of at most 2048 UTF-8 bytes that states the goal, constraints,
the relevant accepted decisions and the files in scope.

## Orchestrator steps

1. Create the task: `python tools/task_card.py new --title "..." --goal "..." --platform <p> --role subagent --file <path> --constraint "..." --accept "..."`
   The command resolves the model through the model registry and prints the card.
   If no model is verified for that platform, it fails. Run model setup first.
2. Hand the printed card to the subagent as its entire briefing.
3. Mark the work: `python tools/task_card.py start T-0007 --session <id>`.
4. When the subagent returns, close it: `python tools/task_card.py finish T-0007 --status done --summary "..."`
   Use `--status blocked` when the work could not be completed.
5. Review findings: `python tools/task_card.py review`, then, for each item,
   `promote <name> [--kind decision|task]` or `reject <name> --reason "..."`.

## Subagent rules

- Read the card first. Do not ask for a memory dump.
- For more context, run `python tools/vault.py search "<query>" --json`
  and open only the hits you need with `python tools/vault.py get <ID>`.
- Record findings and proposed decisions only in the inbox. Body on stdin:
  `python tools/vault.py inbox-add --agent <you> --platform <p> --title "..."`
- Never write to `.vault/decisions` or `.vault/tasks` directly.
- Do not contradict "Relevant decisions". If one is wrong, say so in the inbox.
- Keep the final reply short: what changed, what is verified, what is open.

## Orchestrator rules

- Only the orchestrator promotes inbox items. Subagent output is evidence,
  not an accepted decision.
- Accepted decisions are immutable. Change them with `supersede`, not `update`.
- A card is rebuilt from the vault on every `card` call, so re-issuing it after
  new decisions land is safe.

## Card layout

```
# T-0007 <title>
platform: <p> · role: subagent · model: <m> · effort: <e>
## Goal
## Constraints
## Relevant decisions (do not contradict)
## Files
## Memory protocol
```

When the card would exceed 2048 bytes, the tool shortens decision summaries,
then keeps 3 decisions, then truncates the file list, then the goal, and marks
each cut with `…`. The header and the memory protocol are never removed.

## Limits

- Decisions come from `vault search`, capped at 5, accepted first. Proposed
  decisions appear only when no accepted decision matches, marked `(proposed)`.
- Platform and model values are checked against the model registry. Nothing is
  guessed when a platform is unverified.
