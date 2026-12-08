# Account sessions

The public routes do not sign in, access private sessions, read cookies, or store account credentials. Do not ask to access a Reddit or other platform login. Search and read public content through the bundled platform route:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" platform reddit search "$QUERY" --limit 5
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" platform read "$PUBLIC_URL"
~~~

If a page requires an account, omit it and report that the requested material was unavailable publicly.
