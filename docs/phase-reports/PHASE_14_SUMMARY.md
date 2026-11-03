# Phase 14 summary — exam dates per stage, and plans that rebuild themselves

Branch `phase/14-stage-dates-auto-rebuild` (from `phase/13-study-plan-exam-date`) · 2026-10-03 · technical detail in [`PHASE_14_REPORT.md`](PHASE_14_REPORT.md). You asked for three things: tie dates to a stage, rebuild plans automatically, and document the new study-plan fields for the frontend. All three are done.

## What changed for students

- **The right date for their stage.** An admin can mark an exam date as belonging to Tier 1, Tier 2 and so on, or leave it for the whole exam. A student who picked Tier 2 in their goal gets the Tier 2 date for their study plan; a Tier 1 date is never used for them. If there is no date for their own stage, a whole-exam date is used. A date for their own stage beats a whole-exam one, even if the whole-exam one is sooner.
- **Notifications match too.** A Tier 2 date is pushed only to students aiming at Tier 2 and to students who chose no stage. A whole-exam date goes to every follower.
- **Plans rebuild themselves.** When an admin publishes a corrected exam date, every plan that was built from the official date and now disagrees is rebuilt within about a minute: a fresh schedule to the new date, the same daily minutes, and the student's ticks kept for tasks that still exist. The student gets a push ("Study plan updated: SSC CGL — the exam date is now …") if they have notifications on, and the plan shows a `rebuilt` note with the previous date.
- **Their own dates are respected.** A plan built from a date the student typed is never replaced. It only shows a flag that the official date differs, so the app can offer to update it.

## For admins

- The exam-date form has an optional **stage**. The stage must belong to that exam (the database enforces it).
- Correcting a date still goes through a revision. Moving a date to another stage works the same way.

## For the frontend team

The guide `docs/FRONTEND_PUSH_INTEGRATION.md` now has a section on study plans with every new field (`exam_date_source`, `exam_date_certainty`, `official_exam_date`, `official_date_differs`, `exam_stage_slug`, `rebuilt`), the preview endpoint, the new `stage` filter and `stage_slug` on dates, the new `plan` push type, and the point that **a rebuilt plan has a new id**, so the app should always load the current plan rather than caching an id.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | One event type had to start two separate pieces of work (rebuild plans, send notifications), but the event system sends each type to a single task. | One combined task does rebuild, then notify, in a safe order. Every step can be repeated without effect, so a retry is harmless. |
| 2 | Two rebuilds at the same moment could both try to replace the same plan. | A per-student lock, plus a rebuild key unique per old plan. I removed both to prove the test fails without them. |
| 3 | My rebuild loop counted the plans it had just created as "unchanged" because it paged through plans in ID order. | It now only looks at plans that existed when the run started. |
| 4 | Replacing a plan would lose the student's progress. | Ticks are copied to the new plan for every task key it still contains. |
| 5 | One student's failure could block everyone else's rebuild. | Each student is rebuilt in their own transaction; a failure is counted, the rest continue, and the task retries only the failed ones. |
| 6 | The database tool missed the new safety rules again. | I added them by hand (rebuild reason and previous date must come together, and the new notification type), and the migration round-trips. |

## Not finished or not verified

- Only one stage per date. A date that applies to several (but not all) stages must be entered once per stage.
- A student who changes their goal stage later keeps their old plan until they rebuild it, or until the next date change. Plans don't rebuild on a goal change.
- Plans with a date the student typed are never auto-rebuilt (by design).
- The "date changed" and "plan updated" pushes can both arrive for the same student; the daily limit of 3 is the only brake.
- If an admin publishes a wrong date, plans rebuild to it automatically; the last-checked date on each event is the safeguard.
- Rebuild runs when a date is published, not on a schedule. If the worker is down for long and the retries run out, a plan could stay out of date until the next publish. The plan still shows `official_date_differs`.
- No load test: the rebuild processes plans in pages of 200, one transaction each, which is fine for thousands of plans but untested at that size.

## Decisions I need from you

1. Should changing the stage in a student's goal also offer or trigger a plan rebuild?
2. Should students be able to turn automatic rebuilding off for their plan?
3. Dates that apply to several stages: is entering them once per stage acceptable?
