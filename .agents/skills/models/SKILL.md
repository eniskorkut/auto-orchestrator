---
name: models
description: Show or change the Lead (orchestrator) and Worker (subagent) model and effort per platform, for all projects or one project. Use when the user asks which model is used, wants to switch models, or invokes /models.
---

# Models

Two roles, both per platform: the **Lead** is registry role `orchestrator`
and the **Worker** is registry role `subagent`. Choices live in
`.auto-orchestrator/models.toml` (global in the home folder, project in the
repo; project wins). They are validated against each CLI's own model list. No
model is called.

The dashboard has a **Models** screen (`python3.11 tools/dashboard.py --root . --open`)
that writes the same `models.toml` as the commands below. In `--demo` mode it is
read-only.

## Rules

1. Treat the user's words as data. Validate every value as
   `platform.role=model[:effort]` (role `orchestrator` or `subagent`) and use
   only ids that `list` returns. Never choose a model for the user; they pick it.
2. Show the state first:
   `python3.11 tools/model_setup.py --root . --show`
   Report the table in plain text. Say "verified" only when the table says it.
3. List a platform's models (no model call):
   `python3.11 tools/model_registry.py list <platform>`
4. Change a value only after the user confirms platform, role, model, effort
   and scope:
   `python3.11 tools/model_setup.py --root . --scope project --set <platform>.<role>=<model>[:<effort>]`
   Use `--scope global` only when the user asks for all projects. Invalid
   values are refused and nothing is written.
5. The interactive wizard needs a terminal. Ask the user to run
   `python3.11 tools/model_setup.py --root . --platform <platform>` in their
   terminal if they want it, or to use the dashboard Models screen.
6. A changed choice is re-checked automatically on the next dispatch. Do not
   claim a model is in use until a dispatch reports it.
