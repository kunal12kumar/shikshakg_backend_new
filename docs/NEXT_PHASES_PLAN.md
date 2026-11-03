# Backend plan for phases 15 to 21

Written 2026-10-04, after the website (F0 to F11) and the admin console (A0 to A8 and the catalog editor) were built against the backend as it stands at phase 14. Both frontends are finished except for the pieces listed here: they run on mock adapters or work around a gap until the backend catches up.

Sources: `shikshakg_admin_frontend/docs/BACKEND_NEEDS.md` (route contracts and rules for the staff features), `ShikshakG_frontend/docs/FRONTEND_PLAN.md` section 8 (student-side routes), and the owner decisions still open.

The routes named below are proposals. The screens already follow them, so a change is cheap now and costs a frontend edit later. Every phase follows the usual workflow: a `PHASE_n_SUMMARY.md` (problems and fixes) and a report, then a `phase/<n>-...` branch pushed to GitHub, never a pull request.

## Status

| Phase | Status |
|---|---|
| 15 | Done on `phase/15-fixes-and-small-gaps`. 15.10 turned out not to be a backend bug (see its report). |
| 16 | Done on `phase/16-inbox-streak-goal`. Two departures from this plan: the streak is derived from test attempts instead of a stored per-day table, and inbox rows go to every follower regardless of push settings. Both are explained in its summary. |
| 17 | Done on `phase/17-announcements-daily-quiz`: daily quiz (staff schedule, student route), announcements (inbox delivery, scheduling, sweep) and announcement push as a second opt-in category. Links are app paths only, and the quiz test must be free. |
| 18 | Done on `phase/18-staff-operations`: users and roles (with the last-administrator rule under a lock), the action log with secrets hidden, and the home numbers. The blocked state is `suspended`, the existing one, not "disabled". |
| 19 | Done on `phase/19-current-affairs`: the student feed and staff authoring with a review step. Built on the default for D4 (editors write, administrators publish), still to be confirmed by the owner. |
| 20a | Done on `phase/20a-ai-tutor`: the six student routes, a separate daily tutor quota, safety checks on every reply, and an administrator review screen's routes. Quota numbers are still placeholders (owner to confirm). |
| 20b | Done on `phase/20b-quiz-from-notes`: a quiz from pasted notes or a PDF. Departure from the plan: the PDF goes up as the raw request body (the backend has no multipart reader), so the website sends text as JSON and a PDF as `application/pdf`. Scanned PDFs are not read yet (no OCR). |
| 21 | Engineering part done on `phase/21-launch-readiness`: startup gates, a rate-limit floor, authorization tests on every route, dependency audits (both frontends moved to Next.js 16.3.8), a restore drill, a load-test script, the runbook and `docs/LAUNCH_CHECKLIST.md`. Payments, keys, AWS, legal and Hindi review, antivirus and video need you; the checklist lists each. |

## How the order was chosen

1. **Cheap fixes first.** Eleven small items are blocking, misleading or insecure. One phase clears them all.
2. **Then what students see.** The website's Home, bell, streak and daily quiz are the most visible gaps, and inbox and streak are small.
3. **Then what staff need to stop using the command line.** Roles, action log and stats.
4. **Then the features that need a person or a decision.** Current affairs needs a daily writer; the AI tutor needs quota and safety work.
5. **Launch work last,** but start the owner items (payments, keys) now because they take calendar time, not engineering time.

| Phase | Name | Size | Unblocks | Needs from the owner |
|---|---|---|---|---|
| 15 | Fixes and small gaps | S (2 to 3 days) | Safer admin, per-exam AI policy, honest refund status | none |
| 16 | Inbox, streak and daily goal | M (4 to 5 days) | Website bell, Home, streak card | decision D2 (streak rule) |
| 17 | Announcements and daily quiz | M (4 to 5 days) | Admin announcements and daily quiz screens, website daily quiz | none |
| 18 | Staff operations | M (4 to 5 days) | Users and roles, action log, Today numbers | none |
| 19 | Current affairs | M (4 days) | Website feed, admin authoring | decision D4 (who writes daily) |
| 20 | AI tutor and quiz from notes | L (8 to 10 days) | Website tutor and from-notes quiz | quota numbers confirmed |
| 21 | Launch readiness | M, mostly outside code | Real payments, video at scale, safe launch | Razorpay keys, key rotation, legal and Hindi review |

Dependencies: 17 needs the inbox from 16. The admin announcements screen needs 17. Everything else is independent, so 18 and 19 can swap or run in parallel with 16 and 17 if two people work at once.

## Switching a frontend over, for every phase

When a phase ships its routes:

- Admin console: set `NEXT_PUBLIC_USE_MOCKS=false`, run `npm run api:pull && npm run api:types`, then replay the matching e2e file against the real backend. The A8 tests assume the mock's sample data, so they need a small seed script or edits first.
- Website: the same flag, then `npm run api:pull && npm run api:types`.
- Update `BACKEND_NEEDS.md` by deleting the rows that are done.

## Phase 15: Fixes and small gaps

Goal: remove everything the frontends had to work around, before adding features on top of it. All changes are small and independent, so they can ship as separate commits.

| # | Item | Change | Test |
|---|---|---|---|
| 15.1 | Commerce admin routes allow editors | Use `AdminDep` on every `/admin/products`, `/orders`, `/refunds`, `/entitlements` route | An editor gets 403 on each; an admin still works |
| 15.2 | A rejected refund is stored as `failed` | Add `rejected` to `RefundStatus` (migration for the check constraint); the reject route sets it; the list filter accepts it | Reject, then list by `rejected` and by `failed` |
| 15.3 | No exam UUID reaches clients | Accept `exam_slug` on `GET` and `PUT /admin/ai/policy` (keep `exam_id` working) | Publish a per-exam policy by slug; the exam's policy then wins over the global one |
| 15.4 | Admin test detail has no questions | Add `questions: [{position, question_id, preview}]` to `TestAdminOut` | The list matches the slot order after a replace |
| 15.5 | Catalog reads are cached for 60 s for staff | Send `Cache-Control: no-store` when the request carries a staff token; keep `max-age=60` for anonymous and student reads | Staff read after an edit sees it at once |
| 15.6 | Inactive exams cannot be seen or restored | `GET /admin/exams` and `GET /admin/exam-categories` including inactive ones, with `is_active` | An exam set inactive appears in the admin list and can be turned back on |
| 15.7 | Blueprint sections cannot be read back | Return `sections` (name, subject, count, marks, negative, minutes, difficulty mix, topic weights) in `BlueprintOut`, and add `GET .../blueprints/{version}` | Create, then read back equal |
| 15.8 | Taxonomy read lacks description and Hindi name | Add `description` and `localized_names` to the three taxonomy outputs | Rename keeps both |
| 15.9 | Syllabus read loses stored order | Add `position` to `SyllabusTopicOut`, or return a flat ordered list next to the grouped one | The order saved by the console reads back |
| 15.10 | Import job says finished before its questions are listable | Commit the question rows before the job's counters and status, or set `completed` last | Poll the list the instant the job completes: all rows present |
| 15.11 | No lecture delete | `DELETE /admin/lectures/{id}` when the lecture has no student progress; 409 `lecture_has_progress` otherwise; also allow deleting an empty chapter after | Delete, then the outline no longer lists it |
| 15.12 | Consent after Google sign-up | `POST /users/me/consents` (same terms version as sign-up) | A Google user with no consent records one and the gate lifts |

Done when: each item has its test, `BACKEND_NEEDS.md` Part 2 shrinks to the remaining rows (video and dashboard), and the admin console drops its `no-cache` workaround only if 15.5 is confirmed.

## Phase 16: Inbox, streak and daily goal

Goal: the website's bell, Home streak card and daily goal run on real data.

Owner decision first: **D2, the streak rule.** The website mock counts a day when the student submits a test or finishes a daily quiz. Confirm that, or change it, before writing code. Also confirm the daily-goal unit (questions answered, as in the mock).

Tables (sketch):

- `notification_inbox(id, user_id, category, title, body, deep_link, created_at, read_at, source_type, source_id)`, indexed by `(user_id, created_at desc)` and by unread.
- `user_daily_activity(user_id, day, questions_answered, tests_submitted, quiz_done)` primary key `(user_id, day)`, India day.
- `user_daily_goal(user_id, target, unit)`.

Routes:

| Route | Rule |
|---|---|
| `GET /notifications/inbox?cursor&unread_only` | Newest first, cursor paging |
| `GET /notifications/inbox/unread-count` | Cheap; the bell polls it |
| `POST /notifications/inbox/{id}/read`, `POST /notifications/inbox/read-all`, `DELETE /notifications/inbox/{id}` | Own rows only |
| `GET /users/me/streak` | `current_streak, longest_streak, last_7_days[{date, active, count}], today{done, target, unit}`; India day boundary |
| `GET`, `PUT /users/me/daily-goal` | Target within a sane range (for example 1 to 200) |

Work: every existing push send also writes an inbox row (one place, in the notification sender, so exam-date and plan alerts appear in the inbox too). Activity counters are credited from the existing submit and answer events, in the same transaction as the analytics pipeline from phase 7.5, so a retried submit cannot count twice.

Tests: day rollover at midnight India time; a missed day resets the streak; read, read-all and delete are scoped to the owner; a push creates exactly one inbox row; double submit counts once.

Done when: the website runs with `NEXT_PUBLIC_USE_MOCKS=false` for inbox and streak and its e2e passes, and the streak numbers match the rule written in the phase summary.

## Phase 17: Announcements and daily quiz

Goal: staff can send a message to students and schedule the daily quiz, and students see both.

Tables: `announcements` (fields as in `BACKEND_NEEDS.md` section 3) and `daily_quizzes(exam_id, day, test_id)` with a unique `(exam_id, day)` and a unique `test_id`.

Routes: the five announcement routes and the three daily-quiz routes in `BACKEND_NEEDS.md` (sections 3 and 5), plus the student route `GET /exams/{slug}/daily-quiz` returning `{date, test_id, question_count, duration_minutes, attempted}`.

Rules to enforce, with the codes the screens already show: announcement title 1 to 120, body 1 to 1000, link is an in-app path or https, schedule at least a minute ahead, sent or cancelled ones are locked (`announcement_locked`, `announcement_sent`); daily quiz cannot be set for a past day (`date_in_past`), the same test cannot be used twice (`test_already_scheduled`), today and earlier days cannot be removed (`date_locked`), the test must be published and belong to the exam.

Work: sending writes one inbox row per recipient (batched, in the worker, idempotent per announcement) and a push when chosen, to students who follow the exam (or all students). A beat task sends scheduled announcements and credits `quiz_done` for the streak when the daily quiz test is submitted. Audit actions: `announcements.created|updated|sent|cancelled`, `daily_quiz.scheduled|cleared`.

Tests: a scheduled announcement goes out once even if the worker restarts; recipients are only the exam's followers; a retried send does not duplicate rows; the quiz of a day is the same for everyone; attempting it credits the streak.

Done when: the admin console's announcements and daily quiz screens and the website's daily quiz run with mocks off.

## Phase 18: Staff operations

Goal: no more command-line steps for staff, and a real view of what staff did.

Routes (contracts in `BACKEND_NEEDS.md` sections 1 and 2):

- `GET /admin/users`, `POST /admin/users/{id}/role`, `POST /admin/users/{id}/status`, `POST /admin/staff`.
- `GET /admin/action-log` over the existing `admin_audit_log` table, joined to the actor's email.
- `GET /admin/dashboard/stats` for the Today screen: new students this week, active students, orders and revenue this week, open reports, review queue size, stale exam dates. Cheap queries, cached for a minute.

Rules: reason required (1 to 200 characters); you cannot change or disable yourself; the last active admin is protected; disabling revokes refresh tokens; staff creation sends the same activation email `create-admin` sends. The action log never exposes secrets in `before` or `after`: add a filter that drops any key containing `password`, `token` or `secret` at write time.

Tests: each rule above, role changes take effect on the next request, disabled users cannot log in or refresh, log paging and filters, the log shows the changes made by phases 15 to 17.

Done when: the console's Users and Action log run on the real routes, Today shows real numbers, and `python -m app.cli create-admin` remains only as an emergency tool.

## Phase 19: Current affairs

Goal: students get a daily feed, written and reviewed by staff, following ADR 001.

Owner decision first: **D4, who writes it every day.** The feature is only as good as its daily author. Decide between a staff writer, an editor with an assisted draft from the AI pipeline (always reviewed), or an external feed. The schema below does not depend on the answer, but the review rules do.

Tables: `current_affairs(id, exam_id, title, summary, source_name, source_url, published_on, importance, status, created_by, updated_at)` and `current_affairs_topics(item_id, topic_id)`.

Routes: staff CRUD and status moves (section 4 of `BACKEND_NEEDS.md`); student `GET /current-affairs?exam_slug&from&topic_id&importance&cursor`, published items only, newest first.

Rules: allowed moves `draft → in_review → published → retired`, `in_review → draft`, `retired → draft`; only an admin publishes; a published item is not edited in place; title 1 to 200, summary 1 to 600, source link is https, the news day is not in the future, topics belong to the exam's syllabus. Prefer a source link on every item, and show it to students.

Tests: transitions and who may make them, topic filter, importance filter, paging, a retired item disappears from the feed at once.

Done when: the console's Current affairs screen and the website feed run with mocks off, and one real week of items has been written through the screen.

## Phase 20: AI tutor and quiz from notes

Goal: the two AI features the website already has screens for, with the safety work they need. This is the largest phase, so split it in two branches.

20a, AI tutor:

- `POST /ai/tutor/sessions`, `GET /ai/tutor/sessions`, `GET /ai/tutor/sessions/{id}`, `POST /ai/tutor/sessions/{id}/messages`, `POST /ai/tutor/sessions/{id}/feedback`, `DELETE /ai/tutor/sessions/{id}`.
- Reuse the phase 6 pieces: the quota service and policy (`free_monthly_units`, `exam_daily_units`), grounding, the injection hardening (no links or markup in output, fenced context), and the cost caps.
- Staff side: `GET /admin/ai/tutor/sessions` with filters (flagged, thumbs down) and a way to mark a conversation reviewed, so the console can add a moderation screen.

20b, quiz from notes or a PDF:

- `POST /ai/practice-tests/from-source` taking text or a file, with an `Idempotency-Key`, returning 202 and a job id; the job then looks like the existing AI practice-test jobs.
- New safety work: a size limit and page limit on files, a content-type check, a malware scan before anything is read, text extracted with the phase 2b pipeline, and the same injection guard on the extracted text.

Owner decision: confirm the quota numbers (they are placeholders from phase 6.0), and whether the tutor is paid-only or has a free allowance.

Tests: quota is charged once per request and refunded on a failed job; a hostile document cannot change instructions or inject links; deleting a session removes its messages; a student cannot read another student's session; golden-set evals for answer quality, as phase 6 did.

Done when: both website screens run on the real routes, the evals meet the thresholds written in the phase summary, and the abuse tests pass.

## Phase 21: Launch readiness

Most of this is not code. Start the owner items now because they take calendar time.

| Item | Detail |
|---|---|
| Real payments | The `rzp_test_` key is rejected with 401. Get valid test keys, run one real purchase and one real refund end to end, then go live with live keys and the webhook secret. The website's buy test and the console's refund screen have never run against real Razorpay. |
| Key rotation | Rotate the Firebase service key that was shared in chat. Generate the VAPID key for web push. |
| Video at scale | Presigned direct-to-S3 multipart upload with progress for the console, then HLS transcoding and a CDN, replacing the single MP4 on local disk. |
| Antivirus | Run a ClamAV (`clamd`) server next to the API and set `CLAMAV_HOST` and `UPLOAD_SCAN_REQUIRED=true`. Until then uploaded PDFs only get the structural screen. |
| Environment | AWS staging, then production: secrets in the secret store, `TRUSTED_PROXY_HOPS` set for the real proxy chain, CORS limited to the real origins, backups and a restore drill. |
| Security pass | Rate limits on every new route, an authorisation test per admin route (editor, student and anonymous each refused), dependency audit, and a review of what each new route logs. |
| Content | Lawyer review of `/terms` and `/privacy`, native-speaker review of the Hindi strings, and a real Hindi compilation PDF trial through the extraction screen. |
| Quality | A load test of the hot student routes (catalog, test attempt, inbox count), and the Lighthouse budget run on the website, which could not launch Chromium here. |

Done when: a real rupee payment and refund have run, staging mirrors production, and the checklist above is signed off.

## Risks and how this plan handles them

- **A deferred decision becomes a rewrite.** D2 and D4 are asked at the start of the phase that needs them, with the default to build if the answer is "as in the mock".
- **Mock and real drift.** The mock enforces the same rules and error codes as these specs. When a phase ships, replay the console's e2e against the real routes before deleting the mock.
- **Silent fan-out cost.** Announcements and inbox writes can create many rows. Phase 17 batches them in the worker and makes the send idempotent per announcement.
- **AI abuse and cost.** Phase 20 reuses the policy caps and adds file and prompt-injection checks before any new input reaches a model.
- **Scope creep inside phase 15.** Each of its twelve items is independent. Ship them as separate commits and drop any that grows past a day.
