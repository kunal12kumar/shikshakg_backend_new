# Phase 17 report — announcements and the daily quiz

Branch `phase/17-announcements-daily-quiz`, base `phase/16-inbox-streak-goal` · 2026-10-04 · plain-language version: [`PHASE_17_SUMMARY.md`](PHASE_17_SUMMARY.md). Scope from [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 17. Three migrations, two new modules (`dailyquiz`, `announcements`), one new worker task module.

## Daily quiz

- **Table** `daily_quizzes(exam_id fk RESTRICT, day date, test_id fk RESTRICT, created_by fk SET NULL, created_at)`, primary key `(exam_id, day)`, unique `(test_id)`. Migration `c9e3f5a7b216`.
- **Staff routes** (`StaffDep`: editors and admins): `GET /admin/exams/{slug}/daily-quizzes?from&to` (at most 120 days; 400 `invalid_range`, `range_too_long`); `PUT .../daily-quizzes/{date}` body `{test_id}` (unknown fields refused); `DELETE .../daily-quizzes/{date}` (204). The list answer is `[{date, test_id, test_title, test_status}]`.
- **Rules, in the order they are checked** (`DailyQuizService.schedule`): the date is not before today in India (409 `date_in_past`); the exam exists (404 `exam_not_found`); the test exists and is a catalogue test, not a user's own (404 `test_not_found`); it belongs to the exam (409 `test_exam_mismatch`); it is `published` (409 `test_not_published`); it is a free preview (409 `test_not_free`); it is not another day's quiz (409 `test_already_scheduled`, `details.date`); setting the same test again is a no-op; replacing a day whose current test is locked, meaning someone has attempted it, is refused (409 `quiz_has_attempts`). A race on the unique test key maps to `test_already_scheduled`. Remove: 404 `not_scheduled`; 409 `date_locked` for today and earlier. Audit `daily_quiz.scheduled` (before and after) and `daily_quiz.cleared`.
- **Student route** `GET /exams/{slug}/daily-quiz` (signed in, `no-store`, rate limited): `{date, test_id, title, question_count, duration_minutes, attempted, in_progress_attempt_id}` for today's India date. `attempted` is true when the student has a `submitted` or `auto_submitted` attempt of that test. 404 `no_daily_quiz` when no quiz is set or the test is no longer published; 404 `exam_not_found`.
- **No streak code.** The quiz is a normal test, so an attempt is credited by the phase 16 streak (attempts grouped by India day). A test in a series is free to start because the test is a free preview (`ensure_test_access`).

## Announcements

- **Table** `announcements` (title, body, `deep_link`, `exam_id` null for everyone, `send_push`, `status`, `send_at`, `locked_until`, `sent_at`, `recipients`, `created_by`, timestamps with the updating trigger). Checks: status in `draft, scheduled, sending, sent, cancelled`; non-empty text; link is an app path; `(status = 'scheduled') = (send_at IS NOT NULL)`; `(status = 'sent') = (sent_at IS NOT NULL)`. Partial indexes for the due scan and the stuck-`sending` scan. Migration `d1f4a6b8c327`.
- **Routes** (`AdminDep` only; the guard test lists the prefix): `GET /admin/announcements?status&limit&cursor` (newest first), `POST` (201), `PATCH /{id}`, `POST /{id}/send`, `POST /{id}/cancel`. Body: `title` 1 to 120, `body` 1 to 1000 (both stripped, not blank), `deep_link` an app path matching `^/(?!/)\S*$`, `exam_slug`, `send_push`, `send_at` (must carry a time zone and be at least a minute ahead: 400 `send_at_in_past`); unknown fields are refused. Answer: `{id, title, body, deep_link, exam_slug, send_push, status, send_at, sent_at, recipients, read_count, created_at}`; `read_count` is filled for sent announcements.
- **State rules.** Update: draft or scheduled only (409 `announcement_locked`); setting or clearing `send_at` flips draft and scheduled. Send now: draft or scheduled only; sets `sending`, clears `send_at`, stages the outbox event `announcements.send_requested` in the same transaction. Cancel: draft or scheduled; 409 `announcement_sent`, `announcement_sending` or `announcement_locked`. Every write locks the row (`FOR UPDATE`). Audit `announcements.created|updated|sent|cancelled`, and `announcements.delivered` (no actor) with the recipient and push counts.
- **Delivery** (`AnnouncementService.deliver`): claim a 10-minute lease by `UPDATE ... WHERE status = 'sending' AND (locked_until IS NULL OR locked_until < now) RETURNING`; walk active student accounts by id in chunks of 1000 (restricted to followers of the exam when one is named), each chunk its own transaction, inserting inbox rows with `ON CONFLICT (user_id, dedupe_key) DO NOTHING` where `dedupe_key` is the announcement id; queue push; then set `sent`, `sent_at`, `recipients` (the count of inbox rows with that key) and clear the lease. A second caller finds no claimable row and returns `{skipped: 1}`.
- **Worker** (`workers/tasks/announcements.py`): `announcements.handle_send_requested` (outbox route registered, default queue, retries with backoff) and `announcements.send_due`, a beat task every 60 s. The logic lives in `process_send_requested` and `sweep_due`, plain async functions the tests call. `claim_due` moves scheduled announcements whose `send_at` has passed to `sending`, and also returns announcements that have been `sending` for more than two minutes with no live lease.

## Announcement push

- **Category and variant.** `Category.ANNOUNCEMENTS` (`announcements`, off until the student turns it on, listed by `GET /notifications/preferences`), delivery variant `announce`. Migration `e2a5b7c9d438` widens `ck_notification_preferences_category_valid`, `ck_notification_deliveries_category_valid` and `ck_notification_deliveries_variant_valid`; the downgrade deletes announcement preferences and deliveries first.
- **Queueing** (`_queue_push`): one set-based `INSERT ... SELECT` of deliveries for active students who enabled the category and have an active device (and follow the exam, when named), `ON CONFLICT (dedupe_key, user_id) DO NOTHING`, with the announcement id as both `dedupe_key` and `ref_id`.
- **Sending** (`dispatch.py`): `_Claimed` carries the category; preferences are read as `(student, category)` pairs; announcements are loaded alongside exam events; `_decide_and_send` branches once for the stale check and once for the text (title and body clipped to 60 and 170 characters; `data = {type: "announcement", announcement_id, deep_link}`). The preference, device, daily-cap and quiet-hours checks are the shared code, unchanged.

## What the admin console must change

| Where the sample data differs | Real behaviour |
|---|---|
| Statuses are `draft, scheduled, sent, cancelled` | also `sending`, shown briefly after "send now" |
| A link may be `https://…` | in-app paths only; `https://` is a 422 |
| "Send now" answers `sent` with `recipients` | answers `sending`; `recipients` and `read_count` arrive once it is `sent` (refetch) |
| Daily quiz: the picker chooses any published test | the test must also be a free preview (`test_not_free`) |
| Daily quiz: error for a swapped day with attempts | 409 `quiz_has_attempts` (new) |
| Daily quiz list rows: `date, test_id, test_title` | plus `test_status` (warn when it is not `published`) |
| Daily quiz error for a past day was `date_in_past` on both set and clear | set: `date_in_past`; clear: `date_locked` |

## Tests (30 new, 2 changed)

| File | Tests | What they pin down |
|---|---|---|
| `test_daily_quiz.py` | 11 | schedule, replace (idempotent when unchanged), list and remove; one test per day with the other day named; published, free, same exam, exists, exam exists, not in the past; today settable but not removable; a day with attempts cannot be swapped; range checks and bad dates; staff only, editors allowed; a student sees today's quiz, needs no purchase to start it, sees `in_progress_attempt_id` then `attempted`, and the streak counts it; another student has not attempted it; an archived quiz test is "no daily quiz" and staff see `archived`; sign-in and unknown exam |
| `test_announcements.py` | 11 | draft versus scheduled; every kind of bad input named (blank, too long, a bad or external link, no time zone, unknown field, too soon, unknown exam) and nothing half-made; update and the locked states; cancel in each state; "send now" stages the event, nothing is written by the request, delivery reaches both students and not staff, read counts, the same event again is skipped; an exam announcement reaches only followers; a job that died halfway finishes with no duplicates; the sweep sends only what is due and does not repeat; a cancelled announcement is never delivered; newest-first paging and the status filter; admin only (401, 403 for student and editor) |
| `test_announcements_push.py` | 8 | two categories, both off by default; only students who opted in and have a device are queued while all get the inbox row; the sender delivers the announcement text, link and id; the preference is re-checked at send time; long text is cut to phone size; no push unless asked; an exam announcement queues only followers and never twice; exam-date push is unchanged and an exam-date-only student gets no announcement push |

Changed: `test_push_notifications.py::test_everything_is_off_until_the_student_turns_it_on` now expects both categories; `test_route_policies.py` adds `/admin/announcements` to the admin-only prefixes.

## Verification

| Check | Result |
|---|---|
| The 30 new tests, migrations round trip and models match, route guards | pass |
| Full backend suite (`python -m uv run pytest`, 14 min) | 1215 passed, 1 skipped (the Tesseract test, no Tesseract installed): the 1185 of phase 16 plus the 30 new tests |

## Files

New: `dailyquiz/{models,service,router}.py`, `announcements/{models,service,router}.py`, `workers/tasks/announcements.py`, migrations `c9e3f5a7b216`, `d1f4a6b8c327`, `e2a5b7c9d438`, and the three test files. Changed: `notifications/{models,dispatch,content}.py`, `platform/outbox/registry.py`, `workers/celery_app.py`, `container.py`, `main.py`, `api/router.py`, `model_registry.py`, `FRONTEND_PUSH_INTEGRATION.md` section 11.
