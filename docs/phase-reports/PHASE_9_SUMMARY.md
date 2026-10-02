# Phase 9 summary — readiness, a study plan, and "learn this first"

Branch `phase/9-advanced-intelligence` · 2026-10-02 · technical roll-up in [`PHASE_9_REPORT.md`](PHASE_9_REPORT.md). Each step has its own summary: `PHASE_9_0_SUMMARY.md` … `PHASE_9_4_SUMMARY.md`.

## What a student gets now

- **An exam-readiness breakdown.** Eight separate measures (how much of the syllabus they have covered, their topic mastery, past-year-question accuracy, mock-test results, recent accuracy, speed, how up-to-date their revision is, and whether they have recently worked on their weak topics), each with the numbers behind it. An overall indicator and a label (early, developing, solid, strong) appear only when there is real evidence of how they perform, and the page says how much of the picture it actually had. **It never predicts a result, rank or selection**, and says so. Every day's figures are saved, and a "verify" check can re-run any saved day and confirm the same answer.
- **A day-by-day study plan** to the exam date they give. It spends time on the topics where they are weakest and the exam cares most, studies foundations before the topics that depend on them, keeps a short daily slice for revising mistakes, sets a mock test one day a week, and ends with a few days of mocks and revision that finish on a revision day. They can tick tasks off and see progress. It is a suggestion, not a guarantee.
- **Smarter adaptive practice.** When they are weak in a topic whose foundations are also weak, some of the practice goes to those foundations first. Question difficulty now comes from how students actually did once enough have answered, and questions almost nobody gets right (possible wrong answer keys) are used last.

## What staff get

- A way to say which topics should be learned before which (a prerequisite list per topic) that **refuses loops** and records every change.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | A brand-new student got a readiness of 0.0 just because they had covered none of the syllabus. | An overall is withheld until there is real performance evidence; coverage still shows on its own. |
| 2 | A shared ordering function pushed the most urgent topic to the back of a long list, so the plan dropped the topic that needed the most help. | It now always picks the best topic that is ready; tests cover the exact case. |
| 3 | Someone could send the same retry key for a different exam and be handed the first exam's plan or test back (a bug from two earlier phases too). | A key used for another exam is now refused; I proved the new tests fail without the fix. |
| 4 | Plans were splitting tasks into tiny pieces and leaving the last topic with a few minutes. | A 15-minute minimum piece, and any topic left under 30 minutes is dropped and reported. |
| 5 | A rule I wrote for the planner could never run. | Replaced with what really matters: a prerequisite inherits the urgency of the topic that needs it. |
| 6 | Reading a prerequisite list over and over made the "foundations first" step twice as slow as needed. | Built the lookup once; same answers, 49 ms down to 26 ms. |
| 7 | My computer's disk filled up and Docker stopped twice during testing. | I restarted Docker and re-ran everything cleanly. One batch of test errors from that time could not be reproduced, so its cause is unexplained. |

## Not finished or not verified

- **Nothing shows any of this improves results.** Every weight, cut-off and rule of thumb (for example "mock tests count 20 %" or "foundations get 30 % of the practice") is my guess, and no teacher or student has reviewed it.
- **No prerequisites have been entered yet**, so "foundations first" does nothing for real exams until staff add some.
- A study plan does not update itself as the student improves, does not check that a lecture or test exists for a topic or that the student may open it, and gives every day the same minutes.
- Everything was measured on one laptop with made-up data; one database write in the readiness page is slower than expected and I could not explain why.

## Decisions I need from you

1. **Should students see a single readiness number at all,** or only the eight separate measures? Even with the disclaimer, a number can be read as a promise.
2. Who confirms the weights and the shape of the plan, and who enters the topic prerequisites?
3. Should the exam date be saved on the student's goals, so plans and reminders can use it?
4. Earlier open questions still stand (free or paid mistake book and plans, the optional AI reason-finder, the purchase-prompt defaults, my placeholder numbers, who reviews AI questions).
