# Phase 16 summary — inbox, streak and daily goal

Branch `phase/16-inbox-streak-goal` (from `phase/15-fixes-and-small-gaps`) · 2026-10-04 · technical detail in [`PHASE_16_REPORT.md`](PHASE_16_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 16. The website's bell, Home streak card and daily goal were built against mock routes. These are the real ones, with the same shapes.

## What changed for students

- **A real inbox behind the bell.** Every exam date that is published or corrected, every "7 days to go" and "tomorrow" reminder, and every "your study plan was rebuilt" notice now lands in the student's inbox. It works even for a student who never turned push on or has no phone registered: the inbox is the in-app list, not a channel to opt into. The text is written in the student's language when the notice is created, and the link opens the right page (`/dates?exam=…` or `/study-plan`).
- **Reading and tidying.** A student can list their notifications (newest first, in pages, or only unread), see how many are unread for the badge, mark one or all as read, and delete one. Nobody can see, read or delete someone else's.
- **A streak that cannot go wrong.** The number of days in a row the student reached their daily goal, the best run ever (looking back about two years), the last seven days, and today's progress. It is worked out from the tests the student finished, every time it is asked for, so it never drifts and a retried submit cannot count twice.
- **A daily goal.** Between 1 and 500 questions, 10 until the student changes it.

## The streak rule I built (decision D2)

You had not yet confirmed the rule, so I built what the website's mock already does:

- A day is India time, midnight to midnight.
- A day is **active** when the student answered at least their goal in tests they finished. A test that the timer submitted counts too. A daily quiz and an AI practice test are tests, so they count the same.
- **Today does not break a streak** until the day is over, so a student who has not practised yet still sees yesterday's run.
- **Changing the goal changes the past.** Raising the goal makes earlier days that fell short stop counting, because nothing is stored.

If you want a different rule (for example "any one question a day", or the goal frozen on each day), say so; it is a small change in one place (`app/modules/engagement/streak.py`).

## For the frontend team

Routes, shapes and the two cautions are in `docs/FRONTEND_PUSH_INTEGRATION.md` section 10:

- the shapes match the mocks, so no screen changes;
- when the real inbox is on, **do not also add a pushed message locally** (the mock's `addLocal`), or it shows twice;
- the website has one switch, `NEXT_PUBLIC_USE_MOCKS`, for every mock (inbox, streak, tutor, current affairs, daily quiz). Turning it off now would break the features whose routes do not exist yet, so it needs one switch per feature first.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The plan called for a table of activity per day, filled when a test is submitted. | I did not build it. The attempts already hold the answer, so the streak is a grouped query over them. That removes a second copy that could disagree, a place for double counting, and a backfill. The cost is one small query per request, noted below. |
| 2 | A new table with an `updated_at` column failed the repo's rule that every such table has the updating trigger. | The migration adds the trigger and its downgrade removes it. |
| 3 | The notification producers only queue push for students who opted in and have a device, but the inbox must reach everyone who follows the exam. | The inbox write is its own query in the same place and the same transaction, with its own audience rule (follows the exam, matches the stage, active account) and without the push conditions. |
| 4 | The producers can run more than once for the same event (a redelivered message, a reminder job run twice). | One row per student per producing event, enforced by a unique key, and a test runs the producer three times. |
| 5 | A shell command that wrote several files at once was rejected, so none of them were written. | I wrote the files separately and re-ran every check. |

## Not finished or not verified

- **The local stack is not rebuilt.** The running API is still the old code and the two new tables are not in the local database. Run `docker compose up -d --build` before pointing a frontend at it.
- **The website is not switched over,** and cannot be until it has one mock switch per feature (above).
- **No old inbox rows.** Dates published before this phase have no inbox row. Only new notifications appear.
- **The inbox never shrinks.** There is no retention rule yet; rows stay until the student deletes them.
- **A very large exam could make one big transaction.** The inbox rows are written in chunks of 1000 inside the transaction that queues the push. This is fine for thousands of followers and untested at hundreds of thousands.
- **The streak is recomputed on every request,** from up to about 800 days of a student's finished tests. This is a small, indexed query for one student, but a student with very many attempts, or a busy home screen polling it, would justify a short cache. No load test was run.
- **The Hindi text** of the notices is the unreviewed text from phase 12.
- **Full suite:** 1185 passed, 1 skipped (Tesseract not installed).

## Decisions I need from you

1. Is the streak rule above what you want (D2)? In particular: should a missed day ever be forgiven, and should the goal apply to past days or only from today?
2. Should the inbox show dates to students who follow an exam but turned push off? I built it so it does, because the inbox is not a push channel. If you prefer the inbox to follow the push opt-in, it is one condition to add.
3. How long should inbox rows be kept (for example 90 days)?
