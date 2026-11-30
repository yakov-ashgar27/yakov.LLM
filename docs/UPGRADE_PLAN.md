# Upgrade plan: audit findings (30 Nov 2026)

## State found
- `main` clean and in sync with GitHub; 53 tests passing; the live server answering (Gemini, 7,353 chunks).
- Retrieval metrics: Hit@5 89% on the 38 tuned questions, 95% on generated symbol questions, 100% on the topic bank.

## Problems found
1. **The headline metric overstated real-world retrieval.** The 38 questions were the ones the search was tuned on. Fifteen new questions written for this audit (`eval/heldout.json`) scored **33% Hit@5, and 0 of 6 in Hebrew**. A second fresh set scored 33%.
2. **Hebrew vocabulary is the bottleneck.** The code is English, and a Hebrew word with no dictionary entry matches nothing.
3. Summary chunks (overview + project facts), several fact cards of one file, and slide-deck copies of the docs crowded real files out of the top 5.
4. Nothing could answer "what changed?". The index holds only the current code.
5. Symbol cards mixed callers and tests in one "Used in" list, so "which tests cover X?" and "what breaks if I change X?" could not be told apart.
6. Complex tasks (a security review, an impact analysis, a request flow) got one search's 8 chunks.
7. Nothing checked an answer after the model wrote it.
8. A single repo failing to clone aborted the whole sync. A stream cut mid-answer looked like a finished answer. There were no latency or fallback metrics.
9. Security gaps: no scrubbing of committed secrets before indexing; no zip-bomb limit on uploads (server or browser); no rate limit on the feedback and memory endpoints.

## Plan (smallest change with the largest measured gain first)
| Step | Change | Files | Check |
| --- | --- | --- | --- |
| Retrieval | name boost, how-questions favour code, synthetic and fact-card caps, slide penalty, general Hebrew vocabulary, English words for Hebrew docs | `search.py`, `engine.js`, `tokenizer.py`, `hebrew_terms.py` | all eval sets, JS parity |
| Model rewrite | fast-model keywords for Hebrew and conceptual questions (Gemini Flash-Lite, 4 s cap) | `llm.py`, `server.py` | live eval workflow |
| Code graph | used-in vs tested-by, "no test mentions it" | `facts.py` | tests |
| Investigation | bounded multi-step evidence plus a one-hop graph walk, status events | `investigate.py`, `server.py`, `app.js` | tests for the time cap, breadth, graph |
| History | recent commits per repo through the GitHub API, marked as past | `history.py`, `sync.py`, `search.py` | tests with a fake API |
| Verification | deterministic check of citations, files and functions | `verify.py`, `server.py`, `app.js` | tests |
| Reliability | per-repo sync failure isolation, cut-off stream detection, metrics | `sync.py`, `server.py`, `app.js` | tests |
| Security | secret redaction, zip limits, rate limits, prompt-injection rule | `ingest.py`, `extract.py`, `files.js`, `server.py` | tests |

## Risks and how they are handled
- **Over-fitting to the evaluation:** three held-out sets, written before the changes they measure. The Hebrew vocabulary is general rather than built from them, and the report says that the author wrote both.
- **JS and Python drift:** the existing parity tests cover every scoring change.
- **Latency from the rewrite:** it runs only for Hebrew or conceptual questions, with a 4 s cap; the investigation makes no model calls.
- **Free-tier limits:** history needs a token, so without one the history that is already stored is kept; the rewrite fails silently back to plain search.
