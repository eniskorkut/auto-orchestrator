# Bundled connector source

- Upstream: https://github.com/Panniantong/Agent-Reach
- Version tag: `v1.6.0`
- Resolved source commit: `beabda7486e9a666360b18cdb5c0e759c2c4d20f`
- License: MIT; see the upstream `LICENSE` file copied verbatim beside this note.
- `requirements.txt` records the direct runtime dependencies declared at that tag. Dependencies are not vendored or installed here.

The package source is preserved under `agent_reach/` with its original attribution. `run.py` is the local entry point and exposes only the `channels`, `read`, and connector-action command families. It does not expose the upstream setup, login, update, or uninstall commands.
