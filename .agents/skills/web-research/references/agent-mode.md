# Agent mode

Use this guide when the user requests machine-readable output or the recent route's agent mode.

## Structured research

- Skip conversational setup and follow-up pauses.
- Do not ask for browser, cookie, or session access. Authenticated access is unsupported by the public routes.
- Use the unified entry point for all bundled research:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent "$TOPIC" --agent --emit=compact
~~~

- If the user explicitly requests JSON, use --emit=json and pass the command's stdout through without rewriting the JSON.
- Use --output only when the user requests a rendered artifact at a specific path. The format is controlled by --emit.
- Report saved paths only when the command emits them. Do not assume a default directory or create a different one.

## Report shape

~~~md
## Research Report: {TOPIC}
Generated: {date} | Sources: {verified source names}

### Key Findings
- [3–5 high-signal findings with citations]

### What I learned
[Evidence-based synthesis]

### Stats
[Reported coverage and limitations]
~~~

Distinguish sourced facts, estimates, and inference. Do not claim the source list is exhaustive unless coverage supports that.
