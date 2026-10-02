# Phase 9.3 report — adaptive practice refinement

Branch `phase/9-advanced-intelligence` · 2026-10-02 · no migration · plan: [`docs/PHASE_9_PLAN.md`](../PHASE_9_PLAN.md) ("adaptive selection refinement"). Builds on 7.4 (adaptive practice), 7.1 (question statistics) and 9.1 (prerequisite graph).

## What changed in `POST /analytics/practice/adaptive`

1. **Weak foundations first (`adaptive_plan.with_foundations`, pure).** After the usual topic plan, each planned topic that is weak (mastery under 60 %) and has at least two places hands **30 % of its places (at least one, always leaving itself one)** to its weak or never-practised prerequisites, up to two, deepest foundation first (`graph.foundation_gaps`). A foundation already in the plan gains the places; one that is not is added. The test stays the same size: places move, none are added. The response's per-topic rationale gains `foundation_for` (the weaker topic it is there for), so the answer to "why is this topic here?" is visible. Prerequisites outside the known topic set are ignored.
2. **Measured difficulty (`effective_difficulty`).** Inside a topic, questions are ordered by nearness to the target difficulty using **what students achieved** once enough have answered (the 7.1 `empirical_difficulty` is set, 30+ attempts): a correct rate at or above 0.70 is easy, below 0.40 is hard, otherwise medium. Before that, and for questions with no statistics, the author's label is used. So a question labelled "hard" that 90 % of students get right is treated as easy, and a thinly-measured one keeps its label.
3. **Suspicious questions last (`order_pool`).** A question flagged `suspicious` in 7.1 (at least 20 attempts, under 10 % correct, so possibly a wrong key) sorts after every other candidate. It is **not excluded**: if the supply runs out it is still used (tested), because a short, odd test is better than a failed request.

All three are inside the existing request: one extra query (all prerequisite edges) and the pool query now joins `question_stats`. No schema change.

## Tests (25 new)

Unit (`test_adaptive_refinements.py`, 21 with parametrisation): measured difficulty overrides the label at the boundaries (0.70 easy, 0.40 not hard, thin evidence keeps the label); the pool is ordered by measured nearness for two different targets; suspicious questions go last whatever their difficulty; ties keep the helpers' order and the function is deterministic under shuffling; a weak topic moves 30 % of its places to its weak foundation and the total never changes; an unpractised foundation counts, and one already planned gains places without duplication; at least one place moves, the topic keeps at least one (2 to 7 places); a single place never moves; strong topics and strong foundations are left alone; no prerequisites or unknown ones change nothing; at most two foundations receive places, the deepest; the share and the total hold for every size from 2 to 39. Integration (`test_analytics_adaptive_refinements.py`, 4): with and without a prerequisite edge, the foundation topic receives more places and is labelled `foundation_for` the weak topic while the test stays at 10 questions; no prerequisites means nothing changes; **a real pool of six questions with mixed labels and statistics yields exactly the three nearest the target by measurement** (measured-hard ones beat a mislabelled one, thin statistics are ignored, a no-statistics question uses its label, a suspicious one waits); a suspicious question is still used when nothing else is left. The 7 existing adaptive tests pass unchanged. Gates: ruff, format, mypy (192 app files), import-linter (4 kept), `alembic check`.

## Not verified / remaining risks

- **The numbers are mine**: 30 % of places to foundations, at most two foundations, the 0.70 and 0.40 correct-rate lines for easy and hard. Nothing shows that moving places to foundations improves learning, and no teacher has reviewed it.
- **Prerequisite data is empty** (9.1), so item 1 does nothing for any exam until staff enter prerequisites; the integration test creates its own edge.
- A correct rate mixes everyone who answered and every context (mock under time pressure versus relaxed practice); it can mislabel a question that is hard only under a clock. Difficulty is not adjusted for who answered it (no IRT or Elo).
- Measured difficulty needs 30 attempts per question; with a small bank and few students almost nothing is measured, so the authored label still dominates for a long time.
- The weak topic's foundation questions must exist in the bank; with none, the places spill back through the existing shortfall logic.
- The 30 % share applies to a topic's own allocation (about a third of a ten-question request when five topics are planned), so a foundation typically receives one or two questions in a short test.
- Not load-tested; the pool join adds an indexed lookup per candidate.

Full suite: 1015 passed, 1 skipped (tesseract not installed). Run in two halves (800 + 215).
