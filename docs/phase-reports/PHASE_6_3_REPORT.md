# Phase 6.3 report — bank-first AI practice tests (technical)

Branch `phase/6-ai-rag` · 2026-10-01. No schema migration: the job is an `ai_generation_runs` row (`mode='topic'`), the deliverable a `tests` row (`test_type='AI_TOPIC'`, owner = student, status `generating` → `ready`/`failed`), both from earlier phases. `alembic check` clean.

## API (`/api/v1/ai`, student)

| Endpoint | Behaviour |
|---|---|
| `POST /practice-tests` | 202 + `PracticeJobOut`. Requires `Idempotency-Key` (≤128 chars, else 400 `idempotency_key_required`). Body `{exam_slug, topic_slug, count 1..100, language hi|en|bilingual}`; `count` also capped by policy `max_questions_per_request` (400 `count_too_large`). Rate limit 6/min/user. 429 `ai_quota_exceeded` with `{quota_key, limit, used, resets_at}` |
| `GET /practice-tests/{job_id}` | owner only (404 otherwise): `status` pending/running/succeeded/partial/failed, `test_id`, `test_status`, `requested`, `selected`, `error_code` |
| `GET /quota?exam_slug=` | `free_monthly` or `exam_daily` status for the caller's current access |

Staff count as having exam access for quota purposes. The attempt itself uses the existing `/tests/{id}/attempts` flow; `ensure_test_access` already treats owner tests as owner-only and requires `ready`.

## Request transaction (one DB transaction)

replay lookup `(user_id, idempotency_key)` → exam and topic resolution → effective policy (`PolicyService.get_effective`) → count cap → entitlement check (`TEST_SERIES_ACCESS`) → `QuotaService.debit` (ledger key `"{user_id}:{Idempotency-Key}"`, savepoint, atomic conditional upsert) → insert `Test(generating)` + `AiGenerationRun(pending, policy snapshot, scope {test_id, topic_id, subject_id, language, quota_key})` → `publish_event('ai.practice_requested')`. A unique-violation on `uq_ai_generation_runs_user_idempotency` (concurrent replay) is caught and answered with the winner's job; the loser's transaction, including its charge, rolled back.

## Worker (`practice.run_practice_job`)

1. Claim: `UPDATE … SET status='running' WHERE status='pending' OR (status='running' AND updated_at < now − lease)`; no row → `skipped`.
2. Assemble in one transaction under `FOR UPDATE` on run and test: seen-set = questions in the user's own tests from the last `practice_recent_days` (policy, default 30); published `AI_GENERATED` questions of the topic with a translation in the requested language, ordered by `md5(id || run_id)` (reproducible per job); if short, PYQ pool via `pyq_questions_query` with `pyq_access` (full vs free-preview) and shared-pool scopes, language-filtered; shuffle with `Random(run_id)`.
3. Nothing found → `_mark_failed`: test `failed`, run `failed` (`no_questions_available`), `QuotaService.refund` (keyed to the request) in the same transaction.
4. Else insert one section and the `test_questions`, then finish the test with a conditional `UPDATE … WHERE status='generating'`; run → `succeeded` (no shortfall) or `partial`. `selection_config` records requested/selected/ai/pyq_fill/shortfall/run_id.
5. Unexpected exception → `_fail` in a fresh transaction (same refund path), error `internal_error`.

Sweep `ai.sweep_practice_jobs` (beat, 60 s) re-dispatches runs pending > 120 s or running past the lease (600 s). Tasks: `ai.handle_practice_requested` (outbox consumer), `ai.process_practice_job`, `ai.sweep_practice_jobs`, `ai.handle_bank_fill_requested`.

## Bank fill (optional)

When `gap > 0`, policy `bank_fill_enabled` (default **false**) and no practice run for the same exam/topic flagged `bank_fill_requested` within `bank_fill_cooldown_hours` (default 6), the assembling transaction publishes `ai.bank_fill_requested {exam_id, topic_id, count=min(2·gap, 10)}`. The task re-reads the switch, picks up to 10 published PYQs of the topic (day-seeded sample) as sources, and runs the 6.2 `GenerationPipeline` (`mode=bank_fill`, persisted, in review). `bank_fill.run_bank_fill` takes the pipeline builder as an argument and closes it afterwards (`GenerationPipeline.aclose`).

## Policy additions

`practice_recent_days` 30, `bank_fill_enabled` false, `bank_fill_cooldown_hours` 6. `AiRuntime` gained an optional `redis` field.

## Tests (27 new)

`test_ai_practice.py` (22): auth and idempotency header; 202 + pending job + generating test + outbox payload; full flow to an attemptable test with hidden answers; in-review/draft questions never served and quota refunded; replay and distinct keys; quota exhaustion 429 with details; quota endpoint (free then exam-daily after purchase); PYQ top-up for a paying student; free students limited to free-preview PYQs; short test delivered with shortfall recorded; no repeat of recently seen questions; owner-only jobs and tests; second run `skipped`; six concurrent workers build the test once; crash → failed + refund; eight concurrent requests against quota 3 → exactly three jobs/tests/charges; six concurrent replays → one job, one charge; bad requests; stale-job detection; bank-fill off by default, once per cooldown, never without a shortfall. `test_ai_practice_tasks.py` (5): event consumer + redelivery, missing event, sweep dispatch, bank-fill source selection/closing/mode, bank-fill disabled or no sources creates nothing.

Gates: ruff, format, mypy (155 app files), import-linter (4 kept), `alembic check` clean. Full suite: 665 passed, 1 skipped (Tesseract not installed).

## Not verified / remaining risks

- In-process tests only (no Docker API/worker run, no load test, no EXPLAIN for the seen-set and pool queries).
- Quota unit/limits are placeholders; a 100-question request costs the same as a 1-question one (count is capped by policy at 30).
- The seen-set joins `test_questions` for the user's last 30 days of tests; fine for individual volumes, not profiled.
- If the AI question bank for a topic is empty (the normal state until staff publish generated questions) tests are PYQ-only, so the product is effectively "PYQ practice with a quota" until review catches up.
- Bank-fill from this trigger was tested with a stand-in pipeline; the live pipeline was exercised in 6.2.
- The 6.2 open items still apply to anything generated: thresholds provisional, Wikipedia contact placeholder, human review required.

Full suite: 665 passed, 1 skipped (tesseract not installed) in 870 s.
