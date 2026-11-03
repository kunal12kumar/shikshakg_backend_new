# Phase 7 summary — the platform now learns from how each student does

Branch `phase/7-analytics` · 2026-10-01 · technical roll-up in [`PHASE_7_REPORT.md`](PHASE_7_REPORT.md). Each step has its own summary: `PHASE_7_0_SUMMARY.md` … `PHASE_7_5_SUMMARY.md`.

## What a student gets now

- **A mistake book** with a revision calendar: every wrongly answered question comes back after 1, 3, 7, then 21 days, and retires after three correct answers in a row.
- **"Practice my mistakes":** one button builds a test from those questions, overdue first.
- **A mastery score per topic**, with how much evidence is behind it. Recent answers count more, hard questions count more, and a topic left alone drifts back toward "unknown".
- **A fast/slow label on each answer** (strength, careless, inefficient, priority weakness) and **a likely reason for each wrong answer** (changed mind, careless, guess, hard question, knowledge gap).
- **Adaptive practice:** a test aimed at the weakest, most examined topics plus overdue revision, one step harder than the student's level, with the reasoning shown.
- **A coaching note** from 6.5 that sits on top of the same numbers.

For staff: a list of questions almost nobody gets right, which are worth re-checking for a wrong answer key.

## How it is built

Everything is recalculated from the student's full answer history after each test, never counted up. That makes it safe to run twice, out of order, or after a crash, and a test wipes the whole analytics layer and rebuilds it to identical results. A safety-net job picks up any test whose analytics got lost, and doubles as the catch-up for tests taken before this feature existed.

## Problems faced and how they were solved

The details are in each step's summary. The biggest ones:

| # | Problem | How it was solved |
|---|---|---|
| 1 | Scores that depend on today's date cannot be replayed to the same value. | Store the evidence; apply time decay only when reading (7.2). |
| 2 | Time labels would change every night as the statistics change. | Write each label once with the yardstick it used (7.1). |
| 3 | Retries and double clicks could create duplicate tests or charges. | A lock per student and request key; the charge and the search share one transaction (7.3, 7.4). |
| 4 | The nightly statistics job would not scale. | Found by measuring on a million answers; now driven by a list of changed questions with an index (7.5). |
| 5 | My weak-evidence cut-off labelled two answers as "medium evidence". | A test caught it; raised the cut-off (7.2). |
| 6 | A few tool and quoting slips corrupted a regular expression and half-edited files. | The tests caught them; files were rewritten properly (7.1, 7.5). |

## Not finished or not verified

- **Nobody has shown any of this helps students learn.** Every number (revision days, half-life, level cut-offs, the 30 % revision share, and so on) is my starting guess. No teacher has reviewed the rules, and no real students have used them.
- Exam topic weights are empty in the development data, so "the exam cares more about this topic" is proven by unit tests only.
- Measured on made-up data on one laptop; no load test of the whole system.
- A test whose analytics keep failing is retried forever and logged; nothing alerts if the changed-questions list grows.
- Everyone's day is India time.

## Decisions I need from you

1. Free or paid: the mistake book, revision and "practice my mistakes"?
2. Do you want the optional AI "reason finder" for wrong answers?
3. Please confirm or replace my numbers (here and the Phase 6 quota numbers).
4. Who looks at the suspicious-questions list first?
