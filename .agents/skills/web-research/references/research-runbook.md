# Topic research runbook

Use this guide to answer a research question with current, attributable evidence.

## 1. Choose the evidence route

- For a named public post, profile, thread, or page, use the public platform route.
- For recent discussions, emerging themes, or community sentiment across sources, use the recent route.
- For factual claims, laws, technical guidance, products, or research papers, verify primary sources with the host's available web-search interface.
- When both facts and public sentiment matter, keep those evidence streams separate and label them clearly.

Do not ask the user to log in, provide cookies, or connect an account. Setup, session access, administration, and publication are unsupported.

## 2. Define the question

Identify the exact topic, timeframe, geography, audience, and decision the research should support. Ask a concise clarification only when a missing detail would change the research materially. Never silently broaden a narrow request.

For changing facts, distinguish publication date from event date and state the as-of date. For a requested historical window, keep sources inside that window whenever dates are available.

## 3. Run bundled research

Use the unified entry point for recent public discussion:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent "$TOPIC" --emit=compact
~~~

Use the route's help for supported options such as discovery, comparison, or structured output:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" recent --help
~~~

For a specific public platform source:

~~~sh
"$PYTHON_BIN" "$SKILL_DIR/scripts/web_research.py" platform read "$PUBLIC_URL"
~~~

Do not switch to another installed skill or command-line research tool if a route is unavailable.

## 4. Evaluate evidence

1. Prefer original documents, official records, and primary research for factual claims.
2. Use independent sources to corroborate high-impact claims.
3. Treat posts, comments, and transcripts as evidence of what people said, not proof that their claims are true.
4. Separate verified facts, estimates, and inference.
5. Preserve useful URLs, authors, and dates. Cite close to the claim.
6. Explain material disagreement and source-access limitations.
7. Do not call a sample exhaustive when the public route or source coverage is incomplete.

For medical, legal, financial, safety, or regulatory questions, prioritize authoritative primary sources and state uncertainty clearly.

## 5. Present the result

Lead with the answer, then show the evidence that supports it. Organize by finding rather than by search sequence. Include the relevant timeframe, source coverage, and limitations. Report unavailable sources honestly; do not claim authentication, setup, persistence, or publication succeeded.
