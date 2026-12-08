# Runtime

Resolve SKILL_DIR to the directory containing the loaded root skill file. Use one Python 3.12+ interpreter for every bundled command and store its executable path in the ordinary shell variable PYTHON_BIN.

Check the bundled entry point:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" --help
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" platform channels
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --help
~~~

Use only the platform and recent routes. Public routes do not support setup, account access, session/cookie reads, administrative database commands, or publishing. Do not inspect credential files or operating-system secret stores, and do not install tools or packages automatically.

When an explicit local output directory is requested, pass it through the route's supported --save-dir or --output option. Otherwise, rely on the path reported by the command. Never claim a file was saved without that output.

If Python, a declared package, or an external public source is unavailable, report the missing dependency or source limitation. Do not fall back to another installed skill or CLI.
