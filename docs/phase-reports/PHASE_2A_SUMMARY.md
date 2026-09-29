# Phase 2a summary — Question bank & PYQ (JSON import)

Branch `phase/2a-question-bank` · 2026-09-29 · technical details in [`PHASE_2A_REPORT.md`](PHASE_2A_REPORT.md), query plans in [`phase-2a-explain.md`](phase-2a-explain.md).

## What was done

- **A question bank in PostgreSQL.** A question is stored once with its exam, subject, topic, difficulty and answer key. Its Hindi and English wording are stored as separate translations, so the two languages can never disagree about the answer. Previous-year papers are their own records (paper code, year, date, shift).
- **JSON import in the spec's format.** Staff upload a file. The app checks it, saves every record, and a background worker imports them:
  - Hindi and English records of the same question are merged into one question.
  - Importing the same file again changes nothing. Imports survive restarts and continue where they stopped.
  - Two people importing overlapping files at the same time can't create duplicates.
  - Every record gets a clear result (`created`, `updated`, `unchanged` or `failed` with a reason such as `answer_key_mismatch` or `unknown_topic`), plus warnings such as "labelled Hindi but written in English" or "possible duplicate".
- **Review workflow.** Questions move through draft → in review → published → retired, with rules (a question needs a topic and at least one language to be published). Staff can publish in bulk, edit questions safely (two editors can't overwrite each other), and publish or unpublish whole papers.
- **PYQs for students.**
  - Paper lists are public.
  - Signed-in students read a whole paper or PYQs by subject, topic or year, newest first. They choose a language, and a "practice" view hides the answers.
  - Until payments exist (Phase 3), students see **free-preview papers** only; staff see everything.
- **"Report this question".** One report per student per question. Once 5 students report a published question, it's hidden and sent back to review until staff check it.
- **Proof it's fast enough.** Generated a 210,000-question bank and measured every PYQ query: each uses its intended index and takes under 1 millisecond.
- **Checked on the real Docker stack.** A real upload went through the background worker and finished in 1.2 s. Publishing, the public list and both views worked, and re-importing made no duplicates.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **There's no payment system yet**, but studying PYQs is meant for paying students. | Followed your "free previews" decision (D3): staff see all PYQs; students see papers marked free-preview. Responses say `free_preview` so the app can show an "unlock" prompt. Phase 3 swaps in the real purchase check in one function (decision D10). |
| 2 | **The spec's own example is mislabelled**: its metadata says Hindi but the text is English. | Such records are imported with a clear `language_script_mismatch` warning instead of being rejected, so staff can fix the source file. |
| 3 | **A data field named `date` broke Python** (the name hid the `date` type inside the class). | Renamed the field internally and kept `date` as its name in the JSON, so files stay in the spec format. |
| 4 | **The generated database migration was in the wrong order**: it created links to two catalog constraints before creating those constraints. A pattern `image/%` was also double-escaped. | Reordered the migration by hand. Replaced the pattern with an explicit list of allowed image types, which is also safer. Verified upgrade, downgrade and "no drift". |
| 5 | **Empty values were being saved as the JSON text `null` instead of a real empty value.** A new database rule ("an error only when failed") caught it. The same issue had silently affected Phase 1's audit log. | Fixed once for the whole app: empty JSON values are now stored as real database NULLs. |
| 6 | **A check for "the same file describes a question two different ways" couldn't see earlier records in the same batch**, because results were saved at the end of each batch. | Each record's result is now saved straight after it's processed. |
| 7 | **Importing overlapping files at the same time deadlocked the database.** Found by a test that imports the same questions in three different orders at once. | Records in each batch are now processed in a fixed order (paper, then question number), so imports lock rows in the same order and can't block each other. A batch that still hits a deadlock is retried safely. The test passes on every run. |
| 8 | **A failed record could leave stale entries in the importer's lookup cache.** Spotted while designing, before it could happen. | Lookups learned inside a record are only kept if that record succeeds. |
| 9 | **A small precedence bug** in reading a record's id (`a or b if c else d`). | Caught in my own review before it ran, and rewritten plainly. |
| 10 | **A test set up its questions before the exam catalog existed**, so every record failed with "unknown exam". | The test setup now explicitly waits for the catalog. |
| 11 | **Hypothesis found a Unicode edge case:** the Turkish dotless "i" changes when upper-cased and then compared caselessly. | The duplicate fingerprint itself was correct (it uses Unicode's caseless matching). The test's claim was too broad, so it now covers the scripts we use: English and Hindi. |
| 12 | **The free-preview query scanned every paper.** My first fix made the *other* PYQ queries slower: the database misjudged how many rows they'd return and switched to "read everything, then sort". | Measured both. The extra condition is now used only for free-preview, and all 12 queries were re-measured. Each uses its index and stops after one page. |
| 13 | **Newer library warnings and type-checker errors** (SQLAlchemy 2.1 deprecated one call, and its query types are stricter). | Updated the code to the current APIs. Lint, type checks and module-boundary checks all pass. |
| 14 | **The end-to-end script couldn't find the activation email in the logs**, because the app hides email addresses in logs by design. | The script uses the newest activation link instead. Log privacy stays as it is. |
| 15 | **Your C: drive is almost full** (about 2 GB free now). Each large test database grows Docker's virtual disk, even after the database is deleted. | The performance script deletes its database automatically, and I kept test runs to a minimum. **Suggestion:** free some space soon (for example Docker Desktop's clean-up, or moving Docker's disk off C:). I didn't delete anything outside this project. |

## Not finished or not verified

- **No real PYQ file has been imported yet**, only generated test data and the spec's example. Please share a real sample file (even 50 questions). It will show whether the error messages are clear enough for the content team.
- **Students can't see paid papers yet.** That needs the purchase system (Phase 3). Staff can see everything.
- **PDF import** is Phase 2b. So is uploading question images: the table exists, uploads don't yet.
- **Practice tests built from PYQs** (`/pyq/practice`) come with the test engine (Phase 4).
- New subjects or topics created by an import appear in the public syllabus within 10 minutes, not instantly.
- Very large imports (thousands of records) and the reading rate limit (120 requests per minute) haven't been load-tested.
- GitHub CI results still can't be seen from here (private repository). Please check the Actions tab for `phase/2a-question-bank`.
