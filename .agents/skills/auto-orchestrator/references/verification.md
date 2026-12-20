# Verification and failure handling

- The Worker runs the tests and the E2E scenario named in its task and reports
  the evidence. A self-report without evidence is not a pass.
- The Lead checks that evidence itself and runs the final tests after
  integration. There is no separate reviewer agent; the Lead reviews the
  integrated change.
- Validate behavior, not merely that a subprocess returned exit code 0.
- Re-check shared API/schema contracts across independently edited tasks.
- On a failed task: classify missing input, execution/tool error, incorrect
  patch, test failure, E2E failure or integration conflict. Resend the same
  Worker task with the concrete failure. Retry at most twice, and only with a
  new signal; then ask the user.
- A task is `done` only with E2E `passed` or `not_required`; otherwise `blocked`.
- Do not silently fall back to a different model when user chose a specific subagent model; report a model availability problem.
- If native subagents cannot run, proceed serially and disclose the limitation. Do not claim parallel time savings.
