# Phase 9 report — Advanced intelligence (technical roll-up)

Branch `phase/9-advanced-intelligence` · 2026-10-02 · plan: [`docs/PHASE_9_PLAN.md`](../PHASE_9_PLAN.md) (plan §13 §42 and the Phase 9 row of §16) · detail in `PHASE_9_0` … `PHASE_9_4` reports · measurements in [`phase-9-explain.md`](phase-9-explain.md).

**Exit criterion: "Readiness components reproducible from stored inputs" is met and checkable.** A readiness snapshot stores its inputs, parameters and result; `GET /readiness/snapshots/{id}/verify` re-runs the pure model on them and reports whether it reproduces the result; a test edits a stored component and the check catches it. The same is true of study plans.

## What exists

| Sub-phase | Delivered | Commit |
|---|---|---|
| 9.0 | **Readiness**: eight components (syllabus coverage, topic mastery weighted by syllabus weight, PYQ accuracy, mock performance, accuracy, speed, revision consistency, weak-topic coverage), each unavailable when evidence is thin; **no overall number, band or weights (owner decision, algorithm version 2)**; daily snapshots; history; verify | d510aa0 |
| 9.1 | **Topic prerequisite graph**: table, staff edit under an advisory lock with cycle refusal (409 with the cycle), audit, signed-in reads (topic and exam views), pure graph functions (cycle detection, ordering, depths, foundation gaps) | ded01b4 |
| 9.2 | **Study plan**: deterministic planner, exam date taken in the request, daily minutes, prerequisites first, revision and weekly mock days, a final phase ending on revision, task ticking, supersession, verify; fix of `topological_order` (FIFO queue could push a topic behind every unrelated one) | 7c02ba8 |
| 9.3 | **Adaptive practice refinement**: weak foundations share places, measured difficulty overrides labels once 30+ students answered, suspicious questions last | bb4c6ad |
| 9.4 | Idempotency-key fix across exams (also 7.3, 7.4), property tests, concurrency tests, scale measurement, prerequisite index built once (see git log) |

## Endpoints

| Endpoint | Notes |
|---|---|
| `GET /readiness?exam_slug=` | the eight components with evidence, `components_with_evidence`, `components_total`, inputs, disclaimer; 30/min |
| `GET /readiness/history`, `GET /readiness/snapshots/{id}/verify` | one snapshot a day; verify by recompute |
| `GET /topics/{id}/prerequisites`, `GET /exams/{slug}/topic-graph` | signed-in |
| `PUT /admin/topics/{id}/prerequisites` | staff; replaces a topic's list; 409 on a cycle |
| `POST /study-plans`, `GET /study-plans/current`, `GET /study-plans/{id}`, `PUT /study-plans/{id}/tasks/{key}`, `GET /study-plans/{id}/verify` | Idempotency-Key on create |
| `POST /analytics/practice/adaptive` | refined in 9.3 |

All student endpoints: authenticated, rate-limited, `Cache-Control: private, no-store`. New tables: `readiness_snapshots`, `topic_prerequisites`, `study_plans`, `study_plan_tasks_done` (four migrations, each round-tripped; the fourth drops the overall, band and completeness columns and rewrites old snapshots).

## Design rules that held

1. **Indicators, never predictions.** No probability of selection, rank or marks anywhere; every readiness response and plan carries an explicit disclaimer.
2. **Reproducible from stored inputs.** Pure functions of an inputs document and a parameters document; both are stored with the result.
3. **Missing evidence is stated, not guessed.** An unavailable component says what it lacks; the response says how many of the eight components had evidence.
4. **No cycles, ever.** Prerequisite edits are serialised and checked; property tests apply hundreds of random edits.

## Failure taxonomy

| Failure | Handled by | Effect |
|---|---|---|
| A student with no performance data | each component explains what it lacks | coverage still shown; nothing is averaged |
| Stored readiness or plan edited or corrupted | verify recomputes from stored inputs | `reproducible: false` with the differing components |
| Two staff edits that together would make a circle | one advisory lock; second sees the first | 409 `prerequisite_cycle` |
| A plan request retried or double-clicked | Idempotency-Key and a per-(student, exam) lock | the same plan, one active plan |
| An Idempotency-Key reused for another exam | exam resolved first | 409 `idempotency_key_reused` (also adaptive and mistake practice) |
| Too little study time for the topics | lowest-priority topics dropped, reported | `time_constrained` warning |
| A weak topic stuck behind many untouched ones | queue picks the best ready topic (fixed in 9.2) | weak topic and its foundation planned first |
| An exam with no syllabus | planner and readiness handle empty input | mixed practice, no score |
| A question almost nobody gets right (maybe a wrong key) | used last in adaptive practice | rarely served; still used if supply runs out |
| Simultaneous readiness reads or task ticks | unique day key and upsert; idempotent insert and delete | one snapshot; consistent ticks |

## Verification

Suite: see the closing line. New tests across Phase 9 (the 9.x reports list them): 33 + 23 + 28 + 25 + 10 = 119, on real PostgreSQL where it matters: every formula of the readiness model with hand-computed numbers, the stored-inputs round trip, a tampered snapshot and plan detected, access and privacy per endpoint (404 for another student's snapshot or plan), the concurrent-edit race, 400 random plans and 400 random readiness cases with their invariants, and the retry-key fix proven to fail without the fix. No Bedrock calls are made by Phase 9, so there is no live-model check.

## Findings along the way (all fixed unless stated)

1. Readiness gave a brand-new student an overall of 0.0 from coverage alone (9.0); moot since the overall was removed by owner decision, with old snapshots rewritten by a migration and a test.
2. `topological_order` pushed freshly released topics to the back of the queue, dropping the most urgent topic from a realistic plan (9.1 code, found in 9.2).
3. An Idempotency-Key could be replayed against another exam (7.3, 7.4, 9.2; fixed in 9.4).
4. A "foundation" branch in the planner could never run; replaced by priority inheritance (9.2).
5. The prerequisite index was rebuilt per weak topic; now once (9.4).
6. **Not explained:** the readiness snapshot write is about 45 ms, three times all the reads; and one cluster of test setup errors during a full-disk period could not be reproduced.

## Not verified / remaining risks

- **No evidence that any of it improves a student's result.** The readiness thresholds (5-answer coverage line, 60 % weak line, 5-mock decay), the plan's shape (15 % revision, learn shares, weekly mock, final phase of about 15 % of the days, 30- and 15-minute minimums), the foundations share (30 %) and the measured-difficulty lines (70 % and 40 %) are my placeholders. No teacher or learner has reviewed them.
- **The prerequisite graph is empty.** Staff have entered nothing, so foundations-first and prerequisite ordering do nothing for real exams yet.
- A study plan is a snapshot: it does not adapt as the student progresses, ignores content availability and the student's entitlements, gives every day the same minutes, and names topics only.
- Readiness "mock" means any staff-published test attempt, including repeats; topics outside the exam's syllabus are ignored.
- Measurements are synthetic and single-node; no load test with the whole system running. The unexplained snapshot write cost and the unreproduced test errors are open.
- The pagefile and Docker disk growth on the development machine are an environment issue I flagged but did not touch.

## Open owner decisions

1. ~~Single readiness number?~~ **Decided: eight components only.**
2. Who confirms the readiness thresholds and the plan's shape, and who enters the prerequisites?
3. Should the exam date be stored on the student's goal so plans and reminders can use it?
4. Earlier open items still apply: free versus paid mistake book, revision and plans; the optional AI reason-finder; purchase-prompt defaults (cheapest product, shown to free students, locked titles shown); all placeholder numbers; who reviews AI questions; who reads the suspicious-questions list.

Full suite: 1018 passed, 1 skipped (tesseract not installed). Run in two halves (798 + 221). (Was 1025 before the overall, band and weights tests were removed and one migration test added.)
