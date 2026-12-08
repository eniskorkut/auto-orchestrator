# Follow-ups

Answer follow-up questions from the evidence already collected when it is sufficient. Do not fetch again merely to restate the report. Run fresh research when the user asks for current information or the saved evidence does not cover the question.

## Drill into a finding

When the user names a finding, cluster, or entity to explore, use the recent route with the original topic and run identifier:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --drill "$TARGET" --followup-topic "$ORIGINAL_TOPIC" --followup-run "$RUN_ID"
~~~

Relay the deeper findings with citations and explain when the selected target has no supporting evidence.

## Verify freshness

When the user asks whether a claim is still current, use:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --verify-freshness --followup-topic "$ORIGINAL_TOPIC" --followup-run "$RUN_ID"
~~~

Report claims the route could verify, claims it could not check, and any changed evidence. Do not turn an unavailable check into a confirmation.

## Preferences and management

Apply a requested tone or explanation level to the current answer. Persistent style settings, saved-topic queues, coverage marking, and research-library administration are unsupported by the public routes. Do not write configuration files or claim a preference was saved.

If the user asks to publish or share a research report, explain that publishing is unsupported. You may provide the citations and a local output path only when the recent route emitted one.
