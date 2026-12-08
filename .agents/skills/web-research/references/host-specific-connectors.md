# Host-specific account connectors

Authenticated account connectors, host plugins, cookie-backed search, and user-session handoffs are unsupported by the public routes. Do not invoke external connector commands or build authenticated source envelopes.

Use the bundled public connector route for accessible public pages:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" platform channels
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" platform read "$PUBLIC_URL"
~~~

If a public page is blocked or lacks the requested details, state the coverage limit and continue with available public evidence.
