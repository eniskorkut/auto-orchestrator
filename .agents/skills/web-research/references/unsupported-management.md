# Saved-library and queue management

Saved-library search, harvesting, feed generation, topic-queue administration, coverage marking, and publication are unsupported by the public routes. Do not read or modify local research databases or generate public share pages.

For fresh research, use the unified route:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent "$TOPIC" --emit=compact
~~~

Only report a saved output path when the route itself provides one.
