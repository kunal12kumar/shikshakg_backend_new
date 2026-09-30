# Phase 4 summary — taking tests

Branch `phase/4-test-engine` · 2026-09-30 · technical details in [`PHASE_4_REPORT.md`](PHASE_4_REPORT.md).

## What was done

- **Students can now take a test.** They start it, answer, leave and come back (the timer keeps running on the server, so closing the tab doesn't pause it), and submit. The questions they receive never contain the answers.
- **Scoring is exact.** Correct answers earn marks, wrong ones lose negative marks, skipped ones score nothing. The math uses exact decimals, and property tests check that scores can never go above the maximum or below the total penalty.
- **Results come only after submitting.** They show the score, accuracy, the right answers with explanations, and breakdowns by section and topic. Past attempts are listed newest first.
- **Nothing is lost or counted twice.** Double-clicking Start, two devices, saving the same answer twice out of order, submitting twice, or the timer running out at the same moment as a submit: each is tested with 20 simultaneous requests and each ends with exactly one attempt, the latest answer, and one score.
- **Time-outs are handled.** A background job closes attempts left open past their deadline (with a short grace period for slow networks) and scores what was saved.
- **Tests can be built from your papers.** Staff turn a published paper into a full test in one call (sections per subject, marks from the paper), put it in a series, and publish it. A paper that is only partly known can't be turned into a full test.
- **A test freezes when the first student starts it.** Its questions can't change after that, even by accident: the database itself refuses. To change one, staff create a new version, and publishing it retires the old one.
- **Practice tests.** A student can build a private test from previous-year questions by subject or topic (newest first or a repeatable random pick). Without a purchase they can practise only on papers marked as free previews.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **A save arriving at the same moment as Submit could be accepted after the score was already calculated**, silently losing the answer. | The save now takes a shared lock on the attempt, which conflicts with the submit's update. Whichever comes second waits, so an answer is either scored or refused. A test sends saves and submits together and checks that every stored answer was scored. |
| 2 | **Two people editing a test while the first student starts it** could leave the frozen marking out of step with the questions. | Editing and starting both go through a lock on the test row, so they run one after the other. A test races them and checks the attempt's frozen list equals the final question list. |
| 3 | **Building a new version of a paper's test was blocked by my own "one test per paper" rule.** | The rule now applies per paper and version, so a new draft version can sit beside the published one. |
| 4 | **The database on my machine was out of step with the Phase 3 migration** (it had an earlier copy), so the auto-generated migration wanted to redo a Phase 3 constraint. | Recognised it as stale local state, not a real change; removed those lines and rebuilt the local database from migrations. |
| 5 | **The project's route checker refused the build** because the two new public series pages weren't declared public. | That is exactly what the checker is for; I declared them deliberately as public. |
| 6 | **Section names in my tests were wrong** ("Polity" is "Indian Polity") and one percentage was miscalculated by me. | Fixed the expectations; the code was right. |

## Not finished or not verified

- **No speed test and no query-plan check yet.** Nothing here says how many students can start a mock at once; that needs a load test on a bigger machine, and the load-testing tool isn't set up.
- **Answer keys are read when results are viewed.** If you correct a question after students submitted, their scores stay as they were but the result page shows the corrected key.
- **Access is per exam, not per series:** buying a test series for an exam opens all of that exam's series tests.
- **Test-specific "abandoned" status isn't used yet**, and building custom tests from hand-picked questions isn't built (only from papers and from practice).
- **The AI usage limits from Phase 3 are still not built.**
- Not run against a rebuilt Docker image or staging; verified with the full automated suite (457 passing) against the local database.
