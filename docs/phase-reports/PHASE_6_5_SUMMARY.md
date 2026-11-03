# Phase 6.5 summary — performance insights

Branch `phase/6-ai-rag` · 2026-10-01 · technical details in [`PHASE_6_5_REPORT.md`](PHASE_6_5_REPORT.md).

## What was done

- **A new endpoint:** `GET /api/v1/ai/insights?exam_slug=…` (optional `&language=hi|en`). It gives a student a short coaching note, three parts: what is going well, what to focus on, and one next step. It is based on their last 20 submitted tests for that exam.
- **The numbers are computed by the database, not the AI.** Per topic, the server works out answered, correct, wrong, accuracy and average seconds per question, and hands the AI that finished table. The AI only puts it into words.
- **Every number in the note is checked.** If the note contains a figure that is not in the table (a rounded percentage, an invented "97 %"), it is thrown away. It gets one retry, then a plain built-in note that contains no figures at all, so a student always gets something and never a wrong number.
- **Honest about thin data.** A topic with fewer than 5 answered questions is flagged, and the AI is told to say "so far" rather than draw a conclusion. It may not predict results or promise selection.
- **Cheap.** An identical table gives the same note from a one-hour cache (no AI call); any new test changes the table and so refreshes it. A fresh note costs about a tenth of a cent.

## What I measured

Real Nova Pro, three made-up performance tables (mixed, all strong, one tiny topic) in English and Hindi, twice each: **12 of 12 notes were usable on the first try**, with figures copied exactly (e.g. 87.5, 30.0) and the tiny topic correctly hedged.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **The AI would have been given raw milliseconds** and could turn them into "about 12 seconds", which the number check would then (rightly) reject. | The server now sends seconds per question, already worked out. |
| 2 | **My fallback note sorted accuracy as text**, so 9 % would rank above 50 % and the "weakest topic" would be wrong. | Sort numerically; a test covers exactly this case. |
| 3 | **My first version of the AI call blocked the server while waiting** and ignored the shared limit on parallel AI calls. | Rewrote it as the explanations feature does: run in a worker thread inside the shared slot. |
| 4 | **Every request would have cost an AI call.** | One-hour cache keyed by the figures themselves; it never stores the fallback note, so a recovered AI is used next time. |
| 5 | **Lint and type rules** (logging style, assertions, the semaphore API). | Matched the codebase's conventions. |

## Not finished or not verified

- **No daily cap for free students on insights** (explanations have one). The cost is tiny and the cache bounds repeats, but it is your call whether free students should get this free, limited, or paid. Say the word and it is a small addition like the explanation cap.
- **Quality judged on three invented tables by me**, not real students or a teacher. In Hindi the AI sometimes translates topic names (e.g. "गुप्त काल") even though told not to; it reads well and cannot change a number.
- **Last 20 tests only, no trend over time**, and accuracy is raw (not adjusted for how hard each test was).
- **The 5-question "thin evidence" rule and the 20-test window are fixed in code**, not yet settings.
