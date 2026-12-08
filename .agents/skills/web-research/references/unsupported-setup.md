# Setup and configuration

First-run setup, account linking, credential storage, service installation, browser consent, and administrative commands are unsupported by the public routes. Do not run setup flows, write configuration, or request secrets.

Use the bundled routes with the dependencies already available in the environment:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" platform channels
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --help
~~~

If a route reports a missing dependency or unavailable source, report the limitation. Do not install tools or configure accounts as part of research.
