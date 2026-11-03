# Phase 9.2 report — personalised study plan

Branch `phase/9-advanced-intelligence` · 2026-10-02 · migration `1680f3af18c8` · plan: [`docs/PHASE_9_PLAN.md`](../PHASE_9_PLAN.md), plan §10/§16 (`GET/POST /study-plans`). The exam date is a request input (owner decision), because goals only hold a target year.

## The planner (`studyplan/plan.py`, pure)

`build_plan(PlanInputs, PlanParams) -> PlanResult`: no database, no clock (the start date is an input). Inputs: start and exam date, daily minutes, the exam's syllabus topics with weight and current mastery (`None` = never practised), the prerequisite edges, and the number of open mistakes.

- **Phases.** The days from the start to the day before the exam. Up to 90 days are planned (`truncated_horizon` warning beyond that, regenerate later). With at least 8 days and the plan reaching the exam, the last `round(15 %)` days (2 to 7) are a **final phase** that alternates mock tests and revision and ends on a revision day. Before that is the **study phase**, with one **mock day a week** on plans of 14+ days.
- **Revision.** 15 % of the day in 5-minute units, capped at 15 minutes, daily in the study phase, only if there are open mistakes (so 10 minutes on a 90-minute day, 15 from about 100).
- **Topics.** Syllabus topics that are not already strong (practised and at least 85 %), prioritised by (1 - mastery) x the exam's weight (the same priority the adaptive tests use; never-practised = 50 %). A weak topic's **weak or untouched prerequisites inherit its priority**, so foundations are studied at least as urgently as the topic that needs them (`foundation_for` in the summary). The study minutes are split over topics in 5-minute units by largest remainder; a topic that would get under 30 minutes is dropped (lowest priority first) and reported.
- **Order and content.** Topics are scheduled prerequisites first, then highest priority. Each topic gets *learn* time (40 % when mastery is under 40 % or unknown, 20 % under 60 %, otherwise none; a learn block under 15 minutes is folded into practice) and the rest as *practice*.
- **Packing.** Tasks are packed into study days in order. A task is never split so that a fragment under 15 minutes is left over: the earlier piece is trimmed, and a sliver of room under 15 minutes at the head of a day is skipped, which can leave up to 10 minutes unused at a hand-over. After packing, a topic left under the 30-minute minimum by that slack is dropped and reported (`time_constrained`), unless it is the only one.
- **Output.** `days[]` of `{day, phase, tasks[{key, kind, topic_id, minutes}]}` with `kind` one of learn, practice, practice_mixed, revise, mock; a summary (days, minutes, per-topic reason, priority and minutes, dropped topics, warnings `truncated_horizon`, `short_horizon`, `no_open_mistakes`, `time_constrained`, `no_topics_to_study`). No day exceeds the daily minutes; every task is a multiple of 5 minutes.

## Persistence and endpoints

- `study_plans` (inputs, parameters and the plan stored together so they re-derive; at most one **active** plan per student and exam via a partial unique index; unique `(user, idempotency_key)`) and `study_plan_tasks_done` (the student's ticks, separate so a plan is immutable).
- `POST /api/v1/study-plans` `{exam_slug, exam_date, daily_minutes?}` with a required `Idempotency-Key`: 201 with the plan, 200 `reused` on a retry. `exam_date` must be after today (IST) and within 730 days (400 `invalid_exam_date`). `daily_minutes` is 15-720, else the profile's `daily_study_minutes`, else 90. A new plan **supersedes** the previous active one (kept, status `superseded`). One advisory lock per student and exam serialises creation, so six simultaneous creates leave exactly one active.
- `GET /study-plans/current?exam_slug=` (404 `no_active_plan`), `GET /study-plans/{id}` (own plans only, otherwise 404), each with the days (task topic names added), a `today` list, progress (done and total tasks and minutes, percent) and a not-a-guarantee disclaimer.
- `PUT /study-plans/{id}/tasks/{task_key}` `{done}`: idempotent; an unknown task key is 404 `task_not_found`.
- `GET /study-plans/{id}/verify`: re-runs the planner on the stored inputs and parameters and says whether it gives the stored plan.
- Refactors: `syllabus_weights` (readiness) and the prerequisite helpers `all_edges` and `topic_refs` became shared public functions.

## Tests (28 new)

Unit (`test_study_plan.py`, 15): an exam date not after the start is refused; the 30-day structure (5 final days ending on revision, weekly mock days at days 7, 14 and 21); no day exceeds the daily minutes, all tasks are multiples of 5, a study day is fully used; revision sizes (10, 15, 5 minutes) and its absence without mistakes; the heavy, weak topic gets the most time and strong topics none; unpractised topics start with learning; a prerequisite inherits urgency and is scheduled first; too little time drops the lowest priority topics, reports it, and every kept topic has at least 30 minutes; a horizon beyond 90 days is truncated with no final phase; short horizons and one day; all-strong gives mixed practice; task keys are unique and date-based; the plan is deterministic and re-derives from its JSON-round-tripped inputs and parameters; a changed parameter changes the plan; **no study task is shorter than 15 minutes** across 12 day-and-minutes combinations. Integration (`test_study_plan.py`, 10): validation and access; a 30-day plan within the daily minutes with names and a zeroed progress block; profile default versus explicit minutes; weak topics planned, strong ones not, and revision time when there are open mistakes; a prerequisite planned before the topic that needs it; idempotent retry, supersession and exactly one active plan; six simultaneous creates leave one active; ticking updates progress idempotently and only that plan; privacy (404 for another user on get, tick, verify and current); verify reproduces a stored plan and catches an edited one. Gates: ruff, format, mypy (192 app files), import-linter (4 kept), `alembic check`, migration round trip.

## Not verified / remaining risks

- **The planner is a heuristic of mine.** The 15 % revision, the 40 / 20 % learn shares, the 85 % "strong" line, the weekly mock, the 15 % final phase and the 30-minute and 15-minute minimums are placeholders. Nothing shows that following the plan improves a result, and no teacher has reviewed its shape.
- **The plan is a snapshot.** It does not adapt as the student progresses; they regenerate it. Mastery changes after the plan is made are not reflected, and there is no "you are behind" logic.
- A plan names topics, not content: it does not check that a lecture or test exists for a topic or that the student may open it (the recommendations module handles content and access).
- Prerequisite edges start empty (9.1), so until staff enter them only the priority-inheritance and ordering rules for edges that exist apply.
- Daily minutes are the same every day; there is no per-weekday availability, rest day or holiday handling.
- Up to 10 minutes can be unused at topic hand-overs; the total actually planned is in the summary.
- All dates use the IST calendar; a long-lived plan crosses no time-zone logic.
- Not load-tested; creation reads the syllabus, mastery, edges and mistake count (four queries) and writes one row.

## A bug found in 9.1's graph code while verifying this phase

`catalog/graph.topological_order` (9.1) released a topic that had just become ready into the **back** of a first-in-first-out queue, behind every unrelated ready topic. With a realistic syllabus (66 untouched topics plus a weak foundation and a badly weak topic that needs it) the badly weak topic was ordered after all the untouched ones and then dropped for lack of time, so the plan left out the topic that needed the most help. It was invisible with few topics and surfaced when the "drop topics left under the minimum" rule made the tail matter; an integration test failed. It now always takes the smallest ready node (a heap), so a topic follows its prerequisite as soon as it is released; callers rank topics by prefixing labels. The 9.1 unit test's expected order was updated (`arithmetic, algebra, geometry, history`), and regression tests cover both the graph function (a released topic is not queued behind 50 unrelated ones) and the planner (the 66 + 2 topic case). 9.1's `learning_order` and exam graph endpoints use the same function and are unaffected in meaning (still prerequisites first, deterministic).

## Verification note

Full suite: 990 passed, 1 skipped (tesseract not installed), in two halves (775 + 215). An earlier attempt at the same suite showed a cluster of setup errors (`E`) in the first half while the C: drive had about 2 GB free (Windows had grown its pagefile to 35.6 GB and Docker's disk file was 59 GB). I stopped that run and could not reproduce the errors on a clean re-run, so their cause is **unexplained**; low disk space is the likely but unproven reason. Free space is still about 2 GB; nothing was deleted.
