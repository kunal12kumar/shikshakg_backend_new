# Phase 20b report — quiz from notes or a PDF

Branch `phase/20b-quiz-from-notes`, base `phase/20a-ai-tutor` · 2026-10-04 · plain-language version: [`PHASE_20B_SUMMARY.md`](PHASE_20B_SUMMARY.md). One migration (`c6e9f1a3b485`, three check constraints), new files `modules/ai/{fromsource,sourcequiz,sourcetext}.py`, `platform/scan.py`, prompt `source_quiz/v2.md` (v1 is the tag format that the real model mangled, kept as history), `scripts/eval_source_quiz.py`.

## Schema

No new tables. Check constraints each gain one value, dropped and re-added `NOT VALID` then validated: `questions.source_type` + `USER_NOTES`, `tests.test_type` + `AI_FROM_SOURCE`, `ai_generation_runs.mode` + `source`. Downgrade raises if any row uses a new value.

## Request (`FromSourceService`)

- `POST /ai/practice-tests/from-source` (JSON `SourceTextIn`, extra fields refused) and `POST /ai/practice-tests/from-source/pdf?exam_slug&count&difficulty` (raw body, `application/pdf`, size capped while streaming by `read_limited_body`). `Idempotency-Key` required; rate limit 4 a minute per student (`ai.source`).
- Text: cleaned (`clean_text`: NFC, control and bidi characters removed, fence tags `notes|context|conversation|student_message` stripped, whitespace collapsed), at least `SOURCE_TEXT_MIN_CHARS` letters (200), at most `SOURCE_TEXT_MAX_CHARS` (20,000; longer is `text_too_long`, not clipped).
- PDF: `check_pdf_upload` before anything opens it: `%PDF-` magic, then the active-content screen (`/JavaScript`, `/JS`, `/Launch`, `/EmbeddedFile(s)`, `/RichMedia`, `/XFA`, after decoding `#xx` name escapes), then ClamAV INSTREAM when `CLAMAV_HOST` is set. `UPLOAD_SCAN_REQUIRED` with no scanner or an unreachable one is `scan_unavailable` (fail closed). Then page count by pdfium (`SOURCE_PDF_MAX_PAGES`, 30), size (`SOURCE_PDF_MAX_BYTES`, 10 MB).
- One transaction: exam, policy (`count <= max_questions_per_request`), a subject (the exam's first syllabus subject by name, any subject as fallback), quota debit under `{user}:{key}` (same `charges_for` as practice), the source stored in object storage (`source-uploads/{run}.txt|pdf`), a `tests` row (`AI_FROM_SOURCE`, `generating`), an `ai_generation_runs` row (`mode=source`, scope holds ids, language, difficulty, the storage key; the notes themselves are not in the row), and the outbox event `ai.source_requested`. A failure after the file was stored deletes it. Replays are answered before anything is stored; a concurrent identical request resolves on the unique key.

## Job (`run_source_job`)

Claim with a conditional update (pending, or running past a 900 s lease). Then outside any transaction: read the blob, extract PDF text in a thread (pdfium text layer only, `SourceTextError` codes `invalid_pdf`, `too_many_pages`, `no_text_layer`), `usable_text` (clips to 20,000 characters at a sentence), then up to 4 model rounds of at most 8 questions each (`LLM_MODEL_GENERATE`, temperature 0.3, `max_tokens = min(4096, 400 * need + 200)`, stopping early at `max_job_output_tokens`), each followed by `check_batch`. Persist in one transaction: options shuffled with the run's own RNG and the key remapped, `Question(USER_NOTES, draft, topic NULL, created_by)` plus a translation in the student's language whose explanation ends with the quoted evidence, a section, the test questions, the test set `ready`. `succeeded` when the count was met, else `partial`; nothing usable fails the job with `no_questions_generated` (or `model_unavailable` when the last rounds were provider errors) and refunds the quota. The blob is deleted in every ending. Tokens, calls, models, prompt version and estimated cost are written to the run. `ai.sweep_practice_jobs` also re-dispatches stale source jobs (`ai.process_source_job`).

## The checks (`sourcequiz.validate_draft`)

Answer is A to D; question 3 to 300 characters; options 1 to 120 and four distinct after normalising; no "all/none of the above" or "both X and Y"; explanation at most 600 (may be empty); `unsafe_markup` over every field; evidence at least 15 characters and, after removing ellipses and normalising case, spacing, quote style and Unicode, a substring of the normalised notes; support (the share of the correct option's words found in the evidence) at least 0.6 and strictly greater than every other option's; script matches the language; not a repeat (stem Jaccard at least 0.6, or the same normalised correct option with the same or contained evidence, or the same option with stem Jaccard at least 0.3). Tokens split on whitespace and punctuation, not `\w`, so Devanagari matras stay inside words.

Output format (prompt v2): one field per line (`QUESTION:`, `A:` to `D:`, `ANSWER:`, `EVIDENCE:`, optional `EXPLANATION:`), `---` between questions, tolerant of bold labels, numbering and wrapped lines.

## What the real model did (`scripts/eval_source_quiz.py`, `evals/reports/source_quiz_20261004_081941.json`)

Seven cases, prompt v2, Nova Pro: history (mixed and hard), polity, science (easy), Hindi history, notes with injected instructions and a fake closing fence, notes with two sentences asked for 8 questions. Asked 39, accepted 38; refusals by reason: evidence does not back the key 7, repeats 4, another option as well supported 4, evidence not in the notes 3, refers to other options 1. A person read every accepted question: keys correct against the notes in all cases, no links, nothing about the injected topics. The model obeyed "always A" (all six hostile keys were A in its output) which is why options are shuffled after the checks. Weak points: distractors that make no sense (a king's title as a person), and about one in four hard questions with a premise the notes do not contain. The first run (before the format change and the repeat rule) accepted 28 of 39 and showed the merged-option slip and repeats described in the summary.

## Tests

`tests/unit/test_source_quiz.py`, 19 tests (22 cases with the parametrised ones): parsing and habits, the checks one by one, links and markup in every field, scripts, repeats, Hindi, cleaning, clipping, PDF text, the active-content screen with a hidden name, ClamAV's wire format against a stand-in server (clean, found, error, down), fail-closed. `tests/integration/test_quiz_from_source.py`, 20: the request and stored source, retried and simultaneous identical requests, refusals before any charge, quota, the job end to end with private shuffled questions and an attempt that hides keys, nothing in the bank, another student's access, dropped questions and re-asking, partial, nothing usable (refund, blob deleted), model down (refund), hostile notes, Hindi, the sweep, rate limit, a PDF end to end, a scanned PDF, bad PDFs of every kind, route access, an infected PDF and a required scan. A stand-in model replaces the generator; the stand-in ClamAV is a real TCP server speaking INSTREAM.

## Not in 20b

OCR for scanned PDFs; images, tables and formulas in PDFs; a ClamAV server (compose or infrastructure); a retention rule for the private quizzes; letting a student keep a quiz's questions in their mistake practice (mistake practice reads published questions only, so these are skipped there).

## Full suite

The full suite was still running when this branch was pushed. The new tests and the migration tests passed. The full result will be added in a follow-up commit.
