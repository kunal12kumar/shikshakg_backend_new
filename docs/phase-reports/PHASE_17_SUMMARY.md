# Phase 17 summary — announcements and the daily quiz

Branch `phase/17-announcements-daily-quiz` (from `phase/16-inbox-streak-goal`) · 2026-10-04 · technical detail in [`PHASE_17_REPORT.md`](PHASE_17_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 17. The admin console has screens for both features that ran on sample data. These are the real routes behind them, plus the student side.

## What changed

### The daily quiz

- **Staff pick the test for each day.** Administrators and content editors choose a published test for an exam's day (today or later). The day is the India day.
- **The rules are enforced by the server, in plain words.** The test must be a published test of that exam. It must be a **free preview**, because the quiz is for every student and a paid test would refuse most of them. A test can be the quiz of one day only, so students never meet the same questions twice. A day cannot be set in the past. Once students have attempted a day's quiz it cannot be swapped. Today's quiz and earlier days cannot be removed.
- **Students open today's quiz.** One call returns today's test, its length, whether the student has finished it, and the attempt they have in progress, if any. When no quiz is set, or its test was archived since, they get a clear "no daily quiz today". The attempt itself is an ordinary test attempt: nobody needs to have bought anything, and finishing it counts toward the streak from phase 16.
- **Staff see the quiz's state.** The staff list shows whether each day's test is still published, so an archived test is not a surprise on the day.

### Announcements

- **Administrators write a message** (title, text, an optional link inside the app), choose everyone or the students of one exam, and either send it now, schedule it for a time at least a minute ahead, or keep it as a draft. A draft or scheduled message can be changed or cancelled. A message that has been sent, or is being sent, cannot.
- **Delivery is done in the background and cannot double up.** "Send now" hands the message to a worker, which writes one inbox row per student in batches. If the worker stops halfway, or the job runs twice, nobody gets it twice and the job finishes. A one-minute sweep sends scheduled messages when their time comes and finishes any that were left half done.
- **Optional push.** Announcements are a second push category, **off until a student turns it on**. A student who turned it on and has a device is queued. At send time the same rules apply as for exam dates: the choice is checked again, quiet hours are respected, and the daily limit holds.
- **Staff see how it went.** Each sent message shows how many students it reached and how many have read it.

## For the frontend team

- **Admin console:** the routes and rules are in `shikshakg_admin_frontend/docs/BACKEND_NEEDS.md` (sections 3 and 5). Where the real routes differ from what the console's sample data does, the console needs a small change; the list is in the report.
- **Website:** `docs/FRONTEND_PUSH_INTEGRATION.md` section 11 has the daily quiz route (including the 404 when there is no quiz) and the announcement push. The notification settings now list **two** categories, so the settings screen needs a switch for announcements.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | I named a method `list` in the announcements service. Inside that class it replaced Python's own `list`, so the next method's type hint crashed the whole app at startup. | Renamed to `list_page` (and `list_days` in the daily quiz service for the same reason). |
| 2 | A new request body accepted fields it did not know about and ignored them, unlike the rest of the API. A test caught it. | Both new bodies now refuse unknown fields. |
| 3 | The push sender assumed every notification was about an exam date: its lookups, stale checks and wording. | I generalised it with one extra branch for announcements and left the exam-date path as it was. The 78 existing push, exam-date and plan tests, and the full suite, pass unchanged. |
| 4 | The new tests could not run while the previous phase's full suite was running, because both use the same test database. | I waited for that run to finish, then ran everything. |
| 5 | One test of mine tried to unpack an async generator. | Fixed in the test. |

## Decisions I made that you may want to change

- **Links in announcements must stay inside the app** (`/exams/bpsc/tests`). An `https://` address is refused. The inbox and the push can only open app pages, and the earlier plan allowed external links, which could never have worked.
- **Announcements go to students only,** not to staff accounts, even if they follow an exam.
- **A new status, `sending`,** exists between "scheduled" and "sent". The console's sample data does not have it.
- **The daily quiz must be a free test.** A paid test is refused when scheduling.

## Not finished or not verified

- **The local stack is not rebuilt.** The running API and worker are the old code, and the three migrations are not applied to the local database. Run `docker compose up -d --build`, and make sure the **worker and beat** containers are rebuilt too, or "send now" will not be delivered.
- **The frontends are not switched over.** Nothing uses the new routes yet.
- **A scheduled message can go out up to a minute late** (the sweep runs every minute).
- **Scheduled sends use an exact moment.** There is no per-student time zone.
- **A quiz test with a closed availability window** (`available_until` passed) still shows as today's quiz but refuses the attempt. Staff should keep the window open. I did not add a check.
- **Announcement pushes share the daily limit of three** with exam-date pushes, so a busy day could crowd out a date reminder.
- **An announcement is in one language,** the one staff wrote it in.
- **A very large audience** is written in chunks of 1000, each in its own transaction. This is fine for tens of thousands and untested beyond that.
- **No retention** for inbox rows, as in phase 16.
- **Full suite:** 1215 passed, 1 skipped (Tesseract not installed).

## Decisions I need from you

1. Should announcement pushes count toward the daily limit of three, or be allowed on top of it?
2. Should the daily quiz ever be a paid test (for example as a teaser), or stay free-only?
3. Should staff accounts receive announcements too, so they can check what students see?
