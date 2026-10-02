# Phase 9.2 summary — a day-by-day study plan toward the exam date

Branch `phase/9-advanced-intelligence` · 2026-10-02 · technical details in [`PHASE_9_2_REPORT.md`](PHASE_9_2_REPORT.md).

## What was done

- **A student gives an exam date (and optionally how many minutes a day they can study) and gets a day-by-day schedule** up to that date. The exam date comes in the request, as you decided, because the profile only stores a target year. If they do not give minutes, their profile setting is used, otherwise 90.
- **How the plan is made.**
  - Topics the student has not already mastered are chosen and ranked by how weak they are and how much the exam weighs them. Topics they already know well (85 %+) are left out.
  - If a weak topic has weak or untouched prerequisites (from the new prerequisite graph), those are given the same urgency and scheduled first, so foundations come before what depends on them.
  - Time is shared out in 5-minute steps. Weak or unknown topics start with learning time and then practice; the rest is practice.
  - A short slice of every day goes to revising the student's mistakes, if they have any (10 to 15 minutes), one day a week is a full mock test, and on plans of 8+ days the last few days alternate mock tests and revision and **end on a revision day**.
  - A topic that cannot get at least 30 minutes is dropped and the plan says so. Plans longer than 90 days cover the first 90 and say it was cut off.
- **The student can tick tasks off**, with progress shown (tasks and minutes done, percent). A "today" list is included. A new plan replaces the old one (the old is kept, marked replaced). Retrying a request returns the same plan, and creating several at once still leaves exactly one active.
- **It can be checked.** A verify endpoint re-runs the planner on the figures saved with the plan and says whether it gets the same schedule. A test also edits a saved plan and confirms the check notices.
- **No promises.** The plan carries a plain note that it is a suggestion built from the student's own practice, not a guarantee.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | Looking at a real sample plan showed tasks being split across days into tiny pieces (a 5-minute "learn" block). | A 15-minute minimum piece: the earlier piece is shortened rather than leaving a sliver, and short learn blocks are folded into practice. A test checks 12 combinations of plan length and daily minutes. |
| 2 | That fix left a few minutes of slack at topic hand-overs, which could leave the last topic below the 30-minute minimum. | After packing, any topic under the minimum is dropped and reported rather than kept as a stub. |
| 3 | The "pull in prerequisites" rule I first wrote could never run (a weak prerequisite is already a candidate). | Replaced by what actually matters: the prerequisite inherits its dependent's urgency; the plan shows which topic it was boosted for. |
| 4 | My own tests had wrong arithmetic about revision minutes (15 % of 90 is 13.5, which becomes 10 in 5-minute steps). | Corrected the tests to the documented rule. |
| 5 | Several simultaneous requests could each have kept a plan active. | One lock per student and exam, and a database rule allowing only one active plan. |

## Not finished or not verified

- **The plan's shape is my judgment** (15 % revision, learn 40 % / 20 %, weekly mock, a final phase of about 15 % of the days, the 30- and 15-minute minimums). Nothing shows that following it helps, and no teacher has reviewed it.
- **A plan does not update itself.** It is a snapshot; if the student improves or falls behind, they make a new one. There is no "you are behind" warning yet.
- It names topics but does not check that a lecture or test exists for them or that the student may open it.
- Every day gets the same minutes: no days off, no different weekday hours.
- Until staff enter prerequisites, the "foundations first" rule has nothing to act on.
- Up to 10 minutes per topic hand-over can go unused.
