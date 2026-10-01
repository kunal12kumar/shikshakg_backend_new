# Phase 7.0 summary — the mistake book

Branch `phase/7-analytics` · 2026-10-01 · technical details in [`PHASE_7_0_REPORT.md`](PHASE_7_0_REPORT.md).

## What was done

- **A mistake book.** Every question a student answers wrongly in a submitted test goes into their book. Skipped and correct answers do not.
- **Spaced revision dates.** A wrong question is due for revision the next day; each later correct answer pushes it to 3, 7 and then 21 days; three correct answers in a row retire it. A new wrong answer starts it over. "Due" starts at midnight India time.
- **Always rebuilt, never counted up.** After each test the system re-reads the student's whole history for those questions and recomputes. If the same event arrives twice, or the whole table is wiped and rebuilt, the result is identical. A test proves it.
- **The test-finished event now does real work** (it was a placeholder), and marks the attempt's analytics as done.
- **A new screen's worth of data:** `GET /analytics/mistakes?exam_slug=…` returns counts of open, due and resolved mistakes and the list, due first.
- **Plan for the rest of Phase 7** is in `docs/PHASE_7_PLAN.md` (time quadrants and question stats, topic mastery, error types and practice-my-mistakes, adaptive AI tests).

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The first generated migration was empty because my new table was not registered with the migration tool. | Registered it, regenerated, and checked the migration in both directions. |
| 2 | The standard "last updated" trigger is not automatic on new tables. | Added it to the migration like every other table. |
| 3 | A type-check complaint that a submit time might be empty. | The query already excludes those rows; made the code say so instead of silencing the checker. |
| 4 | An old test expected the placeholder's answer ("recorded"). | Updated it to the new behaviour. |

## Not finished or not verified

- **Your numbers:** 1/3/7/21 days and "3 in a row" are my starting values.
- **Everyone is on India time** for "due" until a per-user time zone exists.
- **The list shows at most 100 entries** with no paging yet; paging comes with "practice my mistakes".
- **Question text is not in the list** (only ids and topic); the practice feature will present the questions.
- **Open question:** should the mistake book and revision be free for everyone or an entitlement feature?
