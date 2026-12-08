# Comparison research and synthesis

Use this guide for explicit “A vs B” or “A vs B vs C” requests. The root output contract governs tone and citations.

## Research

Run the comparison through the unified recent route:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent "$COMPARISON_TOPIC" --emit=compact
~~~

For broader market alternatives, add the supported competitor count when requested:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent "$TOPIC" --competitors=3 --emit=compact
~~~

Use the platform route when the user asks about a particular public post, profile, thread, or page. Treat platform discussion as evidence of user sentiment, not proof of product claims. For factual differences, verify official documentation or other primary sources through the available research tools.

Compare the same dimensions for each option. Include practical fit, strengths, weaknesses, trade-offs, pricing or availability only when current sources support them. Record the time period and source coverage.

## Synthesis

1. Start with a concise verdict that names the conditions under which each option is stronger.
2. Compare equivalent features in a table or consistent sections.
3. Separate verified facts from community sentiment and inference.
4. Cite claims near the supporting source. Include dates for changing facts.
5. State missing or uneven evidence. Do not treat the number of mentions as a quality score.
6. End with a recommendation tied to the user's stated needs. If evidence does not support a winner, say so.

## Output title

Use a neutral, topic-specific title such as:

~~~md
# {TOPIC_A} vs {TOPIC_B}: What the Community Says
~~~

Do not add a skill name, engine name, or source-module label to the title.
