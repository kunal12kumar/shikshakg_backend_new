# Phase 14 report — stage-specific exam dates, automatic plan rebuild, frontend guide

Branch `phase/14-stage-dates-auto-rebuild` (from `phase/13-study-plan-exam-date`) · 2026-10-03.

## Stage-specific exam dates
- `exam_events.exam_stage_id` (nullable; null means the whole exam) with a composite foreign key `(exam_stage_id, exam_id)` to `exam_stages(id, exam_id)`, `ON DELETE RESTRICT`: a stage can only be paired with its own exam (tested by pointing it at another exam's stage). The API takes `stage_slug` (create, edit draft, revise) and refuses a stage of another exam with `400 stage_not_in_exam`.
- Student list `GET /exams/{slug}/events` gains `stage=<slug>` (that stage plus whole-exam dates) and every item carries `stage_slug`. Admin outputs carry it too; audit snapshots include the stage.
- **Official date selection** (`official_exam_date`): published, not cancelled, `exam_date` kind, starting after today. With a stage in the student's goal: only dates for that stage or the whole exam, ordered stage-specific first, then soonest. Without a stage: every date, soonest first. The stage comes from `user_exam_goals.exam_stage_id`.
- **Notification recipients** (`enqueue_for_exam_event`): a stage date goes to followers whose goal stage is that stage or empty; a whole-exam date goes to all followers; optional `user_ids` restricts it (used for plan notifications).

## Automatic rebuild
- `StudyPlanService.rebuild_for_exam(exam_id)`: pages through active plans with `exam_date_source = 'official'` for the exam that existed when the run started (`created_at <= now()` at start, so the plans it creates are not revisited). For each, in its own transaction: take the per-(student, exam) advisory lock, reload the plan, recompute the official date for the student's current goal stage, skip if there is none, if it equals the plan's date, if it is out of range (after today, within 730 days) or if the rebuild key `auto:<old plan id>` already exists; otherwise build a new plan through the same `_store` path as creation (same inputs, fresh mastery, student's `daily_minutes`, `exam_date_source = 'official'`, new event id and certainty), supersede the old one, and copy `study_plan_tasks_done` rows for task keys present in the new plan. A failure is logged and counted; the others continue.
- New columns on `study_plans`: `replaces_plan_id` (FK, `SET NULL`), `rebuild_reason`, `previous_exam_date`, with the check that the last two are set together. `PlanOut.rebuilt` exposes them.
- **Trigger:** the `examevents.published` outbox event (first publish and published corrections) now routes to one task, `examevents.handle_published` (default queue), whose body is `process_published`: (1) rebuild plans for the event's exam; if any failed, raise so Celery retries the whole task (rebuilt plans are skipped on retry); (2) queue the "new date" / "date changed" push to followers; (3) queue a `plan` push to each student whose plan was rebuilt (dedupe key derived from the new plan id; text built at send time from the new date). The earlier `notifications.handle_exam_event_published` task was removed.
- Notification variant `plan` added to the delivery check constraint and to the English and Hindi text (Hindi unreviewed).
- Not triggered by: retiring an event, a student changing their goal stage, or a schedule.

## Migration `03324b4538f9` (round-tripped, `alembic check` clean)
Adds the three study-plan columns, `exam_events.exam_stage_id` with its composite FK, and replaces the delivery variant check (hand-written because autogenerate misses CHECK changes). The downgrade deletes any `plan` deliveries before restoring the old check.

## Frontend documentation
`docs/FRONTEND_PUSH_INTEGRATION.md` now covers stages on dates, the `stage` filter, the `plan` push, the preview endpoint, creating a plan without a date, the six new plan fields, how auto-rebuild behaves (new plan id, ticks, no rebuild for typed dates), the banner pattern for `official_date_differs`, and errors.

## Tests (new: 16 in `test_stage_dates_and_plan_rebuild.py`, 1 unit; several existing tests updated)
Stage on dates (create, wrong-exam refusal, list filter, move by revision, database pairing guard); selection by stage (own stage, fallback to whole exam, never another stage, own stage beats whole exam, no-stage student); recipients by stage; rebuild (date, source, certainty, daily minutes, rebuilt note, ticks carried exactly for keys still present, old plan superseded); idempotent second run; four simultaneous rebuilds rebuild once with no failures; only the right plans rebuilt (other stage, typed date); unusable or missing new date leaves the plan; one student's failure does not stop others and the retry handles only that one; the whole chain from a published revision through `process_published` (including a repeated outbox event) to two real notification messages; database pairing check; worker routing. Updated: event output shape, outbox payload (now includes `exam_id`), task name.
Mutation checks: disabling the stage recipient rule fails the recipient test; removing the lock and the rebuild key fails the concurrency test.

## Gates
ruff, format, mypy (208 files), import-linter, `alembic check`, migration round trip. Full suite: see the closing line.

## Not verified / remaining risks
- Ticks carry over by task key; keys include the date, so tasks that moved to other days start unticked (expected, stated to the student).
- Stage changes in a student's goal do not rebuild their plan.
- One stage per date; multi-stage dates are entered once per stage.
- Rebuild is event-driven only; a worker outage beyond the retry budget leaves plans stale (they show `official_date_differs`).
- No scale test of rebuild; pages of 200, one transaction per student.
- Both "date changed" and "plan updated" pushes can reach one student; the daily cap limits it.
- The local Docker stack (API, worker, beat) was last rebuilt in Phase 12; it needs rebuilding to run this phase.

## Open owner decisions
See `PHASE_14_SUMMARY.md`.

Full suite: 1141 passed, 1 skipped (tesseract not installed), run in two halves (832 + 1 skipped, then 309) with nothing else touching the database.

## Follow-up: a missing push key no longer breaks the worker (2026-10-03)
Found when the owner restarted the stack with a plain `docker compose up`: the worker could not read the Firebase key (the `.env` holds a Windows path that does not exist inside the container), and because the push sender was built with the worker's other resources, **every** worker task failed, including the outbox relay and emails.
- `create_push_sender_safely` turns any failure to load the credential into an `UnavailablePushSender` and one loud error log; the worker keeps running. `process_due` sees that sender and returns `{"unavailable": 1}` without claiming anything, so notifications wait (they are not failed or counted as attempts) and go out once the key is fixed. Tests: missing file, file that is not JSON, and the waiting-then-sent sequence.
- `docker-compose.override.yml` (git-ignored, holds the host path to the key) mounts the key read-only at `/run/secrets/fcm.json` and sets `FCM_SERVICE_ACCOUNT_FILE` for the worker; `docker-compose.override.example.yml` is the committed template. Compose merges the override automatically.
- Verified on the rebuilt stack: api, worker and beat healthy, no error lines, the worker builds an `FcmPushSender`.
- Full suite after the fix: 1144 passed, 1 skipped (834 + 1 skipped, then 310). One earlier run showed a failure and 12 errors in the first half while I was running a repository-wide file scan at the same time; the same files passed alone and the whole half passed when rerun with nothing else running (6 min 25 s against 10 min 37 s), so I believe it was load, but I did not prove that.
