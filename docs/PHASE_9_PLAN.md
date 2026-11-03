# Phase 9 plan — Advanced intelligence: readiness, prerequisites, study plan

> **Superseded 2026-10-02 (owner decision: "show only the eight components, no overall number").** The overall score, band, completeness percentage and component weights described below were removed in algorithm version 2 (migration `readiness_components_only`). The response now has the eight components, `components_with_evidence` and `components_total`. Read the overall/band/weights wording below as history.

Branch `phase/9-advanced-intelligence` (from `phase/8-recommendations`) · starts 2026-10-02 · scope: plan §13 (§42) and the Phase 9 row of §16: exam readiness (component model), personalised study plan, adaptive selection refinement, topic prerequisite graph. Exit criterion: **readiness components are reproducible from stored inputs**. API sketch (plan §10): `GET /readiness?exam=`, `GET/POST /study-plans`; "component breakdown, no selection-probability claims".

## Principles

1. **Readiness is an indicator, not a prediction.** No probability of selection, rank or marks is ever computed or implied. The response says so, and every number is a component with its inputs.
2. **Reproducible from stored inputs.** The computation is a pure function of an inputs document and a parameters document. A snapshot stores both with the result; re-running the function on the stored inputs gives the stored components exactly, and an endpoint proves it.
3. **Honest about missing data.** A component with too little evidence is reported as unavailable (with the count it lacked), never guessed. The overall score uses only the available components, renormalised, and reports how much of the intended weight it actually had.
4. **Everything is deterministic and placeholder-parameterised.** Weights and thresholds are mine, stored with each snapshot and the algorithm version.
5. Each sub-phase ends green on ruff, format, mypy, import-linter, pytest, `alembic check`, with summary + report, a commit, and a push to `phase/9-advanced-intelligence` (never a PR).

## Sub-phases

| | Scope |
|---|---|
| 9.0 | **Readiness**: pure component model (syllabus coverage, topic mastery weighted by syllabus weightage, PYQ accuracy, mock performance, accuracy, speed, revision consistency, weak-topic coverage), daily snapshots with stored inputs, `GET /readiness`, history, and a verify-by-recompute endpoint |
| 9.1 | **Topic prerequisite graph**: table and admin editing with cycle prevention, pure graph functions (topological order, foundation gaps), read API |
| 9.2 | **Study plan**: deterministic plan from target date, daily minutes, mastery, syllabus weight, prerequisites and due revisions; `GET/POST /study-plans`, task completion |
| 9.3 | **Adaptive refinement**: adaptive practice uses the prerequisite graph (weak foundation first) and measured question difficulty once enough attempts exist |
| 9.4 | Hardening, replay and reproducibility tests across the phase, scale measurement, `PHASE_9_SUMMARY/REPORT` |

## Readiness components (v1, all weights placeholders)

| Component | Score (0-100) | Needs |
|---|---|---|
| `syllabus_coverage` | share of syllabus weight in topics with at least 5 answers | any syllabus |
| `topic_mastery` | syllabus-weight average of topic mastery (a never-practised topic counts 0) | any practised topic |
| `pyq_accuracy` | correct share of PYQ answers in the last 90 days | 30 answers |
| `mock_performance` | recency-weighted mean score % of the last 5 mock tests (series or full-paper) | 1 mock |
| `accuracy` | correct share of answered questions, last 30 days | 30 answers |
| `speed` | share of correct answers that were fast | 20 correct answers |
| `revision_consistency` | 100 x (1 - overdue share of open mistakes) | 5 open mistakes |
| `weak_topic_coverage` | share of weak-topic weight (mastery under 60 %, medium evidence) practised in the last 14 days | any practised topic |

Overall weights: 0.15, 0.25, 0.15, 0.20, 0.10, 0.05, 0.05, 0.05. The overall is withheld unless at least one component other than coverage has evidence (a finding of 9.0: coverage alone only says "not started"). Bands (early, developing, solid, strong) are labels on the overall score, not predictions.

## Open questions for the owner

- Are these the right components and weights for the product? Should mock performance weigh more near the exam?
- Is a student-facing "readiness" number acceptable at all given the risk of being read as a promise? The response carries an explicit disclaimer; the owner may prefer to show only components.
- The user profile holds only a target **year**, not an exam date; the study plan (9.2) will take the date as an input unless a date field is added.
