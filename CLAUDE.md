# Claude instructions for this repository

## Always work through subagents

This is a standing request from the project owner. It counts as the explicit instruction to start subagents; do not ask again for each task.

- The main session plans, writes the brief, checks the result and reports. Delegate the work itself (research, code changes, tests, docs) to subagents with the `Agent` tool.
- Every subagent runs on **Haiku 5.5**: pass `model: "haiku"` on each `Agent` call. Do not use another model unless the owner asks for it.
- Write a self-contained brief: goal, files, constraints, tests to run, and the report format. Ask for diffs, test counts and unverified points, so the main session does not have to review all the code again.
- Run independent tasks in parallel. Never let two subagents edit the same files.
- The main session still runs the final tests itself and does not rely only on a subagent's report.

If you are already a subagent, this section does not apply to you: do the task yourself and do not start more subagents.
