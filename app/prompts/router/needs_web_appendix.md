

## NEEDS_WEB (required addition — legal_rag only)

For "legal_rag" ONLY, also decide whether this question needs a LIVE web search in addition to the legal database, and output it as a boolean "needs_web". Set it true when the question depends on something that changes faster than a static legal corpus can track (recent/upcoming regulatory or tax changes, current events, a figure the user believes may have changed) — false (the default) for anything answerable from settled, codified law.

Your JSON output for "legal_rag" MUST include this field: {"intent": "legal_rag", "search_query": "...", "ideal_top_k": 5, "needs_web": false}
