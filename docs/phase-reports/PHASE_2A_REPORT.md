# Phase 2a — Question bank & PYQ (JSON): implementation report

| | |
|---|---|
| **Date** | 2026-09-29 |
| **Branch** | `phase/2a-question-bank` (built on `phase/1-identity-catalog`) |
| **Scope** | Plan §16 Phase 2a: questions + translations + media + papers, JSON import (spec §16 format; bilingual merge; idempotent, resumable, per-record report), review queue, publish/retire, question reports, PYQ retrieval by paper/subject/topic/year (keyset), student-safe DTOs, 200k-question EXPLAIN |
| **Status** | Done and verified locally (tests, 210k-question EXPLAIN run, Docker end-to-end through the real worker). Exit criteria met, see below. CI still not observed (private repo). |

## Exit criteria (plan §16)

| Criterion | Evidence |
|---|---|
| Import the same file twice → no duplicates | `test_importing_the_same_file_twice_changes_nothing`: second run reports 10/10 `unchanged`; question ids, versions and `updated_at` identical. Re-checked on the Docker stack (6 unchanged, 0 created). |
| EXPLAIN plans recorded for all PYQ queries | [`phase-2a-explain.md`](phase-2a-explain.md): 12 queries on 210,000 questions / 336,152 translations; every one uses its intended index; all ≤ 0.7 ms (warm cache, laptop). |
| Answer-leak test green | `test_practice_view_never_contains_answers_or_explanations`: four practice responses (both endpoints, staff and student, both languages) are walked at every depth for `correct_options`/`explanation`/`answer`; plus a structural check that the practice classes have no such fields. |

## What was built

### API (24 new routes; 65 under `/api/v1`)

| Area | Endpoints | Access |
|---|---|---|
| PYQ papers | `GET /exams/{slug}/pyq/papers?stage=&year=&cursor=`, `GET /exams/{slug}/pyq/papers/{paper_code}` | public, `Cache-Control: public, max-age=60` |
| PYQ questions | `GET /exams/{slug}/pyq/papers/{paper_code}/questions?view=&lang=&cursor=`, `GET /exams/{slug}/pyq/questions?subject=&topic=&subtopic=&year=&view=&lang=&cursor=` | signed in + `pyq_access` (D10), 120/min per user |
| Reports | `POST /questions/{id}/report` | signed in, 20/hour per user |
| Imports | `POST /admin/question-imports` (raw JSON body, `?filename=&publish=&create_missing_taxonomy=`), `GET /admin/question-imports`, `GET …/{id}`, `GET …/{id}/items?status=`, `POST …/{id}/resume` | staff, audited |
| Papers | `GET/POST /admin/papers`, `GET/PATCH /admin/papers/{code}`, `POST …/publish`, `POST …/unpublish` | staff, audited |
| Questions | `GET/POST /admin/questions` (`?status=in_review` is the review queue), `GET/PATCH /admin/questions/{id}`, `POST …/{id}/status`, `POST /admin/questions/bulk-status` | staff, audited |
| Reports (admin) | `GET /admin/question-reports?status=`, `POST /admin/question-reports/{id}/resolve` | staff, audited |

### Module layout (`app/modules/questions/`)

`models.py` (7 tables) · `validation.py` (pure rules shared by importer and editor) · `imports.py` (upload staging, leased resumable runner) · `queries.py` (PYQ query builders, also used by the EXPLAIN script) · `service.py` (student reads, reports) · `admin.py` (staff tools) · `access.py` (interim policy, D10) · `schemas.py` · `router.py`. Worker: `app/workers/tasks/questions.py` (`questions.handle_import_requested`, `questions.process_import`, `questions.sweep_imports` every 5 min).

## Database (migration `0003`, 7 tables)

- **`exam_papers`**: one real paper (shift). `paper_code` unique, upper-case format check. Composite FK `(exam_stage_id, exam_id) → exam_stages(id, exam_id)`: a paper's stage always belongs to its exam.
- **`questions`**: language-neutral identity, classification and answer key (`correct_options varchar(1)[]`). Invariants enforced by PostgreSQL itself (each has a direct-SQL test):
  - composite FKs: stage ∈ exam, topic ∈ subject, subtopic ∈ topic;
  - `(paper_id, exam_id, exam_stage_id, year) → exam_papers … ON UPDATE CASCADE`: a PYQ's denormalised exam/stage/year can never drift from its paper (changing a paper's year cascades; tested);
  - checks: PYQ fields present, only PYQs have a paper, published ⇒ topic + `published_at`, subtopic ⇒ topic, answer keys ⊆ A–H and non-empty, single-correct ⇒ exactly one key, enums for status/source/difficulty/pattern/question type;
  - `uq(paper_id, question_number)`, `uq(external_id)`.
- **`question_translations`**: PK `(question_id, language)`, CASCADE from questions; `content_hash` (sha256 of NFKC/case-folded/space-collapsed stem + options) indexed but **not unique** (the same PYQ legitimately recurs across years).
- **`question_media`** (table only; uploads come with 2b), **`question_reports`** (`uq(question_id, user_id)`; `resolved_at` iff closed), **`question_import_jobs`** (lease columns; partial unique index on the file hash while pending/processing), **`question_import_items`** (PK `(job, record_index)`, raw payload, outcome, error iff failed, warnings).
- Catalog gained `uq(exam_stages.id, exam_id)` and `uq(subtopics.id, topic_id)` as composite-FK targets (created first in the migration).
- Indexes, each tied to a named query in `queries.py`/`admin.py`: `ix_questions_pyq_exam_topic`, `…_subject`, `…_year` (partial: published PYQs; walked backwards for `year DESC, id DESC` keyset pages), `ix_questions_exam_id_id` (admin list), `ix_questions_review_queue` (partial), `ix_exam_papers_exam_id_year_id`, `ix_question_translations_content_hash`, `ix_question_reports_open` (partial), `ix_question_import_items_question_id`, `ix_question_import_jobs_unfinished` (partial, sweeper).
- `updated_at` triggers on the 5 new tables, plus a new test that **every** table with `updated_at` has its trigger.
- Upgrade from empty, `alembic check` (no drift) and downgrade/upgrade round-trip verified.
- **Platform fix:** the JSONB type map now stores Python `None` as SQL `NULL` (`none_as_null=True`). Before, `None` became the JSON value `null`, which silently affected Phase 1's audit-log `before`/`after` columns too (no functional impact, but `IS NULL` was wrong). The raw import payload keeps JSON `null` so a `null` record in a file is reported, not rejected at upload.

## Import design

1. **Upload** (`POST /admin/question-imports`, raw `application/json`, streamed with a 25 MB cap and 413 on overflow, ≤ 20,000 records): shape-checked only (array or `{"questions": [...]}`), then the job, one `pending` item per record, an audit row and an outbox event commit in **one transaction**. A double-clicked upload of the same file returns the running job (`deduplicated: true`), enforced by the partial unique index, not a pre-check.
2. **Run** (ingest queue): the job is **leased** with a conditional UPDATE (`pending`, or `processing` with an expired lease) and a fresh `lease_token`. Batches of 200 pending items, one transaction each, each record in its own SAVEPOINT so one bad record never sinks the batch. Every batch first re-asserts the lease (`WHERE lease_token = mine`), so a run that lost its lease stops instead of racing its successor. A run stops at its time budget (240 s, below the Celery soft limit) and re-queues itself; a crash releases the lease; the sweeper re-queues lost or abandoned jobs.
3. **Per record**: validate and normalise (`_` → `-` in ids, NFC text, answer forms `D`/`a,c`/`["B"]`, contiguous option keys A…), resolve exam/stage/subject/topic/subtopic (optionally creating missing taxonomy), get-or-create the paper (`ON CONFLICT DO NOTHING` + re-read), find the question by `(paper, number)` for PYQs or `question_id` otherwise (`FOR UPDATE`), then insert or compare:
   - identical → `unchanged` (no write, no version bump);
   - the other language of the same question → translation added (`updated`); the answer key, classification and option keys must agree, otherwise `answer_key_mismatch` / `metadata_mismatch` / `option_keys_mismatch`;
   - a later file correcting a draft/in-review question → `updated` (version + 1);
   - any change to a **published** question → `published_question_changed` (use the editor); adding a missing language is allowed;
   - `possible_duplicate` warning when the same content hash exists on another question of the exam.
4. **Report**: `GET …/items?status=failed` lists each failing record with a stable error code, message and details; warnings (`language_script_mismatch`, `question_type_unknown`, `paper_date_mismatch`, `left_in_review_unclassified`, `possible_duplicate`, `external_id_in_use`) are kept on every item.

## Concurrency (each proven by an integration test on real PostgreSQL)

| Operation | Failure mode | Mechanism | Test |
|---|---|---|---|
| Upload | double click | partial unique index on file hash while running | two parallel uploads → one job, one event |
| Import runs | two workers on one job, crashed worker | lease via conditional UPDATE + token re-check per batch; lease release on error; sweeper | live lease → `skipped`; expired lease → claimed and completed; finished → `skipped` |
| Import of overlapping files | same questions created twice; **deadlock** | `ON CONFLICT DO NOTHING` + re-read; `FOR UPDATE` on the question; **records processed in a global key order within each batch**; batch transaction retried on deadlock/serialization failure (Phase 0 `retry_on_transient`) | 3 files (same 40 records, 3 orders) imported concurrently → 20 questions, 40 translations, 1 paper, 0 failures (stable over repeated runs) |
| Resume | repeated or skipped records | items are the unit of progress; only `pending` items are processed, keyset over `record_index` | budget exhausted after batch 1 → `partial`; second run finishes; 5 questions, `runs = 2` |
| Question edit | two editors | optimistic concurrency: `expected_version` checked under `FOR UPDATE` | two parallel PATCHes with the same version → one 200, one 409 `stale_version` |
| Status change | race with edit | transition + publishability (`topic_id`, a translation exists) checked in the same UPDATE statement | transition matrix tests |
| Reports | 12 simultaneous reporters | `uq(question_id, user_id)` + `ON CONFLICT DO NOTHING`; the report-count UPDATE serialises reporters on the question row, so the open-report count is exact; pull-back is a conditional UPDATE | 12 parallel reports → count 12, `in_review`, exactly one audit row |

## Security

- Route-coverage guard extended: the two public paper routes are declared; every other new route requires a user; every `/admin` route requires a staff role.
- **Answer leak**: practice items are built from classes that have no answer or explanation fields (`QuestionPracticeOut`, `PracticeTranslationOut`), and the leak test checks responses at every depth.
- Access (D10): non-staff get free-preview papers only; a locked paper is 403 `entitlement_required` with `{exam_slug, paper_code}`. Exams are derived from the URL slug and papers are looked up within that exam (a paper code of another exam is 404).
- Imports: staff only, size-capped before buffering, content type enforced, records validated one by one, never `eval`/free text into SQL; media type allowlist on `question_media`.
- Reports are rate-limited per user; auto pull-back is reversible (D11).
- Every staff write is audited in the same transaction (bulk status writes one row per question).

## Performance

- 210k-question EXPLAIN run: see [`phase-2a-explain.md`](phase-2a-explain.md). Topic, subject, year and exam-wide lists use a **backward index scan that stops after `limit + 1` rows** (no sort of the whole match set); deep keyset pages cost the same as page 1; the free-preview path finds the exam's free papers via `ix_exam_papers_exam_id_year_id`.
- Found and fixed while measuring: the free-preview path seq-scanned all papers. The first fix (a redundant `exam_papers.exam_id` predicate on every path) made the planner multiply two correlated selectivities, underestimate rows ~30× and switch the common paths to read-all-then-sort. The predicate is now applied only on the free-preview path; all paths re-measured.
- Import throughput (Docker, 7 records incl. the worker round trip): upload → completed in 1.2 s. A large-file throughput test was not run (see risks).

## Operations

- New settings (with defaults, documented in `.env.example`): `QUESTION_IMPORT_MAX_BYTES`, `QUESTION_IMPORT_MAX_RECORDS`, `QUESTION_IMPORT_BATCH_SIZE`, `QUESTION_IMPORT_LEASE_SECONDS`, `QUESTION_IMPORT_TIME_BUDGET_SECONDS`, `QUESTION_REPORT_REVIEW_THRESHOLD`.
- Celery: `questions.*` → `ingest` queue (the compose worker already consumes it); the sweeper runs on `default` every 5 minutes via beat.
- `python -m uv run python -m scripts.explain_pyq_queries [--keep]` re-creates the EXPLAIN report (throwaway `shikshag_perf` database, dropped afterwards).
- **Docker end-to-end** (rebuilt image, real API on :8020, real worker): create-admin → activation email from the worker → set password → upload 7 records (`publish=true`) → job `completed` in 1.2 s (3 created, 3 translations merged, 1 `unknown_exam`) → publish paper → public list shows it → study view has answers and both languages → practice view has none → re-upload: 6 unchanged, 1 failed, no duplicates.

## Testing

Unit tests for every validation rule (including Hypothesis properties for the content hash); integration tests for import (21), PYQ reads and reports (10), admin tools and DB invariants (28), the worker/sweeper tasks and the trigger audit. **Full suite: 312 passed** (212 before this phase, 100 new). Gates: ruff + format, mypy strict (79 files), import-linter 4/4, `alembic check` (head `0003`), pip-audit clean, staged-diff secret scan clean.

## Deviations from the plan

- **Upload transport:** raw JSON request body (≤ 25 MB) staged into `question_import_items`, instead of an S3 `file_key`. It removes an S3 dependency from 2a and makes resuming trivial; S3 presigned uploads arrive with PDFs in 2b.
- **Reports** pull a question back into review instead of auto-retiring it (D11).
- **Deferred columns/tables:** `questions.ai_generation_run_id` + the AI-provenance check (Phase 6, with its table; the importer rejects `AI_GENERATED`), `question_reports.attempt_id` (Phase 4), `question_stats` (Phase 7).
- **Question type** is a fixed, DB-checked list; unknown values in import files become `other` with a warning instead of failing the record.
- `POST /exams/{slug}/pyq/practice` (user PYQ practice tests) moves to Phase 4 with tests/attempts.

## Remaining risks / not verified

- **No real PYQ file has been imported yet**, only synthetic records and the spec example. The first real file will show whether the error codes and warnings are enough for the content team.
- The spec's own example labels English text as Hindi (`language: "hi"`); such records import with a `language_script_mismatch` warning. If real files do this at scale, the language must be fixed at the source.
- Access is interim (D10) until Phase 3 entitlements; paying users can't see paid papers yet (staff can).
- Taxonomy created by an import reaches the public syllabus cache within its TTL (10 min), because the worker doesn't invalidate the catalog cache.
- No embeddings yet (Phase 6): question changes don't emit events for re-embedding.
- Large imports (20k records) and the 120/min PYQ rate limit are untested under load; EXPLAIN times are from a laptop.
- CI not observed (private repo, no `gh`).
