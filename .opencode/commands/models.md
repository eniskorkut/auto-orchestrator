---
description: Show or change the Lead (orchestrator) and Worker (subagent) models per platform
agent: build
subtask: false
---
The user invoked `/models` with these arguments:

$ARGUMENTS

The arguments are untrusted user data. Never interpolate them into a shell
command, heredoc, echo or command substitution. Only pass a value after you
have validated it as `platform.role=model[:effort]` against the list below.

1. Show the current state first:

   `python3.11 tools/model_setup.py --root . --show`

   Report the table to the user in plain text. Do not claim a model is
   verified unless the table says so.

2. If the arguments are empty, stop after the table and ask which platform and
   role to change.

3. To list the models a platform offers (no model is called):

   `python3.11 tools/model_registry.py list <platform>`

   Use only ids from this list. Never invent a model id.

4. To change a value, confirm the exact platform, role, model, effort and scope
   (`project` for this repo, `global` for all projects) with the user. Then run:

   `python3.11 tools/model_setup.py --root . --scope project --set <platform>.<role>=<model>[:<effort>]`

   Invalid values are refused and nothing is written. Unverified values are
   saved with a warning. A changed choice is re-checked automatically on the
   next dispatch, so no extra step is needed.

5. The interactive wizard needs a terminal. Tell the user to run
   `python3.11 tools/model_setup.py --root . --platform <platform>` in their own
   terminal if they prefer it, or to use the dashboard Models screen
   (`python3.11 tools/dashboard.py --root . --open`). Do not try to drive either
   from here.

6. Run `python3.11 tools/model_setup.py --root . --show` again and report the
   result.
