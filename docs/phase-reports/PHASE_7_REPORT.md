# Phase 7 report — Performance Intelligence (technical roll-up)

Branch `phase/7-analytics` · 2026-10-01 · plan: [`docs/PHASE_7_PLAN.md`](../PHASE_7_PLAN.md) (plan §13) · detail per sub-phase in `PHASE_7_0` … `PHASE_7_5` reports · measurements in [`phase-7-explain.md`](phase-7-explain.md).

## What exists

| Sub-phase | Delivered | Commit |
|---|---|---|
| 7.0 | `analytics` module; real attempt-submitted consumer; **mistake book** (fold from history, IST revision ladder 1/3/7/21, resolve after 3 correct); `GET /analytics/mistakes` | 5d58574 |
| 7.1 | **Time quadrants** (write-once signals with their benchmark); **nightly question stats** (attempts, rate, p50/p90, empirical difficulty, suspicious flag); `GET /analytics/attempts/{id}/signals`; admin `GET /admin/analytics/suspicious-questions` | 4eec6f8 |
| 7.2 | **Topic mastery v1** (evidence stored, decay applied on read, confidence); `GET /analytics/mastery` | edb40ec |
| 7.3 | **Rule-based error classes**; 7-day revision schedule; **practice my mistakes** `POST /analytics/practice/mistakes` | 3348cb4 |
| 7.4 | **Adaptive practice** `POST /analytics/practice/adaptive` (AI_ADAPTIVE, bank-first, stored rationale, shared AI quota) | 4044cc7 |
| 7.5 | One transactional pipeline, recovery sweep and backfill, full-layer replay and concurrency tests, dirty-set statistics, scale measurement | (see git log) |

AI insights (plan §13's last item) shipped earlier, in 6.5.

## Design rules that held throughout

1. **Derived state is refolded from the answer history, never incremented.** Mistake book, mastery evidence and question stats are pure functions of the history, so a duplicate, replayed or out-of-order event lands on the same rows. Signals are the one write-once exception, and store the benchmark they used for that reason.
2. **Scores that depend on "now" are computed on read** (mastery decay), so the stored rows stay replayable.
3. **Hints, not verdicts.** Time quadrants and error classes carry versions; the API and docs call them hints.
4. **Every parameter is a placeholder** (ladder, resolve streak, half-life, priors, AI weight, level cut-offs, 30 % revision share, top-5 topics, 30/20/10 % statistics thresholds), stored with the algorithm version where it changes stored data.

## Data model and jobs

Tables: `mistake_book`, `attempt_answer_signals` (+ `error_class`, `classifier_version`), `question_stats`, `question_stats_dirty`, `user_topic_mastery`. New indexes: partial `test_attempts(submitted_at)` for pending analytics, `attempt_answers(question_id)`. Six migrations, each round-tripped; `alembic check` clean. Beat: `analytics.refresh_question_stats` (02:30 IST), `analytics.sweep_pending` (every 5 minutes). The attempt-submitted outbox event now drives `process_attempt`.

## Endpoints

| Endpoint | Notes |
|---|---|
| `GET /analytics/mistakes` | counts, 7-day `upcoming`, due-first list; own data |
| `GET /analytics/mastery` | weakest first, with confidence and an evidence label |
| `GET /analytics/attempts/{id}/signals` | own closed attempt; quadrants and error classes |
| `POST /analytics/practice/mistakes` | owner-only test from open mistakes; Idempotency-Key; no quota |
| `POST /analytics/practice/adaptive` | owner-only test; Idempotency-Key; same AI quota unit; rationale returned |
| `GET /admin/analytics/suspicious-questions` | admin only |

All student endpoints are rate-limited and `Cache-Control: private, no-store`.

## Failure taxonomy

| Failure | Handled by | Student-visible effect |
|---|---|---|
| Event lost, or attempt predates analytics | `sweep_pending` (5 min), same pipeline | analytics appear a few minutes late |
| Event delivered twice / out of order | refold from history; message receipt | none |
| One step of the pipeline fails | single transaction; attempt stays `pending`; Celery retry | none |
| Two attempts of one student processed at once | fixed write order; refold | none (tested with 16 overlapping runs) |
| Stats pass crashes mid-batch | claim and recompute in one transaction | none |
| Retry or double-click on a practice request | advisory lock per (user, key) | same test returned, one charge |
| No questions found for adaptive practice | debit rolls back with the search | clear 404, nothing charged |
| Free quota used up | atomic debit | 429 with reset time |
| Question retired or unpublished after being answered | excluded from practice pools; stays in history | fewer questions than requested |
| Algorithm or parameter change | `algorithm_version`, stored half-life | old rows stay explainable |

## Verification

Suite: see the closing line. New tests across Phase 7: 13 + 17 + 14 + 24 + 34 + 5 = 107, all on real PostgreSQL where the database matters. Replay equality over all four derived tables, atomic failure, 16-way concurrency, SKIP LOCKED claim disjointness, idempotent concurrent practice requests, and privacy probes (another user's attempt, test or data is a 404; non-admin on the admin route is 403). No Bedrock calls are made by any Phase 7 code, so there is no live-model check.

## Not verified / remaining risks

- **No evidence that any of it helps students learn or improves outcomes.** Mastery, difficulty stretch, error classes and revision spacing are plausible rules with uncalibrated numbers; there has been no experiment, teacher review or real learner data. The adaptive test's usefulness in particular is unproven.
- Exam topic weights are empty in the dev data, so the weighting path is proven by unit tests only.
- Synthetic, single-node measurements only (see 7.5); no load test with the whole system running; a hot question with millions of answers will make its stats refresh expensive.
- A permanently failing attempt is retried every 5 minutes forever; no dead-letter state; no alert on the size of the dirty set.
- Everyone's "day" is IST; there is no per-user time zone.
- Mastery is per exam; no subject rollup, trend, or cross-exam transfer.
- The mistake book, revision and practice-my-mistakes are not behind any entitlement (open owner question). No LLM error classifier (optional in the plan, not requested).
- Only tests submitted after this release have live analytics; older ones are filled in by the sweep at about 6 per second per worker.

## Open owner decisions

1. Should the mistake book, revision and "practice my mistakes" be free for everyone or only for paid students?
2. Do you want the optional AI error classifier (never shown as certain)?
3. All numbers above, and the quota units from Phase 6 (`free_monthly_units`, `exam_daily_units`, `free_explanations_daily`), are mine until you confirm or real data replaces them.
4. Who is the first reader of the suspicious-questions list?

Full suite after 7.5: 842 passed, 1 skipped (tesseract not installed).
