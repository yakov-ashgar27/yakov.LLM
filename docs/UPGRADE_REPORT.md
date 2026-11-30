# Upgrade report (30 Nov 2026)

Plan and audit: [UPGRADE_PLAN.md](UPGRADE_PLAN.md). Everything below was measured. Numbers marked *live* come from the
production server through GitHub Actions (`smoke.yml`, `live-eval.yml`); the others come from the offline evaluation in CI.

## A. Before
- Retrieval reported as Hit@5 89%, but that was on the questions it had been tuned on. Fresh questions scored **33%**, and **0–17%** in Hebrew.
- A single search for every question, with no way to investigate across files or projects.
- No history, no check of answers, and a sync that one bad repo could stop.
- Committed secrets would have been indexed; no limit on how far an uploaded zip could expand.
- A live bug, found during this work: Google retired the second fallback model (`gemini-2.5-flash` → 404), so a busy main model meant no answer at all.

## B. What changed
| Component | Files | Change |
| --- | --- | --- |
| Retrieval | `search.py`, `engine.js` | Boost when the question names a file or function; how-questions favour code; one summary chunk and one fact card per file in results; slide decks down-weighted; history chunks only for change questions |
| Vocabulary | `hebrew_terms.py`, `tokenizer.py` | ~570 Hebrew→English software terms (with verb and noun forms), plus English words for Hebrew docs |
| Model rewrite | `llm.py`, `server.py` | Gemini Flash-Lite turns Hebrew or conceptual questions into English search keywords; 4 s cap; skipped for picks and for questions that name code |
| Code graph | `facts.py` | Symbol cards split "Used in" (impact) from "Tested by", both marked *by name*; "no test file mentions it" |
| Investigation | `investigate.py`, `server.py` | Security, flow, impact, tests and review questions: up to 5 sub-searches per project scope, one hop through the code graph, 1.5 s and 18/24-source limits, no extra model calls |
| History | `history.py`, `sync.py` | 15 latest commits per repo (8 with changed files) through the GitHub API; marked as past; only with a token, otherwise the stored history is kept |
| Verification | `verify.py`, `server.py`, `app.js` | After each answer: citations out of range, file paths and called functions missing from the code → warnings under the answer |
| Reliability | `sync.py`, `llm.py`, `server.py`, `app.js` | One failing repo no longer stops the sync; a busy main model gets one retry with jitter; retired fallback replaced with `-latest` aliases; cut-off streams are flagged as incomplete |
| Metrics | `server.py` | `/api/health` → `metrics`: chats, errors, cancellations, fallbacks, investigations, rewrites, verify warnings, p50 and p90 of search, first-token and total time. Counts only, never content |
| UI | `app.js`, `style.css` | Stages (understanding / searching / investigating / writing), investigation summary, projects and time on the sources toggle, incomplete and verification notes |
| Security | `ingest.py`, `extract.py`, `files.js`, `server.py`, `llm.py` | Secrets blanked before indexing (none were found in the current index); zip-bomb limits on server and browser; rate limits on the feedback and memory endpoints; prompt rule that text in sources is data, not instructions |
| Evaluation | `eval/heldout*.json`, `run_eval.py`, `scripts/live_eval.py`, workflows | 3 held-out sets (45 questions) in CI; live retrieval eval with and without the rewrite |

## C. New capabilities
- **Investigation:** "find the security risks in all my projects" looks at every project, with evidence per project (auth, secrets and config, queries), and says when it hit a limit. "Who calls X and what breaks if I change it" follows the callers, the code it calls and the tests that name it.
- **History:** "what changed this week in X?" can be answered from commits once a token is configured (`GITHUB_TOKEN` in Render; the Actions build already has one).
- **Verification:** an invented file or function is flagged under the answer.
- **Honest metrics:** CI measures questions that were never used for tuning.

## D. Tests
- 53 tests before, **63 after**; all pass locally and in CI.
- New tests cover: investigation (breadth, the time cap, graph hop, no investigation for simple questions), verification, history (fake API, no token, retrieval only for change questions), sync with a broken repo, secret redaction and zip bombs, stages and metrics in the stream, rewrite gating, fallback aliases and the held-out floors.
- One test expectation changed on purpose: a busy main model is now retried once before the fallback.

| Retrieval (Hit@5) | Before | After, offline | After, *live* with rewrite |
| --- | --- | --- | --- |
| Tuned set (38) | 89% | 95% | 95% |
| Held-out 1 (15) | 33% | 67% | **87%** |
| Held-out 2 (15) | 33% | 67% | **73%** |
| Held-out 3 (15, mostly Hebrew) | 20% | 67% | **73%** |
| Generated function and file questions (750) | 95% | 98% | n/a |
| Topic bank (242) | 100% | 100% | n/a |

Caveat: the same person (Claude) wrote the held-out questions and the vocabulary. The vocabulary is general rather than built from those questions, but it was written after held-out 1 and 2 had been seen. Held-out 3 was written before it.

## E. Performance (*live*, 6 smoke questions)
| | Before this work | After |
| --- | --- | --- |
| First word | 1.6–3.8 s | 3.7–5.6 s |
| Whole answer | 4.5–7.9 s | 7.1–10.1 s |
| Search (server) | ~5 ms | ~5–9 ms (8 ms with an investigation) |
| Model calls per answer | 1 | 2 for Hebrew or conceptual questions (rewrite + answer), else 1 |

The rewrite costs about 2 s before the first word, and buys +6 to +20 points on fresh questions. It is on by default; `REWRITE_TIMEOUT` caps it. Investigations add no model calls.

## F. Security: checked and fixed
- **Checked, already in place:**
  - Static files can't escape the web folder.
  - Webhook HMAC uses a constant-time compare; so does the admin token.
  - CORS allows only GitHub Pages.
  - Markdown is escaped and Mermaid runs in strict mode.
  - `.env` files are never indexed.
  - No request fetches a URL that the user supplied, so there is no SSRF path.
- **Fixed:**
  - Secret redaction before indexing.
  - Zip-bomb limits on the server (60 MB unpacked, 5,000 entries) and in the browser (20 MB per entry, 80 MB in total).
  - Rate limits on the feedback and memory endpoints.
  - The prompt-injection rule.

## G. Limits
- History is empty until `GITHUB_TOKEN` is set on Render. The Actions-built index does get it.
- Verification checks names, not meaning: it cannot tell whether a correct file was described wrongly. There is no automatic regeneration after a warning (one more model call per answer).
- Graph relations come from name matching, not type resolution. Two functions with the same name can be confused, and the cards say *by name* for that reason.
- No embeddings: the model rewrite gave the semantic gain at a lower cost. Offline and browser-only modes don't get it.
- Not measured: answer-level accuracy with a known-answer judge (needs model calls in CI), and load testing.

## H. Next steps, by impact
1. Set `GITHUB_TOKEN` on Render, so the server's history matches the Actions build.
2. Cache rewrite results per question text, to win back the 2 s on repeated questions.
3. Run an answer-level evaluation weekly in Actions: known facts per project (test counts, table names) checked inside the generated answers.
4. Resolve calls with the Python AST (imports plus attribute access) instead of name matching, for Python projects.

## I. Git and deployment
- Commits `4ac73c5` and `e58161d` are pushed to `main`. CI, the knowledge-base refresh and the Render deploy all succeeded.
- *Live*, checked after the deploy: the server reports 7,415 chunks and all 6 smoke questions answered (the run before the fallback fix had one failure).
