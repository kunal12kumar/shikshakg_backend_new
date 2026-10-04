# Phase 16 report — inbox, streak and daily goal

Branch `phase/16-inbox-streak-goal`, base `phase/15-fixes-and-small-gaps` · 2026-10-04 · plain-language version: [`PHASE_16_SUMMARY.md`](PHASE_16_SUMMARY.md). Scope from [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 16. One migration (`b8d2e4f6a105`, two tables), one new module (`engagement`), one new file in `notifications` (`inbox.py`).

## Design

### The inbox
- **Table** `notification_inbox(id uuid7 pk, user_id fk users ON DELETE CASCADE, category, title varchar(120), body varchar(500), deep_link varchar(500) null, dedupe_key uuid, created_at, read_at null)`. Unique `(user_id, dedupe_key)`; check on `category IN ('exam_events','announcement','general')`; check that `deep_link` is null or starts with `/` and not `//`; indexes `(user_id, id DESC)` for the list and a partial index on `(user_id) WHERE read_at IS NULL` for the unread count. Ids are time-ordered, so keyset paging on `id` is newest first.
- **Producer.** `dispatch.enqueue_for_exam_event` is the one place every exam-date, reminder and plan-rebuilt notification is created (`workers/tasks/examevents.py` and `schedule_reminders` both call it). After it queues push deliveries it calls `_write_inbox` in the same transaction:
  - audience: students with a goal for the event's exam, active, not anonymised; for a stage-specific date, those with no stage or the same stage; limited to `user_ids` when given (the plan-rebuilt case). **No push opt-in or device condition.**
  - text: `content.render` per distinct `preferred_language` (rendered once per language), from the event as it is when the row is written;
  - link: `/study-plan` for variant `plan`, else `/dates?exam=<slug>`;
  - written in chunks of 1000 with `ON CONFLICT (user_id, dedupe_key) DO NOTHING`, so a redelivered message or a second reminder run adds nothing.
  - An unpublished event writes nothing (the function returns before queueing).
- **Routes** (`/notifications/inbox…`, in the existing notifications router): list with `limit`, `cursor`, `unread_only`; `unread-count`; `POST read-all`; `POST {id}/read`; `DELETE {id}`. Read, write and delete filter by `user_id`, so another student's id is `404 notification_not_found`. `mark_read` locks the row and keeps the first `read_at`. Rate limits reuse the notification read and write rules. Answers are `private, no-store`.

### Streak and goal
- **Goal table** `user_daily_goals(user_id pk fk CASCADE, target smallint check 1..500, unit check 'questions', updated_at)` with the updating trigger. No row means the default of 10 (`is_default: true`).
- **Streak is derived, not stored** (a deliberate departure from the plan's `user_daily_activity` table): `engagement/service.py` groups the student's `test_attempts` with status `submitted` or `auto_submitted` and `submitted_at` in the last 800 days by `date(timezone('Asia/Kolkata', submitted_at))`, summing `attempted`. `engagement/streak.py::compute_streak` is a pure function over `{day: count}`, the goal and today, ported from the website's mock: active means `count >= target`; the current run starts at today if active, else yesterday; the longest run is taken over every active day; `last_7_days` is today-6 to today, oldest first.
- **Routes** (`/users/me`): `GET /streak`, `GET /daily-goal`, `PUT /daily-goal` (`target` 1 to 500, `unit` defaults to and must be `questions`). `no-store`, rate limited.
- Wiring: `Container.inbox`, `Container.engagement`, `app.state.inbox` and `.engagement`, `engagement_router` in `api_v1`, models in `model_registry`.

## Tests (27 new)

| File | Tests | What they pin down |
|---|---|---|
| `tests/unit/test_streak.py` | 8 | empty week; goal threshold; today not yet done keeps the run, and reaching it extends it; a gap ends the run and the longest is remembered; a missed yesterday resets to zero; the goal decides which days count; runs across month and year ends; per-day counts in the last seven days |
| `tests/integration/test_inbox.py` | 11 | followers get a row whether or not push is on, strangers and followers of another exam do not, and the push queue is unchanged; text, link, category and unread flag; the producer run three times writes one row, a different notification adds a second; Hindi text for a Hindi student; a stage-specific date skips students aiming at another stage; a plan-rebuilt notice reaches only the named student and links to `/study-plan`; an unpublished event writes nothing; newest-first paging with cursors, `unread_only`, a bad cursor is 400; idempotent read keeps the first time, read-all counts; delete and read are owner-only (404 for a stranger); all routes need a sign-in; never cached |
| `tests/integration/test_streak_goal.py` | 8 | goal default, change, range and bad bodies (`0`, `501`, wrong unit, missing, wrong type) are 422; goals are per student; routes need a sign-in and are `no-store`; an empty week; answers in a real submitted test count toward today, and a higher goal un-counts the day; a run of days with a gap, with an older longer run (current 3, longest 4); auto-submitted counts, abandoned does not, another student's attempts do not; the day ends at midnight India time (18:40 UTC counts for the next day, 18:20 UTC for the previous one) |

Also passing unchanged: `test_route_policies.py` (the new routes require a user), `test_migrations.py` (models match migrations, every `updated_at` table has its trigger), and the existing push, exam-event and plan-rebuild suites (78 tests) after the producer change.

## Verification

| Check | Result |
|---|---|
| New tests (27) with the route-policy and migration guards | 37 passed together (27 new + 10 guard tests) |
| Push, exam-event and plan-rebuild suites after the producer change | 78 passed |
| Migration round trip (`test_migrations.py`) | passes; the downgrade drops the trigger, both tables and their indexes |
| Full backend suite (`python -m uv run pytest`, 14 min) | 1185 passed, 1 skipped (the Tesseract test, no Tesseract installed): the 1158 of phase 15 plus the 27 new tests |

## Known limits

See the summary's "Not finished or not verified": local stack not rebuilt; no backfill; no retention; large fan-out in one transaction; per-request streak query; the website needs one mock switch per feature before it can use these routes.

## Files

Application: `engagement/{models,service,streak,router}.py` (new), `notifications/{inbox.py (new), models.py, dispatch.py, router.py}`, `container.py`, `main.py`, `api/router.py`, `model_registry.py`, migration `20261004_0700_b8d2e4f6a105_inbox_and_daily_goal.py`. Docs: `FRONTEND_PUSH_INTEGRATION.md` section 10. Tests: the three files above.
