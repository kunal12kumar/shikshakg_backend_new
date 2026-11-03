# Phase 8.0 summary — "what should I do next?", the first version

Branch `phase/8-recommendations` · 2026-10-01 · technical details in [`PHASE_8_0_REPORT.md`](PHASE_8_0_REPORT.md). The plan for all of Phase 8 is in `docs/PHASE_8_PLAN.md`.

## What was done

- **A new endpoint, `GET /recommendations?exam_slug=…`,** returns a short ranked list of next steps for a student, each with a plain-language reason and a ready-made action the app can call.
- **Two kinds of advice so far** (both about practice):
  - *Revise your mistakes* when some are due for revision today. It always comes first.
  - *Strengthen <topic>* for up to three topics where the student is weak and there is enough evidence to say so.
- **Every item says why.** The sentence is built from the student's real numbers (how many mistakes are due, their mastery percentage and how many answers it is based on), in Hindi or English depending on their language setting.
- **The action works.** The "revise" button points at the real "practice my mistakes" request, and a test runs it and gets a test built from exactly those mistakes.
- **A log of what was shown.** Each list shown is saved (what, in what order, with what score) so the ordering can be improved later. Refreshing a screen with an unchanged list does not add new rows.
- **No mixing of students.** One student never sees another's advice.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The "score a stored mastery row" logic existed in two places and I was about to add a third. | Pulled it into one shared function and pointed all three at it. |
| 2 | Logging every request would fill the table with identical lists. | The list is fingerprinted; the same list within 30 minutes reuses the earlier record. |
| 3 | A type-checker complaint on a returned id. | Gave the value an explicit type instead of silencing the check. |

## Not finished or not verified

- **Only practice advice so far.** Lectures, courses, tests and "buy this" prompts come in 8.1; caching and "that was helpful / dismiss" in 8.2.
- **Nothing shows that this ordering helps students.** The thresholds (weak below 60 %, enough evidence at 40 %) and scores are my starting guesses.
- **"Strengthen <topic>" starts a general adaptive test**, which targets the student's weakest topics overall, not that one topic specifically.
- A student with no history sees an empty list for now.
- The log has no clean-up job yet.
