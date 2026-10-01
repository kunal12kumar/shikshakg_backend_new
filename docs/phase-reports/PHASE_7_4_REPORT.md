# Phase 7.4 report — adaptive practice (`AI_ADAPTIVE`)

Branch `phase/7-analytics` · 2026-10-01 · no migration (uses `tests.test_type = AI_ADAPTIVE`, already allowed) · plan: [`docs/PHASE_7_PLAN.md`](../PHASE_7_PLAN.md), plan §12.

## Endpoint

`POST /api/v1/analytics/practice/adaptive` `{exam_slug, count (1-100, default 20; the exam policy caps it, 30 by default), language hi|en|bilingual}` with a required `Idempotency-Key`. `201` with the new test, `200` with `reused: true` on a retry. The student then attempts the test through `POST /tests/{id}/attempts` (an ordinary owner-only `ready` test). 10/min, `no-store`. Errors: 400 `idempotency_key_required` / `count_too_large`, 404 `exam_not_found` / `no_questions_available`, 422 bad count, 429 `ai_quota_exceeded`.

## How a test is chosen

Nothing is generated; the test is built synchronously from the vetted bank in one transaction, with the same sources and access rule as bank-first AI practice (published AI questions, then PYQs the student may study; recently seen questions are skipped).

1. **Overdue mistakes first**, most overdue first, capped at 30 % of the test (at least one when any are due and the test has more than one place). They are served even if recently seen.
2. **Topic priority** = (1 - mastery) x the exam's weight for the topic, with weight relative to the mean of the weights staff have set (a topic with no weight counts as average; if none are set, priority is pure weakness). Mastery is today's value from 7.2; a syllabus topic never practised sits at the 50 % prior.
3. **Spread** over the top 5 topics by priority, **largest-remainder** allocation so the counts add up exactly.
4. **Difficulty**: one step above the student's level in the topic (mastery under 40 % = easy -> medium, under 70 % = medium -> hard, else hard). It orders the pool (closest to target first, AI before PYQ within a distance, then the helpers' stable order); it never removes questions.
5. **Shortfall** (a topic's pool is too small): the unmet places are offered to every topic down the full priority ranking.
6. Open mistakes that are not yet due are excluded from the topic pools (they belong to revision, not new practice).

The reasoning is stored in `selection_config` and returned: per topic the mastery, exam weight, priority, level, target difficulty, planned and selected counts, plus `algorithm_version` and the count of overdue mistakes. This is the plan's "rationale stored in `selection_config`".

**Quota.** The same unit as an AI practice request (`charges_for`: exam daily allowance with the test-series product, free monthly otherwise; staff count as having access). The debit and the search share one transaction, so a search that finds nothing returns 404 and charges nothing (tested). The quota key is namespaced `adaptive:` so it cannot collide with a practice request that happens to use the same Idempotency-Key. Retries are serialised by a per-(user, key) advisory lock; 6 concurrent retries produce exactly one `201`, one test and one charge (tested).

## Code

`adaptive_plan.py` (pure: levels, targets, priorities, allocation, revision slots), `adaptive.py` (service). To reuse the bank-first pool helpers without duplicating them, four helpers in `ai/practice.py` lost their leading underscore (`recently_seen`, `published_ai`, `pyq_pool`, `has_language`); behaviour unchanged.

## Tests (34 new)

Unit (`test_adaptive_plan.py`, 27 with parametrisation): level boundaries and the one-step-up cap; difficulty distance; weak outranks strong; a high exam weight can lift a stronger topic over a weaker, low-weight one; unweighted topics count as average and all-unweighted is pure weakness; allocation always sums to the request, is proportional, deterministic, splits all-zero weights evenly; plan keeps only the top 5 and fills the request; nothing to plan; revision slots. Integration (`test_analytics_adaptive.py`, 7): auth/key/exam/count validation including `count_too_large`; weak history topic gets all 3 of its questions and the strong topic only the spilled shortfall, with the rationale returned and the test attemptable; an overdue mistake is included and flagged; concurrent retries make one test and one charge; a new key makes a new test and a second charge; privacy (another user gets 404); free quota gives 201 x3 then 429, and a search with no questions charges nothing.

## Not verified / remaining risks

- **No evidence it helps students learn.** The rules (30 % revision, top 5 topics, one step up, 40 / 70 level cut-offs) are my starting values; there is no experiment, no teacher review, and the mastery score they depend on is itself uncalibrated (7.2).
- Difficulty labels come from question authors (and AI), not from the measured `empirical_difficulty` of 7.1; they could be swapped in once enough attempts exist.
- With only a handful of questions per topic (the dev data) the shortfall path dominates; on a real bank the first pass should fill. Not tested at scale.
- Exam weights are all NULL in the dev seed, so the weight path is unit-tested but only the unweighted path is exercised end to end.
- No cooldown or per-exam policy for the 30 % / 5-topic settings; they are constants in `adaptive_plan.py`.
- Pools are capped at 500 candidates per topic by the existing helpers.
- Two practice tests with different keys can pick overlapping questions, because "recently seen" only sees tests that already exist.
- Not load-tested; each request does one query per candidate topic's pool (at most the top 5 plus any shortfall walk).

Full suite: 837 passed, 1 skipped (tesseract not installed) in 599 s.
