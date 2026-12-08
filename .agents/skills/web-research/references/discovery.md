# Discovery and trending

Use discovery mode when the user asks what is trending globally or in a named area. Setup and account configuration are not available through the public routes.

## Run discovery

For global trends:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --discover --emit=compact
~~~

For trends in a named domain:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --discover "$DISCOVERY_DOMAIN" --emit=compact
~~~

Use the current supported options shown by the unified entry point's recent help:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --help
~~~

Do not add private-account or session-backed sources.

## Report the findings

- State the discovery window and the sources that actually returned evidence.
- Rank topics by evidence quality, recency, and cross-source support; do not equate volume with importance.
- Explain why each topic is gaining attention and distinguish direct evidence from interpretation.
- Include representative source links and dates.
- If nothing clears the evidence threshold, say that no strong trend was found. Do not invent topics to fill the report.
