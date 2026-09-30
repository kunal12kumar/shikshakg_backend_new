# Phase 6.1 report — embeddings, retrieval, evaluation (technical)

Branch `phase/6-ai-rag` · 2026-09-30 · migration `2c3a586f8109` (down: `27527ff5efff`).

## Schema

`question_embeddings`: `id`, `question_id` (FK CASCADE), `language`, `model`, `model_version` (= embedding-text format version, `t1`), `dimensions` (CHECK = 1024), `embedding vector(1024)`, `text_hash bytea(32)`, denormalised `exam_id`, `exam_stage_id`, `subject_id`, `topic_id`, `subtopic_id`, `source_type`, `difficulty`, `is_active`, `is_published`, timestamps (+ `updated_at` trigger added by hand).
Constraints and indexes: UNIQUE `(question_id, language, model, model_version)`; HNSW `vector_cosine_ops` `(m=16, ef_construction=64)`; btree `(exam_id, language, topic_id) WHERE is_active`. Dependency added: `pgvector` (Python adapter); the extension (0.8.6) was already created in the foundation migration. Verified: upgrade, downgrade, upgrade, `alembic check`.

## Embedding text (`embedding_text.py`)

Deterministic block: Exam, Stage, Year, Subject, Topic, Subtopic, Difficulty, Question Type, Pattern, Language (each omitted when absent), then `Question:`, stem, `Options:`, `K. text` sorted by key. There is no answer field on `EmbeddingFields`, so exclusion is structural. `EMBEDDING_TEXT_VERSION = "t1"`; changing the format means bumping it, which re-embeds under a new `model_version` and leaves old rows.

## Indexer (`indexing.py`)

Three phases per batch: plan in a short transaction (load questions, names, translations, existing hashes; deactivate non-indexable), embed with no transaction open (asyncio gate `BEDROCK_MAX_CONCURRENCY` plus the Redis semaphore inside `EmbeddingService`), upsert in a short transaction (`ON CONFLICT … DO UPDATE`). Unchanged text hash → filter-only UPDATE, no Bedrock call. Per-translation failures are collected in the report, not raised. `find_stale` (missing row, `greatest(translation.updated_at, question.updated_at) > embedding.updated_at`, inactive/ published-flag mismatch, or deactivation needed) drives the sweep and backfill; `reindex` remembers attempted ids so a permanently failing row cannot loop. Indexed statuses: `published`, `in_review`.

## Retrieval (`retrieval.py`)

`retrieve_similar(session, *, exam_id, query_vector, model_id, k, language?, source_types?, topic_id?, subject_id?, published_only=True, allow_ids?, exclude_ids?, exact=False, ef_search=100)`. `SET LOCAL hnsw.ef_search` and `hnsw.iterative_scan = relaxed_order`. `exact=True` orders by `abs(distance)`, which cannot use the index, giving the recall oracle. Over-fetches `3k` rows and keeps each question's best translation. Similarity = 1 − cosine distance.

## Events and workers

`ai.questions_changed` (payload `question_ids`, chunked at 200) is staged in the same transaction as the change by `QuestionAdminService.update_question`, `change_status` and `bulk_status`; routed to the `ai` queue. Tasks: `ai.handle_questions_changed` (raises on any failed embedding so Celery retries with backoff; unchanged rows cost nothing) and `ai.sweep_embeddings` (beat, every 600 s, batch `EMBEDDING_SWEEP_BATCH`). CLI: `reindex-embeddings [--exam-slug] [--force] [--limit] [--dry-run]`. New settings: `EMBEDDING_CACHE_TTL_SECONDS` (86400), `EMBEDDING_SWEEP_BATCH` (200).

## Evaluation (`scripts/eval_retrieval.py`, `evals/retrieval_golden.json`, `app/modules/ai/eval_metrics.py`)

Golden set: 35 cases over `bihar2026_history_a_001..050` (kinds: exact 5, paraphrase 8, cross_lingual 5, topic 5, pattern 3, exact_term 5, filtered 1, irrelevant 3). Labels were written by reading each question; they do not depend on the printed answer key. The corpus is restricted by external-id prefix. Metrics: Recall@1/5/10, HitRate, MRR, nDCG@10, Precision@5, ANN-vs-exact overlap@10, ANN latency p50/p95/p99 (5 timed reps per query). Irrelevant queries are reported separately. Baseline report: `evals/reports/retrieval_20260930_181447.json`.

Live run, 2026-09-30 (Titan V2, 1024-d, 50-question corpus, dev Postgres in Docker):

| | R@1 | R@5 | R@10 | MRR | nDCG@10 | ANN overlap |
|---|---|---|---|---|---|---|
| overall (32) | 0.816 | 0.990 | 1.000 | 0.984 | 0.986 | 1.000 |

ANN latency ms p50/p95/p99 = 51.2 / 56.1 / 57.9 (n=175). Irrelevant top-1 similarity 0.035–0.113 vs weakest relevant top-1 0.247. Topic filter respected on the filtered case. The prototype's anchor (R@5 ≈ 1.0, MRR ≈ 0.91 on 291 questions) is consistent.

Plan §1.1 gates: cross-lingual R@10 = 1.0 → keep Titan V2, Cohere fallback not needed; exact-term R@5 = 1.0 → no BM25/RRF; MRR 0.98 → no reranker.

## Tests

35 new in 6.1 (578 total passing before the task tests; 582 with them, 1 skipped): text format and metrics (unit); indexing idempotency, force, edit, filter-only change, lifecycle, failure isolation, stale detection and backfill, non-looping backfill, dimension guard, embedding cache; retrieval exam scoping (two exams), published-only vs staff view, ranking and one-hit-per-question, language/topic/allow/exclude filters, forced-HNSW strict-filter top-k vs exact (150 synthetic rows), index definition; outbox emission on status change and routing; worker tasks (consume, redelivery, missing event, retry on failure, sweep). Gates: ruff, format, mypy (146 app files), import-linter, alembic check.

## Not verified / remaining risks

- Corpus of 50, 32 scored queries: wide uncertainty; recall@10 on 50 documents is lenient. Re-run at 291 and on a synthetic large corpus before trusting ANN numbers (recall vs exact, p95/p99, build time, memory).
- ANN overlap of 1.0 is trivially true at this size (the planner scans). The HNSW path is only covered by a forced-index test on synthetic vectors.
- Latency numbers include Docker-on-Windows connection overhead; not representative of production.
- `in_review` questions are embedded; if a policy later forbids sending unreviewed text to Bedrock, restrict `INDEXABLE_STATUSES`.
- Taxonomy renames (exam/topic names) do not touch question timestamps, so their effect on the embedded text is only picked up by `--force` or an edit.
- Query-side text is the raw query, not the metadata-wrapped document format; measured good enough here, but unexamined for very short queries beyond the rare-term slice.
