# Phase 9.0 report — exam readiness (component model)

> **Superseded 2026-10-02 (owner decision: "show only the eight components, no overall number").** The overall score, band, completeness percentage and component weights described below were removed in algorithm version 2 (migration `readiness_components_only`). The response now has the eight components, `components_with_evidence` and `components_total`. Read the overall/band/weights wording below as history.

Branch `phase/9-advanced-intelligence` · 2026-10-02 · migration `6175a3535880` · plan: [`docs/PHASE_9_PLAN.md`](../PHASE_9_PLAN.md), plan §13 (§42).

## What was built

- **`readiness/components.py` (pure):** `compute(ReadinessInputs, ReadinessParams) -> ReadinessResult`. No database, no clock: the moment the inputs were taken is part of the inputs (`as_of`). Inputs and parameters both serialise to JSON and back losslessly.
- **Eight components**, each 0-100 to one decimal, each with the numbers behind it, each `None` (with what was missing) when there is too little evidence:

| Component | Formula | Needs |
|---|---|---|
| `syllabus_coverage` | syllabus weight in topics with at least 5 answers / total weight | a syllabus |
| `topic_mastery` | syllabus-weight average of topic mastery; a never-practised topic counts 0 | one practised topic |
| `pyq_accuracy` | correct share of PYQ answers, last 90 days | 30 answers |
| `mock_performance` | mean score % of the last 5 mock tests, each older one weighing 0.8 x the next newer; scores clamped to 0-100 | 1 mock |
| `accuracy` | correct share of answered questions, last 30 days | 30 answers |
| `speed` | fast share of correct answers (7.1 time signals), last 30 days | 20 correct answers |
| `revision_consistency` | 100 x (1 - overdue share of open mistakes) | 5 open mistakes |
| `weak_topic_coverage` | share of weak-topic weight (mastery under 60 %, confidence 40 %+) practised in the last 14 days; 100 when there are no weak topics | one practised topic |

- **Overall** = weighted mean (0.15, 0.25, 0.15, 0.20, 0.10, 0.05, 0.05, 0.05) over the available components, renormalised, plus `data_completeness_pct` (the share of the intended weight that had evidence) and a band label (`early` under 40, `developing` under 60, `solid` under 80, `strong`). **The overall is withheld unless at least one performance component (anything but coverage) is available:** a test caught that a brand-new student otherwise got an overall of 0.0 from coverage alone, which says "not started", not anything about the student. Coverage is still shown.
- **`GET /api/v1/readiness?exam_slug=`:** overall, band, completeness, the components with `available`, `weight`, `evidence`, the full `inputs`, and a disclaimer ("a progress indicator… not a prediction of your result, rank or selection"). 30/min, `no-store`.
- **Daily snapshots** (`readiness_snapshots`, one row per student, exam and IST day, unique-constrained): holds `inputs`, `params`, `result`, overall, band, completeness and the algorithm version. A later computation the same day replaces the day's row; a new day makes a new row. `GET /readiness/history` lists them newest first (up to 90) with per-component scores.
- **`GET /readiness/snapshots/{id}/verify`:** re-runs the model on the stored inputs and parameters and reports `reproducible`, the stored and recomputed overall, and any differences. Another user's snapshot, or an unknown id, is a 404. **This is the phase's exit criterion ("readiness components reproducible from stored inputs") made checkable.**
- **Collection** (`readiness/inputs.py`): six queries however large the syllabus or history (syllabus weights, mastery, PYQ answers, recent attempt totals, mock attempts, time signals and mistake counts); topics with no staff weight take the mean of the known weights (1 when none are set); the mastery score is the same `score_stored` the rest of the system uses.

## Tests (33 new)

Unit (`test_readiness_components.py`, 25 with parametrisation): no data gives no overall; every formula with hand-computed numbers; missing-evidence cases name what is missing; mock weighting and clamping and the five-mock cap; the weak-topic rules (strong topics ignored, thin-evidence topics ignored, only recent practice counts); the overall renormalises over available components and reports completeness; bands at every boundary; **inputs and parameters survive a JSON round trip and give an identical result**; determinism; a changed parameter changes the result and the stored parameters explain it; coverage alone gives no overall; one performance component is enough. Integration (`test_readiness.py`, 8): auth, unknown exam, limit bounds; a new student sees the coverage 0 and every other component explaining its gap, overall withheld, completeness 15; practice, mastery and a real mock make components available with their evidence; **the HTTP response re-computes to itself from its own `inputs`**; verify reproduces a stored snapshot and **catches a tampered one** (a stored component edited to 99.9 is reported with its code); snapshots are private; one snapshot per day with a newest-first history; the SELECT count is identical for a small and a larger dataset (and at most 12). Gates: ruff, format, mypy (185 app files), import-linter (4 kept), `alembic check`, migration round trip.

## Not verified / remaining risks

- **The model is mine.** Which components matter, the weights, the 5-answer coverage line, the 60 % weak line, the band cut-offs and the 5-mock decay are placeholders with no validation against real outcomes. A readiness number can be read as a promise however much the response disclaims it; whether to show the overall at all is an owner decision.
- "Mock" means any staff-published test attempt (series or paper), including a student's repeat of the same test; practice and AI tests are excluded.
- Topics outside the exam's syllabus are ignored in coverage and mastery. Exams whose syllabus rows have no weightage weight every topic equally.
- Mastery in the inputs is the read-time value (decayed to `as_of`), so a snapshot's mastery changes with the day it was taken; that is why the inputs are stored.
- Not tested with a real-size syllabus or at load; the per-request cost is six queries plus the snapshot upsert.
- The snapshot is written on read; a student who never opens the screen gets no history (no nightly job yet).

Full suite: 939 passed, 1 skipped (tesseract not installed). Run in two halves (742 + 197).
