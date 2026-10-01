# Phase 7.2 report — topic mastery v1

Branch `phase/7-analytics` · 2026-10-01 · migration `9028cdfca869` · plan: [`docs/PHASE_7_PLAN.md`](../PHASE_7_PLAN.md), plan §13/§34.

## Model

Per (user, exam, topic) the table `user_topic_mastery` stores **evidence**, not a score:

- `weighted_right`, `weighted_total`: sums over the user's graded answers in closed attempts, each weighted by recency (`0.5 ^ (age / half_life)`, age measured back from the user's *latest* answer in that topic), by difficulty (right answer: easy 0.8, medium 1.0, hard 1.25; wrong answer counts `1 / that`, so a hard miss hurts less and an easy miss more) and by source (AI-generated questions x 0.7, PYQ and admin questions x 1.0).
- `attempted`, `correct` (raw counts), `last_answered_at` (the reference time), `half_life_days` (the half-life the evidence was folded with), `algorithm_version`.

The **score is computed on read** (`mastery.score`): decay the evidence by the time since `last_answered_at`, then `mastery = (2 + right) / (4 + total)` (a 2-right/2-wrong prior) and `confidence = total / (total + 5)`. Idle time therefore pulls a topic toward 50 % and lowers confidence with no background job. One lucky answer reads about 60 % with under 20 % confidence (tested).

Why evidence rather than a stored score: the score depends on "now", so storing it would make a replay differ from the original. Evidence depends only on the history, so recomputing it is idempotent and order-independent. The fold is pure (`fold_topic`); the algorithm sits behind `ALGORITHM_VERSION` and a v2 replaces `fold_topic` and `score` with no schema change.

## Wiring

- The attempt-submitted consumer now also calls `mastery.apply_attempt` (same transaction as mistakes, signals and the `analytics_status` flip). It finds the topics the attempt touched and refolds each from the user's history in that topic and exam. The history window hangs off the user's latest answer in those topics (400 days back, about 0.0001 weight at a 30-day half-life), not off the attempt being processed, so replaying an old attempt reads exactly what replaying the newest one reads.
- `GET /api/v1/analytics/mastery?exam_slug=…`: topics weakest first with `mastery_pct`, `confidence_pct`, `attempted`, `correct`, `last_practiced_at`, an `evidence` label (`low` under 40 % confidence, about 3 effective answers; `medium` under 70 %; `high`), plus `algorithm_version` and `half_life_days`. Own data only, 60/min, `no-store`, at most 500 topics.
- Settings (placeholders): `ANALYTICS_MASTERY_HALF_LIFE_DAYS` 30, prior 2/2, confidence k 5, AI weight 0.7. The difficulty weights are constants in code and belong to the algorithm version.

## Tests (14 new)

Unit (`test_topic_mastery.py`, 11): nothing to fold; evidence dated at the latest answer; hard-right outweighs easy-right; easy-wrong outweighs hard-wrong; a 30-day-old right answer weighs exactly 0.5 and an AI answer 0.7; the fold ignores input order and repeats; one lucky answer is not mastery; sustained success is high with high confidence; sustained failure is low; idle time lowers confidence and pulls toward the prior; scoring "before" the latest answer cannot inflate it. Integration (`test_analytics_mastery.py`, 3): per-topic evidence from one attempt; **replay**: three attempts, table deleted, rebuilt in a different order with repeats, identical (concurrency-test #12); API privacy, unknown exam, empty list, weakest-first, `low` evidence label, not visible to another user. Gates: ruff, format, mypy (166 app files), import-linter (4 kept), `alembic check`, migration round trip.

A test failure during the build changed one decision: two wrong answers to easy questions carry about 2.5 effective answers, which read as `medium` under my first 30 % cut-off. I raised the cut-offs to 40 % / 70 % so two answers cannot read as settled.

## Not verified / remaining risks

- **All weights and the half-life are my starting values**, not calibrated on real learners. Nothing here has been validated against whether mastery predicts later performance.
- **Changing the half-life** only affects a topic the next time the student practises it; each row records the half-life it used and the read path uses that stored value, so rows are individually consistent but mixed until touched.
- Mastery is per exam: the same topic studied under two exams has two rows. No cross-exam transfer.
- No subtopic rollup, no subject rollup, no trend over time (would need snapshots).
- AI and PYQ are only distinguished by a weight; they are not reported separately.
- Questions without a topic are excluded. Retired questions still count.
- Only attempts submitted after this release are counted; there is no backfill command.
- No EXPLAIN or load test; the refold reads the user's history in the touched topics (indexed by the attempt tables' existing keys, not a dedicated index).

Full suite: 779 passed, 1 skipped (tesseract not installed) in 689 s.
