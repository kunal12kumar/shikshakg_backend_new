# Phase 13 report — study plan exam date from the official exam dates

Branch `phase/13-study-plan-exam-date` · 2026-10-03 · builds on Phase 9.2 (study plans) and Phase 11 (exam events).

## Behaviour

`POST /study-plans` (Idempotency-Key as before): `exam_date` is now **optional**.
- Sent: validated as before (after today, within 730 days) and used; `exam_date_source = "request"`.
- Omitted: the plan uses the exam's **soonest published `exam_date` event with `starts_on` after today whose certainty is not `cancelled`** (ties by id). The plan records `exam_date_source = "official"`, the event id and the event's certainty at that moment. No such event: `400 exam_date_required`. An official date beyond 730 days: `400 invalid_exam_date`.
- Replay (same Idempotency-Key): the original plan, `reused: true`, whatever has happened to the official date since. A key used for another exam is still `409 idempotency_key_reused`.

`GET /study-plans/exam-date?exam_slug=`: `{exam_slug, official: {event_id, title, exam_date, certainty, source_url, source_checked_at} | null, note}`; signed in, rate limited, `no-store`. Registered before `/{plan_id}` so it is not read as a plan id.

`PlanOut` (create, current, get) gained: `exam_date_source`, `exam_date_certainty` (null for a student-sent date), `official_exam_date` (the exam's next official date now, or null) and `official_date_differs` (true when it is not the plan's date). One extra indexed query per plan read.

## Database (migration `8ca7ddcfbc5c`, round-tripped, `alembic check` clean)
`study_plans` gains `exam_date_source` (default `'request'`, checked `IN ('request','official')`), `exam_event_id` (FK to `exam_events`, `ON DELETE SET NULL`) and `exam_date_certainty`, with the check `(exam_date_source = 'official') = (exam_date_certainty IS NOT NULL)`. Existing rows become `request`. The two CHECK constraints were written by hand because Alembic autogenerate does not detect new checks; the downgrade drops them by their full names.

## Design choices and why
- **Soonest upcoming, regardless of certainty.** Preferring a confirmed later date over a tentative sooner one would silently pick a different stage; the certainty is reported instead.
- **Snapshot kept.** The planner and its stored inputs are unchanged, so `verify` still reproduces official-date plans (tested). Only provenance is stored beside them.
- **Tell, don't rebuild.** A moved date is surfaced through `official_date_differs`; rebuilding is the student's action (and replays stay replays).
- **No new cross-module coupling beyond a read** of `exam_events` from `studyplan` (the import-linter contracts stay green).

## Tests (11 new, `tests/integration/test_study_plan_exam_date.py`, and the existing study plan tests pass unchanged)
No date and none published; official date used and recorded (including the end of the schedule, the stored event id and `verify`); tentative labelled; a student date wins and the difference is reported both ways; selection rules (past, cancelled, draft, retired, other kinds, later dates ignored); other exams' dates never used; plan stays a snapshot while the official date moves and a rebuild picks up the new date; replay unaffected by a date change; date too far ahead; preview needs sign-in, known exam and the parameter; database constraints. Mutation check: removing the "not cancelled" filter fails the selection test.

## Gates
ruff, format, mypy, import-linter, `alembic check`, migration round trip. Full suite: see the closing line.

## Not verified / remaining risks
- Exam events are not tied to a stage; multi-stage exams need the student to send a date (the note says so). A stage link would be a column on `exam_events` plus the goal's stage.
- Accuracy depends entirely on admins entering and rechecking dates.
- No load measurement; the added query is one indexed lookup (partial index on published events by exam and start date) and I did not record an EXPLAIN.
- The frontend has not been changed; `docs/FRONTEND_PUSH_INTEGRATION.md` does not cover this endpoint yet.

## Open owner decisions
See `PHASE_13_SUMMARY.md`.

Full suite: 1124 passed, 1 skipped (tesseract not installed), run in two halves (831 + 1 skipped, then 293) with nothing else touching the database.

**Update (Phase 14):** the stage limitation above is resolved: dates can be tied to a stage, and plans rebuild themselves when the official date moves. See `PHASE_14_REPORT.md`.
