# Phase 7.3 summary — why mistakes happen, when to revise, and a test made of your mistakes

Branch `phase/7-analytics` · 2026-10-01 · technical details in [`PHASE_7_3_REPORT.md`](PHASE_7_3_REPORT.md).

## What was done

- **Every wrong answer gets a likely reason**, using simple rules on speed, how many times the student switched answers, and how hard the question is:
  - switched answers twice or more → *changed mind*
  - fast and wrong on an easy or medium question → *careless*
  - fast and wrong on a hard question → *likely a guess*
  - slow and wrong on a hard question → *hard question* (nothing to worry about)
  - slow and wrong on an easy or medium question → *knowledge gap*
  These are hints. A student's results page can show them next to each question and a total per reason.
- **A one-week revision calendar:** the mistake book now also says how many mistakes fall due for revision on each of the next 7 days.
- **"Practice my mistakes":** one button builds a test from the student's open mistakes, overdue ones first, then the ones missed most often. It can be narrowed to one topic and one language. The student takes it like any other test, and the result feeds back: right answers move a question up the revision ladder, wrong ones start it over. Pressing the button twice by accident (or retrying a bad connection) gives the same test, not two.
- It costs the student no AI allowance and uses no AI.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The reasons must not change if a test's analytics are redone later. | They are saved at the same moment as the fast/slow label, once, and never rewritten. |
| 2 | Two taps (or a retry) could create two tests. | A per-student, per-key lock makes the second request wait and return the first test; a test fires 8 at once and gets exactly one. |
| 3 | The database tool did not add the new "allowed values" safety rules by itself. | Added them to the migration by hand and checked them in the real database. |
| 4 | My first test used the wrong topic name format (underscore instead of hyphen) and failed. | Fixed the test; the feature was fine. |

## Not finished or not verified

- **The five rules are my judgement.** Nobody has checked them against real students or teachers; "likely a guess" is a guess about a guess.
- **No AI reason-finder** (optional in the plan). Say the word if you want one, with the understanding that it would never be shown as certain.
- **Calendar uses India time** for everyone.
- **Old unattempted practice tests are never cleaned up.**
- **Open question for you:** should the mistake book, revision and "practice my mistakes" be free for everyone or only for paid students?
