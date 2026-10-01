# Phase 7.2 summary — how well does a student know each topic

Branch `phase/7-analytics` · 2026-10-01 · technical details in [`PHASE_7_2_REPORT.md`](PHASE_7_2_REPORT.md).

## What was done

- **A mastery score for every topic a student has practised**, shown with how much evidence is behind it. A new endpoint, `GET /analytics/mastery?exam_slug=…`, lists topics weakest first.
- **How the score is worked out:**
  - Recent answers count more than old ones (an answer loses half its weight every 30 days).
  - A right answer on a hard question counts for more than on an easy one; a wrong answer on an easy question counts against the student more than on a hard one.
  - AI-written questions count a little less (70 %) than real past-paper questions.
  - The score starts at 50 % and moves only as evidence builds, so one lucky answer reads as "about 60 %, not enough evidence", never as mastery.
- **Leaving a topic alone lowers confidence** and drifts the score back toward 50 %, with no nightly job: it is worked out when read.
- **Always rebuilt from the answer history.** The system stores the evidence, not a score that depends on today's date, so redoing a test's analytics in any order, or wiping and rebuilding the table, gives the identical result. A test proves it.
- **The method is replaceable**: the version number is stored, so a better algorithm can be added later without changing the tables.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | A score that includes "today" cannot be replayed to the same value. | Store the evidence as of the last answer; apply the time decay only when reading. |
| 2 | Replaying an old test would read a different slice of history than replaying the newest one. | The history window is anchored to the student's latest answer in those topics, not to the test being processed. |
| 3 | My test showed two wrong answers on easy questions were labelled "medium evidence". | Raised the evidence cut-offs (low under 40 %) so two answers can never read as settled. |
| 4 | I first put the settings-to-parameters conversion inside the config file, which broke the rule that the config layer imports nothing from the app. | Moved it to where the services are assembled; the layering check stays green. |
| 5 | The type checker flagged a decay helper returning an untyped value. | Made it return a plain float. |

## Not finished or not verified

- **Every weight is my starting value** (30-day half-life, 2-and-2 starting belief, 0.7 for AI questions, the easy/hard multipliers). Nobody has checked whether the score predicts how students actually do later.
- **Changing the half-life** only takes effect for a topic when the student next practises it.
- **One score per exam and topic**; no subject totals, no trend line, no sharing between exams.
- **Only tests submitted from now on** count; there is no backfill.
- Not measured under load.
