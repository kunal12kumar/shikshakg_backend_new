# Phase 9.3 summary — adaptive practice that starts from the foundations and trusts what students actually achieve

Branch `phase/9-advanced-intelligence` · 2026-10-02 · technical details in [`PHASE_9_3_REPORT.md`](PHASE_9_3_REPORT.md).

## What was done

Three improvements to the adaptive practice test (the one aimed at a student's weakest topics):

- **Foundations first.** If a student is weak in a topic and that topic has prerequisites they are also weak in or have never practised, about 30 % of that topic's questions now go to the prerequisites instead (at most two of them, deepest first). The test stays the same size. The test's explanation says which topic a foundation is there for, for example "this is here because Geometry builds on it".
- **Difficulty from real results, not just the label.** A question's difficulty used to be whatever its author wrote. Once at least 30 students have answered a question, its real difficulty (how many got it right) is used: a question labelled "hard" that almost everyone gets right counts as easy, and one labelled "easy" that most get wrong counts as hard. With fewer answers the author's label still applies.
- **Suspect questions go last.** Questions almost nobody gets right (the staff list of possibly wrong answer keys) are used only after all other questions, so students are less likely to be sent a question with a wrong key. They are not banned: if there is nothing else, they are used.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | My first integration test expected the foundation to get at least 3 questions, but the weak topic only holds about a third of a ten-question test, so it hands over one or two. My expectation was wrong, not the feature. | Kept the exact 30 % arithmetic in unit tests (21 of them) and made the end-to-end test check what the endpoint promises: the foundation gets places it did not have before, is labelled, and the test stays the same size. |
| 2 | Docker had stopped again when I resumed, so the database tests could not run. | Restarted it from the command line, confirmed free disk space had recovered (15 GB), and re-ran everything. |
| 3 | A test with thin statistics (10 answers) could have been wrongly treated as measured. | Only questions with enough answers use the measured value, and a test with a "thin evidence" question proves it keeps its label. |

## Not finished or not verified

- **Every number here is my guess**: 30 % to foundations, at most two foundations, and the "easy" and "hard" lines (70 % and 40 % correct). Nothing shows these help students learn.
- **No prerequisites have been entered yet**, so the foundations rule does nothing for real exams until staff add them.
- Measured difficulty needs 30 answers per question, so with a small bank and few students most questions will still use their label for a while. It also treats all students and all situations alike (a question may be hard only under exam time pressure).
- A short test gives a foundation only one or two questions.
