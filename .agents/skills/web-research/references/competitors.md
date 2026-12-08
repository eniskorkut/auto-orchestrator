# Competitor research

Use competitor mode when the user asks for alternatives or a category comparison.

## Run the comparison

For a named topic where peer discovery is requested:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent "$TOPIC" --competitors=2 --emit=compact
~~~

Use a count requested by the user when supported. If the route cannot discover relevant peers from public evidence, ask the user to name the alternatives or report the limitation. Never invent competitors.

When the user names the alternatives, pass the full comparison question through the same recent route:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent "$MAIN_TOPIC vs $ALTERNATIVE" --emit=compact
~~~

## Compare consistently

- Use the same dimensions and timeframe for each option.
- Verify factual claims against official sources where possible.
- Separate product statements from user reports and inference.
- Explain gaps in coverage and avoid treating volume of mentions as quality.
- State a recommendation only when evidence supports it; tie it to the user's needs.
