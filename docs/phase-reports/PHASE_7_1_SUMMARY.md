# Phase 7.1 summary — fast or slow, and how hard each question really is

Branch `phase/7-analytics` · 2026-10-01 · technical details in [`PHASE_7_1_REPORT.md`](PHASE_7_1_REPORT.md).

## What was done

- **Every answered question now gets a time label**: *fast and right* (a strength), *fast and wrong* (careless, or never knew it), *slow and right* (knew it but took long), *slow and wrong* (a priority weakness). Skipped questions get none.
- **"Fast" means fast for that question.** Once at least 30 students have answered a question, the yardstick is how long the typical student took. Before that, it is the test's average time per question.
- **A label never changes afterwards.** The yardstick used is saved with the label, so reprocessing later (or tomorrow's updated statistics) cannot silently rewrite what a student was told.
- **Nightly question statistics** (02:30 India time): how many answered each question, what share got it right, the median and 90th-percentile time, and how hard it empirically is. Redoing the job gives the same numbers.
- **Staff list of suspicious questions**: those that at least 20 students answered and under 10 % got right. These are worth re-checking for a wrong answer key, though a truly hard question looks the same.
- **Two new endpoints:** a student's labels for their own submitted test, and the staff suspicious-questions list.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The yardstick changes every night, so reprocessing would give different labels ("replay must give identical state"). | Labels are written once with their yardstick, never overwritten; a test changes the statistics and proves nothing moves. |
| 2 | The nightly job would re-pick very recent questions forever, because the safety margin keeps them looking stale. | The job walks questions in id order with a bookmark, so one pass always moves forward. |
| 3 | A test submitted while the nightly job was reading could be missed for good. | The job stamps its own time five minutes early, so the next run picks anything borderline up again. |
| 4 | My shell mangled two files while I was writing them (quote handling). | Re-wrote them with the file tool; the tests caught nothing wrong afterwards. |
| 5 | Type-checker would not accept a plain true/false column as a filter. | Used an explicit "is true" test. |

## Not finished or not verified

- **Speed at scale is unmeasured.** The nightly query scans all answers; I did not test it on a large dataset or add an index on a guess.
- **Your numbers**: 30 answers before trusting the typical time, 20 answers and 10 % for "suspicious" are my starting values.
- **A long reading question will look "slow"** against the test-average time until 30 students have answered it.
- **Typical time mixes all kinds of tests** (real exam practice, AI practice, mock tests).
- **Old tests are not labelled**; only tests submitted from now on.
- Suspicious questions are only listed; nothing is pulled from students automatically.
