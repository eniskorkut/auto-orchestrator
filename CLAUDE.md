# Claude instructions for this repository

## Always work through subagents

This is a standing request from the project owner. It counts as the explicit instruction to start subagents; do not ask again for each task.

- The main session plans, writes the brief, checks the result and reports. Delegate the work itself (code changes, tests, docs) to subagents with the `Agent` tool. Exploration and research stay with the main session (see the two-role workflow below).
- Every subagent runs on **Haiku 5.5**: pass `model: "haiku"` on each `Agent` call. Do not use another model unless the owner asks for it.
- Write a self-contained brief: goal, files, constraints, tests to run, and the report format. Ask for diffs, test counts and unverified points, so the main session does not have to review all the code again.
- Run independent tasks in parallel. Never let two subagents edit the same files.
- The main session still runs the final tests itself and does not rely only on a subagent's report.

If you are already a subagent, this section does not apply to you: do the task yourself and do not start more subagents.

## Two-role workflow

The canonical definition is in `.agents/skills/auto-orchestrator/SKILL.md`, section "Default workflow: two roles".

- **Lead (main session):** reads the project Markdown first (`.vault/` decisions and tasks, plus the relevant docs), explores the code itself, decides small or split, and checks each result and its evidence.
- Before writing code or delegating, the lead writes a short plan and asks the owner about gray areas, one question at a time with a recommended option, saves the answers as accepted decisions in `.vault/`, and starts no Worker while an important question is open (see "Plan and questions (grill-me)" in the canonical SKILL.md).
- **Worker (subagent):** does one task only, reads the Markdown files named in its brief first, and starts no agents.
- Each brief names the related Markdown files, the acceptance criteria, the tests to run, and the E2E test to run for that task.
- The subagent runs the task's tests and its E2E test itself and reports the result. Its last line is `E2E: passed`, `E2E: failed - <reason>` or `E2E: not run - <reason>`, and each assumption it made is listed on a line starting `Assumption:`.
- The lead writes each E2E test as exact steps with a concrete expected result (for example, "run X, expect `108.00 TL`"), clarifies any ambiguous Markdown rule before delegating (asking the owner if needed), and checks the `Assumption:` lines before accepting a result.
- `none: <reason>` is the only E2E value without a scenario, and only for docs or read-only tasks.
- There is no separate reviewer or explorer agent. Other profiles (planner, implementer, tester, reviewer, explorer) and the `/teamwork` modes run only when the owner explicitly asks for them.

## Pushing to main without CI

Standing request from the project owner: always push to `main` without CI.

- Push directly to `main`; do not open a pull request and do not wait for CI.
- Put `[skip ci]` in the commit message of the last (head) commit of every push.
- Skipped CI checks nothing, so run the relevant tests locally before pushing and report any failure.
