# Phase 2b — PDF extraction: implementation report

| | |
|---|---|
| **Date** | 2026-09-30 |
| **Branch** | `phase/2b-pdf-extraction` (built on `phase/2a-question-bank`) |
| **Scope** | Plan §16 Phase 2b: upload → OCR/text extraction (ingest worker) → LLM assistance → admin review → import. Plus the owner's three decisions of 2026-09-30: one exam per recruiting body (D12), shared PYQ pools (D13), partial papers without original question numbers (D14). Question images (deferred from 2a) are included. |
| **Status** | Done and verified locally: 358 tests pass (1 skipped), a 217k-question EXPLAIN run, and the owner's real 291-question Hindi book end-to-end through the Docker stack with live Bedrock. CI not observed (private repo). |

## Exit criteria (plan §16)

| Criterion | Evidence |
|---|---|
| A sample paper goes end to end with human approval | The owner's `History of India (in Hindi) 7-39.pdf` (24 question pages): uploaded through the API, extracted by the worker in **7 min 21 s**, reviewed, 99 questions approved and imported into the bank. |
| Nothing auto-publishes | `test_approve_import_and_nothing_is_published`, and in the real run all 99 imported questions are `in_review` (checked in the database; the only `published` rows are yesterday's Phase 2a end-to-end data). |

## The extraction pipeline

A PDF is uploaded as the raw request body (staff only, ≤ 50 MB, ≤ 400 pages), stored, and an outbox event queues it on the **ingest** queue. The worker runs three resumable stages, each committed, under a lease it re-checks every batch (same pattern as the JSON importer):

1. **Layout** — from the PDF's own text layer, or from page OCR when a page has almost no text (scanned). This is the heart of the phase, and the reason extraction is reliable: in these Hindi books the text layer's *Devanagari is garbled* (the font maps इतिहास to "इततहास"), but its **positions, digits, Latin letters and brackets are exact**. So the text layer is used for structure only:
   - columns start where question numbers line up (hanging indent), ignoring numbered table rows further right;
   - lines are grouped by vertical centre, because Devanagari and Latin glyph boxes have different baselines in these fonts;
   - a question runs from its number to the next expected number, **across column and page breaks**;
   - its options are the last complete `(1)…(4)` run before its source, so statements numbered `(1)…` inside a stem are left alone;
   - its source is the bracket matched back from the last `dd.mm.yyyy`, tolerating a shift after the date and an unclosed outer bracket (both occur in the book);
   - answer-key tables (`1. (4)  26. (2) …`) are detected page-wide before the page is split into columns, and a chapter restart after one starts a new section;
   - running headers, rotated margin strips and headings set larger than the body text are dropped.
2. **OCR** — each question's pieces are cropped at 400 dpi and read by **Tesseract with the Hindi model** (in the runtime image). Words are assigned to stem/options/source by position, and text-layer ASCII replaces OCR misreads of digits and Latin (`39` → `319`, `C14`, `(iii)`, `BSSC`).
3. **Ready** — optional AI help (below), source → exam/paper resolution, then per-question issue codes for the reviewer.

**Why OCR is local and the LLM never sees the page image:** the Phase 2b spike gave Nova Pro the rendered page and asked it to transcribe. It returned fluent, confidently wrong Hindi — plausible questions about the Constitution that are not on the page (0 of 14 questions matched). Nova cannot read Devanagari from images, so it is used only on text it is given.

## AI assistance (guarded, optional, never authoritative)

| Use | Model | Guard |
|---|---|---|
| Text fusion: restore the printed text from the OCR reading and the garbled text-layer reading | Nova Pro | A suggestion is kept only if it stays within `max(2, 20%)` edit distance of the OCR text **and** keeps every digit. Changed fields are listed in `corrected_fields` and flagged `text_corrected`. |
| Topic, difficulty, question type, and an independent answer | Nova Lite | The topic must be one of the subject's topics; difficulty and type must be in the platform's lists; the answer is stored as `solver_answer` and **never replaces the book's key**. A disagreement raises `answer_disputed`. |

Measured on the 50 hand-verified questions: fusion took fully-correct questions from **32/50 to 38/50** and the character error rate from 2.11% to **1.92%** (236 of 250 fields exact). A failure of either call is caught, flagged `assist_unavailable`, and extraction continues (`test_ai_failure_never_stops_extraction`).

**The dispute flag earns its keep.** In Phase 2a I found by hand that the book's printed answer key is wrong for Q14, Q29, Q30 and Q33, and doubtful for Q6 and Q31. The independent solver flagged **all six**, inside 17 disputes in the first 50. Across the chapter it disputed 107 of 291 (37%), so it is a review aid, not a verdict: it never blocks approval.

## Database (migration `0004`)

- **`pdf_documents`** (mode, settings, status, lease, stats), **`pdf_pages`** (page image key, kind, layout source), **`pdf_questions`** (section + number, the pieces' boxes, both machine readings, edited text, answers incl. `solver_answer`, resolved exam/paper/topic, `issues`, review state, `external_id`, links to the import job and the resulting question).
- **`pyq_pools`, `pyq_pool_exams`, `pyq_pool_subjects`** (D13) and **`exam_source_aliases`** (printed "BSSC" → catalog exam).
- **`exam_papers.is_partial`** and **`questions.paper_is_partial`** (D14), tied together by extending the composite FK to `(paper_id, exam_id, exam_stage_id, year, paper_is_partial)`; `ON UPDATE CASCADE` carries a change on the paper to its questions, and a new check allows a missing `question_number` **only** for a partial paper. Marking a partial paper complete therefore fails in the database while any of its questions lacks a number (tested).
- `questions.source_reference` records where a question came from (`"book.pdf, Q14"`).
- Hand-reviewed: the autogenerated order was wrong (the old composite FK must be dropped before the unique constraint it references), existing PYQs are backfilled, and the CHECK changes were written by hand. Upgrade from empty, `alembic check` and a downgrade/upgrade round trip all verified.

## Review and import

- Staff list a document's questions in book order, filter by review status or by an issue code, and see the page image beside them (each question carries its boxes in PDF points).
- Editing uses optimistic concurrency (`expected_version`), and an imported question can no longer be edited here — it belongs to the question bank.
- **Blocking issues** (missing stem, options, answer, source, exam or stage) prevent approval; advisory ones (`answer_disputed`, `text_corrected`, `topic_missing`) do not. `approve-all` approves every pending question with no blocking issue, in one statement.
- Import goes through the **Phase 2a JSON importer** with `publish=false`: the same validation, idempotency and per-record report, and the questions land in the bank's review queue. Re-importing is a no-op (`external_id` is `pdf-<file hash>-s<section>-q<number>`).
- `POST …/resolve-sources` re-maps printed sources after an alias is added, without re-running OCR or AI.

## The owner's real book (end to end, live Bedrock)

| | |
|---|---|
| Questions found | **291 of 291**, numbered 1…291 with no gaps |
| Extraction time | 441 s (~1.5 s per question, 24 pages) |
| Text accuracy (Q1–50, against hand-verified text) | **38/50 questions exactly right**, 236/250 fields, CER **1.92%** |
| Answers | 290 of 291 read from the printed key |
| Sources | 28 papers created; 100 questions mapped to BSSC (69) and Bihar Police (31) |
| Import | 99 approved → 99 created, 0 failed, all `in_review` |

The remaining 191 questions are `source_exam_unknown`: seeding only maps "BSSC" and "CSBC", because the book also cites many BPSC recruitments (ASO, LDC, …) that are *not* the BPSC CCE exam, and guessing would put questions under the wrong exam. Adding aliases and calling `resolve-sources` is the intended workflow.

## Performance

Re-measured on 217,500 questions (2,175 papers, 5% partial), all 16 queries using their intended index, every one **under 0.7 ms**: [`phase-2b-explain.md`](phase-2b-explain.md).

Found and fixed while measuring: a pooled subject-wise list first took **10 ms** — an `OR`/`IN` across exams makes PostgreSQL gather every match and sort it, instead of walking one index backwards and stopping at a page. `pyq_questions_query` now runs **one ordered, limited candidate scan per exam in scope**, merges them, cuts to one page, and only then joins papers, subjects and the taxonomy: **0.46 ms**, and the cost now follows the page size rather than the bank size. Single-exam lists cost ~0.1 ms more for the extra subquery layer, which is a fair trade for one query shape.

## Security

- Uploads are staff-only, capped while streaming, content-type checked, and rejected unless they really are PDFs; page and image counts are bounded (decompression bombs refused before decode).
- Stored files are never served from a public path. Staff stream page images through an authenticated route; question images get **short-lived HMAC-signed URLs** (`/api/v1/files/{token}`) whose own key is derived from the app secret. Expired, forged and missing tokens are all 404 (`test_signed_urls_expire_and_resist_tampering`).
- Storage keys are generated by the application and validated (`../`, absolute paths and odd characters refused).
- The practice view still never carries answers or explanations, and now also omits explanation images.
- Every staff write is audited in its transaction, including bulk approvals and alias changes.

## Testing

**358 tests pass and 1 is skipped** (312 passed before this phase; 47 new). The skipped one needs real Tesseract, which CI and the worker image have but this machine does not. Unit tests cover the layout engine on synthetic glyphs (each case taken from the real book), OCR assembly, source parsing, the fusion guard, the assistant's parsing, storage and signed URLs. Integration tests drive whole generated PDFs through the real pipeline (OCR and AI faked, deterministic), plus the worker task, pools, partial papers, aliases and images. One test uses real Tesseract when it is installed (CI and the worker image; skipped otherwise).

## Deviations from the plan

- **Upload transport**: raw body to the API, stored in local object storage (a volume shared by the API and worker), rather than a presigned S3 upload. The `LocalObjectStorage` interface is the S3 adapter's; staging (D8, deferred) is where S3 arrives.
- **Nova does not read page images** (spike); OCR is Tesseract in the runtime image. This also keeps per-page cost near zero.
- `pdf_extraction_pages` from plan §7.2 became `pdf_pages` + `pdf_questions` (a question, not a page, is the unit staff review).

## Remaining risks / not verified

- **Only one book has been extracted.** Another publisher's layout (different column rules, roman numerals, two-column answer keys) may need work; the layout engine is pure and unit-tested, so it is cheap to extend.
- **OCR quality is the limit**, not the structure: 1.92% CER means roughly one wrong character per two questions, so the Hindi text still needs a human read. The reviewer sees both machine readings and the page image.
- The AI dispute flag is noisy (37% on this chapter) and needs a bigger sample before anyone tunes a threshold on it.
- Live Bedrock cost was measured only for this one document; token usage is logged per run (`pdf.assist_usage`) but no budget or rate limit is enforced yet (Phase 6 owns AI quotas).
- Scanned pages are supported and tested with a scripted OCR engine, but no real scanned book has been run.
- `question_media` is populated by staff uploads only; the PDF pipeline does not yet cut diagrams out of pages.
- Load tests and CI results still outstanding (private repo).
