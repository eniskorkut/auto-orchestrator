# Delegation contract (two roles)

The canonical workflow is in `SKILL.md` ("Default workflow: two roles"). This
file lists only what a delegated task contains.

Roles: **Lead** (`orchestrator`) plans, explores, splits, checks and decides.
**Worker** (`subagent`) does one task. There is no separate explorer or reviewer.

Each Worker task contains, per task (not necessarily as on-disk YAML):

- `task_id`: opaque and unique within the run
- `goal`: one or two sentences
- `docs`: the project Markdown the Worker reads first (`.vault/` decisions and
  tasks, relevant docs); project-relative paths or vault ids such as `ADR-0003`
- `files`: exact write scope; empty for read-only tasks
- `acceptance`: concrete acceptance criteria
- `tests`: commands the Worker runs
- `e2e`: one E2E scenario specific to this task, or `none: <reason>` for docs or
  read-only work
- `depends_on`: prerequisite task ids

The Worker's output is changed files, test results, the E2E result and open
points, ending with the line `E2E: passed`, `E2E: failed - <reason>` or
`E2E: not run - <reason>`.

**Planning**: Before any delegation the Lead plans and asks the user about gray
areas (see `SKILL.md`, "Plan and questions (grill-me)"). Then it decides small
(one Worker) or split. Draw dependencies;
run Workers in parallel only when their files and shared contracts are disjoint.

**Integration**: The Lead owns merges, conflicts and the user-facing answer. A
Worker result is evidence, not validated truth: the Lead checks it and runs the
final tests. Workers never spawn more agents.
