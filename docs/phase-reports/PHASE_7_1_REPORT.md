# Phase 7.1 report — time quadrants and question statistics

Branch `phase/7-analytics` · 2026-10-01 · migration `3643ce722e8b` · plan: [`docs/PHASE_7_PLAN.md`](../PHASE_7_PLAN.md).

## What was built

- **`attempt_answer_signals`** (PK attempt, question): one `fast_correct | fast_wrong | slow_correct | slow_wrong` signal per *graded* answer (skipped answers get none), with the student's time, the benchmark used, and its source (`population` or `blueprint`). Written by the attempt-submitted consumer in the same transaction as the mistake book and the `analytics_status = done` flip.
- **Benchmark rule** (`signals.choose_benchmark`): the question's population median (`question_stats.p50_time_ms`) once it has at least `ANALYTICS_MIN_BENCHMARK_ATTEMPTS` (30) attempts, otherwise the test's average (`duration_seconds * 1000 / total_questions`). Time at or under the benchmark is fast. Never below 1 ms.
- **Write-once signals.** `INSERT … ON CONFLICT DO NOTHING`: the benchmark in force at first processing is kept. Replaying an event after the statistics have moved returns 0 rows written and leaves the verdict unchanged (tested). This is the deliberate choice for replay determinism, because the benchmark itself changes nightly.
- **`question_stats`** (PK question): attempts, correct, `correct_rate` (4 dp, half-up), `p50/p90_time_ms` (`percentile_cont` over answers with a measured time, `time_spent_ms > 0`), `empirical_difficulty` (1 − rate, only with at least 30 attempts, otherwise NULL), `suspicious` (at least 20 attempts and a correct rate under 0.10), `computed_at`. `updated_at` trigger, partial index on `suspicious`, index on `computed_at`.
- **Nightly pass** (*the stale-question scan described here was replaced in 7.5 by a dirty set and an index on `attempt_answers.question_id`, after measuring it: see* `PHASE_7_5_REPORT.md`) `analytics.refresh_question_stats` (beat, 21:00 UTC = 02:30 IST): finds questions with graded answers in closed attempts submitted after their `computed_at` (or never computed), walks them in id order in batches of `ANALYTICS_STATS_BATCH` (500) with a keyset, recomputes each from its full history and upserts. Capped at 200 batches per pass. `computed_at` is written five minutes in the past so an attempt that was mid-commit during the read is picked up next time instead of lost.
- **API:** `GET /api/v1/analytics/attempts/{attempt_id}/signals` (own closed attempt only; foreign or unknown id is 404, in progress is 409, `ready:false` until the consumer has run; quadrant counts plus per-question rows; 60/min, `no-store`). `GET /api/v1/admin/analytics/suspicious-questions` (admin only; worst first; a prompt to re-check the key, not a verdict).

## Tests (17 new)

Unit (`test_time_signals.py`, 10 incl. parametrised): all four quadrants and the exact-boundary-is-fast rule, population vs blueprint choice, no stats or unmeasured p50 falls back, benchmark never zero, rate rounding, suspicious needs both enough attempts and a rate strictly below the bar. Integration (`test_analytics_signals.py`, 6): quadrants against blueprint time and skipped answers get none; replay after statistics change writes nothing and keeps the verdict; population median becomes the benchmark at 40 attempts; stats recomputed twice give identical rows, flag a hard question, and leave nothing stale; signals endpoint privacy/409/ready; suspicious list is staff-only. Plus one worker test: the nightly task builds stats and the consumer writes signals. Gates: ruff, format, mypy (165 app files), import-linter (4 kept), `alembic check`, migration round trip.

## Not verified / remaining risks

- **No EXPLAIN or load test.** The stale-question query joins `attempt_answers` (PK scan) to `test_attempts` and has no supporting index; at millions of answers a nightly full scan may be too slow. Not measured, so no index was added on speculation.
- Blueprint fallback treats every question in a test as equally long; a long passage question will look "slow".
- Population median mixes all students and all contexts (PYQ, AI practice, mock tests); time pressure differs between them.
- Thresholds (30 attempts, 20 attempts, 10 %) are placeholders. `suspicious` only flags; nothing is pulled into review automatically, and report counts are not used yet.
- Signals exist only for attempts processed after this release; no backfill.
- Answers with `time_spent_ms = 0` are classed fast but are excluded from percentiles.

Full suite: 765 passed, 1 skipped (tesseract not installed) in 1742 s.
