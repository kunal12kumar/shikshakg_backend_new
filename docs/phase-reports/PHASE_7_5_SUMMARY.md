# Phase 7.5 summary — making the analytics safe to leave running

Branch `phase/7-analytics` · 2026-10-01 · technical details in [`PHASE_7_5_REPORT.md`](PHASE_7_5_REPORT.md).

## What was done

- **One path, all or nothing.** Everything that happens after a student submits a test (mistake book, fast/slow labels, mastery, question statistics bookkeeping) now runs as one unit. If any part fails, none of it is saved and the test stays marked "analytics pending", so it is retried cleanly.
- **A safety net for lost work.** Every 5 minutes a job looks for submitted tests whose analytics never ran (the message got lost, or the test was taken before this feature existed) and processes them. This also fills in history for old tests.
- **Proof that redoing everything gives the same answers.** A test wipes all four analytics tables, replays all of a student's tests twice, in scrambled order, and gets exactly the original results, including the fast/slow labels and question statistics. Another test runs 16 overlapping reprocessing jobs and gets the same result with no deadlock.
- **Measured it on a million answers** (2,000 students, 20,000 tests). Most lookups take under a millisecond. Processing one test takes about 0.15 seconds. The nightly question-statistics job for all 5,000 questions takes about 7 seconds.
- **Found and fixed a real scaling problem.** My nightly statistics job from 7.1 re-read every answer ever given on every batch, with no index to help. It now keeps a short list of questions that changed and only recalculates those, with an index to find their answers.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The nightly job would not scale (measured, not guessed). | Index on the answers' question, plus a "changed questions" list claimed safely by workers. |
| 2 | My first performance run crashed the local database during a huge one-shot data load. | Loaded the test data in ten smaller pieces; the database was fine afterwards and the dev data was untouched. |
| 3 | At the default settings, catching up on 20,000 old tests would have taken about 55 hours. | Raised the catch-up batch from 100 to 500 per run; it can also be run by hand. |
| 4 | Two jobs touching the same student at once could in theory lock each other. | All writes now go in a fixed order, and a test with 16 overlapping runs passes. |
| 5 | A Windows quirk (the wrong event loop) stopped my measurement script at first. | Used the same loop setting as the earlier measurement script. |

## Not finished or not verified

- **The worst night did not get faster**, only ordinary nights did, and I did not measure an ordinary night.
- **Numbers are from a laptop with made-up data.** They show shapes, not capacity. No load test with the whole system running.
- **A permanently failing test is retried every 5 minutes forever**; it is logged each time, but there is no "give up" state and no alert if the changed-questions list grows.
- A very popular question (millions of answers) will cost more each time it changes.
