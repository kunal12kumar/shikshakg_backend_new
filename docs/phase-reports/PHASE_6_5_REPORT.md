# Phase 6.5 report — performance insights (technical)

Branch `phase/6-ai-rag` · 2026-10-01 · no migration (reads `attempt_topic_stats`, which Phase 3 already writes at submit).

## Endpoint

`GET /api/v1/ai/insights?exam_slug=…[&language=hi|en]` → `InsightOut {exam_slug, language, strengths, focus, next_step, source: ai|template, attempt_count, topic_count}`. 10/min/user, `Cache-Control: private, no-store`. Errors: 404 `exam_not_found`, 404 `no_attempts` (no submitted attempt with topic stats). Language defaults to the most recent attempt's.

## Flow (`InsightService`)

1. **Facts, in SQL.** The caller's last 20 `submitted`/`auto_submitted` attempts for the exam; `attempt_topic_stats` summed per topic (total, attempted, correct, incorrect, time). Per topic the service pre-computes `accuracy_pct` (one decimal, as text), `avg_seconds_per_question` (integer) and `small_sample` (fewer than 5 answered questions). Overall attempted/correct/accuracy likewise. Topics are sorted weakest first. The model is never asked to calculate.
2. **Facts JSON** (`InsightFacts.to_json`): exam slug, attempt count, overall, topics with names. No user, attempt or topic ids. Hindi stays unescaped.
3. **Cache.** Redis `ai:insight:<sha256(prompt label+hash, language, facts json)>`, 1 h. The key has no user id, so it changes whenever the numbers change and is never reused across different data. Only validated model output is stored; a template is never cached. Redis errors fail open.
4. **Model.** `converse_text` on `LLM_MODEL_INSIGHT` (Nova Pro, already configured), temperature 0.3, max 500 tokens, in a thread under the shared Bedrock semaphore. Prompt `insight/v1`: facts only, copy numbers verbatim, hedge on `small_sample`, no predictions, tags `<strengths><focus><next_step>`.
5. **Validation** (`validate_insight`): all three tags present exactly once; none empty or over 400 chars; **every number (ASCII or Devanagari) in the output must occur in the facts JSON**.
6. **Retry, then template.** One retry on validation failure or provider error; then a deterministic template built from the facts (weakest three topics with attempts, strongest above 50 %), in Hindi or English. The template contains no numbers, so it cannot violate its own rule (tested).

## Live check (real Nova Pro, 3 fact sets × 2 languages × 2 runs)

12/12 usable on the first call; no retries were needed. About 460–690 input and 77–100 output tokens, so roughly a tenth of a cent. Outputs stayed within the facts, hedged the 2-question topic, and copied figures verbatim (`87.5`, `30.0`).

Observed, not fixed: in Hindi the model translates topic names ("Gupta Age" → "गुप्त काल"), which the prompt forbids ("name topics exactly as given"). It reads naturally, so I left it. It cannot affect numbers. In the "all strong" case it names the lowest topic as the focus even at 88.9 %, which is true but mild.

## Tests (24 new)

Unit (`test_insight_validation.py`, 13): parser (3 tags; missing/repeated rejected), clean note passes, Devanagari digits accepted, invented and rounded numbers rejected, empty and oversized sections, facts JSON has no ids and keeps Hindi readable, template sorts numerically (a string sort would put "9.0" after "50.0"), Hindi template, topics with nothing attempted ignored. Integration (`test_ai_insights.py`, 11 incl. parametrised): 401; unknown exam / no attempts (model not called); stats come from the caller's own attempt and the prompt carries no ids; language override; another user never sees someone else's data; invented-number and garbage output → one retry then template; provider failure → template; no model configured → template; unchanged facts → one model call; a template is not cached and a recovered model is used next time. Gates: ruff, format, mypy (157 app files), import-linter, `alembic check`. Full suite: see closing line.

## Not verified / remaining risks

- **No cap for free students.** Unlike explanations, insights are metered only by the 10/min rate limit and the 1 h cache. At ≈ $0.001 a call this is cheap, but it is a product decision (see summary).
- Quality judged by me on three synthetic fact sets, not real students or a coach.
- Insights use the last 20 submitted attempts only; there is no trend over time (that would need stored snapshots).
- `small_sample` threshold (5 answered questions) and the 20-attempt window are constants, not policy values.
- The facts mix attempts across tests of different difficulty; accuracy is raw, not difficulty-adjusted.
- Topic names the model translates in Hindi are not checked.
- In-process tests only; no load test.

Full suite: 719 passed, 1 skipped (tesseract not installed) in 597 s.
