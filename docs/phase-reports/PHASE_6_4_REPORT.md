# Phase 6.4 report — explanations (technical)

Branch `phase/6-ai-rag` · 2026-10-01 · migration `b0c249fe922a` (down: `2c3a586f8109`). Upgrade, downgrade, upgrade and `alembic check` clean.

## Schema

`question_explanations`: `id`, `question_id` (FK CASCADE), `language`, `chosen` (letters joined in order, `''` for skipped), `prompt_version`, `basis_hash bytea(32)`, `why_wrong`, `why_right`, `model`, `input_tokens`, `output_tokens`, `created_at`. UNIQUE `(question_id, language, chosen, prompt_version, basis_hash)`. No user column: the cache is shared. `basis_hash` = SHA-256 of the normalised stem, each option, the key letters and the staff explanation, so an edit orphans old rows.

## Endpoint

`GET /api/v1/attempts/{attempt_id}/questions/{question_id}/explanation[?language=hi|en]` → `ExplanationOut {question_id, language, chosen[], correct[], is_correct, why_wrong|null, why_right, source: ai|cache|stored}`. 30/min/user, `Cache-Control: private, no-store`. Errors: 404 `attempt_not_found` (also other users' attempts), 404 `question_not_found` (not in the attempt's test), 409 `attempt_in_progress`, 502 `explanation_unavailable`.

## Flow (`ExplanationService`)

1. `_basis`: own attempt, not in progress, question in the attempt's test, translation (requested language, else attempt language, else any), the student's `selected_options`, subject/topic names, content digest.
2. Cache lookup by (question, language, chosen letters, prompt label, digest) → `source=cache`.
3. Miss: Redis `SET NX EX 25` single-flight (fail open); the loser polls for the winner's row for up to 25 s, then generates itself.
4. `converse_text` on `LLM_MODEL_EXPLAIN` through the shared Bedrock semaphore, temperature 0.2, max 700 tokens. Prompt `explanation/v2`: key and choice injected as facts; strict "only what is in the question, options, reference explanation" rules; tag output `<key><chosen><why_wrong><why_right>`.
5. `validate_output`: echoed key set equals the real key set; echoed choice equals the real choice (`NONE` for skipped); `why_right` non-empty; `why_wrong` present when a wrong option was chosen; length ≤ 1200; script matches the language; **no number (ASCII or Devanagari digits) absent from stem + options + staff explanation**.
6. Valid → insert (`ON CONFLICT DO NOTHING`), log tokens and estimated cost, `source=ai`. Provider error, parse error or validation failure → staff explanation (`source=stored`, `why_wrong` null) or 502 if none. Rejected output is never cached.

## Free-tier daily cap

`PolicyValues.free_explanations_daily` (placeholder 5). `quota.explain_charge(policy, has_exam_access)` returns a daily `explain_daily` charge for students without `TEST_SERIES_ACCESS` (staff count as having access) and `None` for entitled students. `ExplanationService` (given `PolicyService` and `QuotaService`) debits before delivering, in its own transaction, with idempotency key `explain:{user}:{attempt}:{question}:{IST date}`: re-viewing the same question the same day replays the key and is free, and the next day is a new key. A zero cap blocks free students entirely (amount 1 > limit 0). If delivery ends in `explanation_unavailable` (502) the debit is refunded by that key. Over the cap: 429 `ai_quota_exceeded` with `{quota_key: explain_daily, limit, used, resets_at}`, and the model is never called. `GET /ai/quota?kind=explanations` returns `used/limit/remaining/resets_at`, with `limit`, `remaining` and `resets_at` null for entitled students (`QuotaOut` fields became nullable; the default `kind=practice` response is unchanged).

## Model choice (live, 10 real Hindi PYQs, wrong option chosen)

| Model / prompt | Format-valid | Usable | Observation |
|---|---|---|---|
| Nova Lite, v1 | 6/6 | 3/6 | 3 outputs asserted false outside facts |
| Nova Lite, v2 | — | 1/10 | frequently omitted `why_right`, one parse error |
| Nova Pro, v2 | 10/10 | 10/10 | ~500 in / 60–90 out tokens; two true outside remarks |

`LLM_MODEL_EXPLAIN` default changed to `apac.amazon.nova-pro-v1:0` (plan §12.2 allows moving a route by evidence). Estimated cost per explanation ≈ $0.0007, once per (question, language, wrong choice).

## Tests (36 new)

Unit (`test_explanation_validation.py`, 13): parser strictness, each rejection reason, skipped-choice echo, invented-number guard. Integration (`test_ai_explanations.py`, 23 incl. parametrised, 6 of them for the cap: 429 with details and no model call, re-viewing is free, entitled students uncapped, usage endpoint, undelivered explanation not charged, zero cap): in-progress 409; owner-only/not-in-attempt/unauthenticated; fresh then cache with one model call and stored tokens/model/version; prompt contains key and choice; correct and skipped answers have no `why_wrong`; separate cache rows per language; cache keyed without user; wrong restated key rejected with stored fallback and nothing cached; provider failure and garbage output fall back; no explanation anywhere → 502; editing the stem retires the cache; six concurrent requests → one model call. Gates: ruff, format, mypy (156 app files), import-linter, `alembic check`. Full suite: see closing line.

## Not verified / remaining risks

- Quality assessed on 10 cases by me; Pro output is brief. Without staff explanations most output is deliberately minimal.
- Number guard only; invented names/events rely on prompt compliance.
- No quota metering (rate limit only); no multi-correct live test; in-process tests only; Redis single-flight waits are a polling loop (≤25 s) and fail open.
- Explanation language follows the attempt's language unless overridden; mixed-language attempts show one language per request.

Full suite: 695 passed, 1 skipped (tesseract) in 478 s.
