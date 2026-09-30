# Phase 6.1 summary — embeddings, retrieval and the evaluation harness

Branch `phase/6-ai-rag` · 2026-09-30 · plan: [`../PHASE_6_PLAN.md`](../PHASE_6_PLAN.md) · technical details in [`PHASE_6_1_REPORT.md`](PHASE_6_1_REPORT.md).

**Nothing is generated yet** (that is 6.2). This slice makes every question in the bank searchable by meaning, and measures how well that works on real Hindi PYQs with real Bedrock.

## What was done

- **Every question is now searchable by meaning.** Each language version of a question becomes one vector (Titan V2, 1024 numbers). The text that is embedded names the exam, subject, topic, year, difficulty and pattern, then the question and its options. **The correct answer is never part of it**, so "similar" means "about the same thing", not "has the same answer".
- **Searches cannot cross exams.** The search function requires an exam, so a student of one exam can never be shown another exam's questions by accident. Students see only published questions; staff tools and the duplicate check can also see questions waiting in review.
- **Keeping the index up to date is automatic and cheap.** Publishing, retiring, moving or editing a question queues a "re-index these" event. A background sweep every 10 minutes catches anything that missed the event. If a question's text did not change, nothing is sent to Bedrock; only its filters are refreshed. Drafts, rejected and retired questions are never searchable.
- **A backfill command.** `python -m app.cli reindex-embeddings [--exam-slug ...] [--dry-run] [--force]`. It can be stopped and re-run safely; the second run did nothing and cost nothing.
- **An evaluation harness.** `scripts/eval_retrieval.py` runs 35 labelled queries (exact, reworded, English-to-Hindi, whole-topic, pattern, rare-term, filtered, and unrelated) against the real index and reports Recall, hit rate, MRR, nDCG, precision, how closely the fast index matches exact search, and search speed.
- **Two decisions the plan left to measurement are now made (see results below):** keep Titan V2 (no need for Cohere), and do not add keyword (BM25) search or a reranker yet.

## Results on real data (50 real BSSC Hindi PYQs, real Titan V2, 32 scored queries)

| Slice | Queries | Recall@1 | Recall@5 | Recall@10 | MRR |
|---|---|---|---|---|---|
| Overall | 32 | 0.82 | 0.99 | 1.00 | 0.98 |
| Exact question text | 5 | 1.00 | 1.00 | 1.00 | 1.00 |
| Reworded in Hindi | 8 | 0.81 | 1.00 | 1.00 | 0.94 |
| English query, Hindi questions | 5 | 0.90 | 1.00 | 1.00 | 1.00 |
| Whole topic (several right answers) | 5 | 0.37 | 0.93 | 1.00 | 1.00 |
| Pattern (match-the-following etc.) | 3 | 1.00 | 1.00 | 1.00 | 1.00 |
| Rare name / term only (e.g. "तोलकप्पियम") | 5 | 1.00 | 1.00 | 1.00 | 1.00 |
| Filtered to one topic | 1 | 0.25 | 1.00 | 1.00 | 1.00 |

- **Unrelated queries** (cricket, cake, Python) scored 0.04 to 0.11 similarity at best, while the weakest genuine query scored 0.25: a clear gap to use later when calibrating "is this even relevant" thresholds (not calibrated yet).
- **Decision gates from the plan:** English-to-Hindi Recall@10 is 1.0 (gate was to switch to Cohere if low) and rare-term Recall@5 is 1.0 (gate was to add BM25 if below 0.95). Both pass, so neither is added.
- The one query where a relevant question fell outside the top 5 was "जैन धर्म और उसके तीर्थंकर", missing the question about where Mahavira was born. That label is arguably generous.
- **Cost of indexing 119 questions:** about 38,500 characters, roughly 15 seconds, well under a cent.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **Automatic index updates would have needed changes in many places** (import, edit, publish, retire, reports, PDF import). | Emit the event from the main staff write paths (edit, status change, bulk status) and add a periodic sweep that finds stale rows by timestamp and text hash. Anything that forgets the event is repaired within 10 minutes. |
| 2 | **Pending AI drafts must be visible to the duplicate check, but never to students.** | Index published and in-review questions, with two flags: `is_active` (searchable by staff tools) and `is_published` (visible to students). Students' searches default to published only. |
| 3 | **The dev database is full of test leftovers** (duplicate PDF imports, e2e test rows), which would unfairly lower the scores. | The harness narrows the search to the golden set's own question-id prefix. |
| 4 | **Running the eval script failed to find the `app` package.** | Run it with `PYTHONPATH=.` (documented in the script). |
| 5 | **The migration generator omitted the vector library import and the "last updated" trigger.** | Added both by hand; apply, undo, re-apply and `alembic check` all pass. |
| 6 | **A test expected a perfect 1.0 match** for a query identical to the question, but the embedded text also contains metadata and options, so real similarity is lower. | Fixed the test's assumption; ranking is what matters and is still asserted. |
| 7 | **Another test forbade the word "correct" in the embedded text,** but the pattern name `single_correct_mcq` contains it. | Test now checks for "answer", which is the real concern. |
| 8 | **Lint complaints in the eval script** (blocking file calls inside async code, a loop variable captured in a closure). | Moved file I/O to a thread and bound the variable explicitly. |
| 9 | **The worker test expected a plain error when an embedding fails,** but Celery turns it into a scheduled retry. | The test now asserts the retry, which is the behaviour we want. |
| 10 | **An unbounded backfill loop was possible** when one question can never be embedded (it would be "stale" forever). | The backfill remembers what it already attempted in a run and moves on; covered by a test with a timeout. |

## Not finished or not verified

- **Small corpus.** 50 questions and 32 queries give useful direction, not tight confidence. Recall@10 over 50 documents is an easy target. Re-run when all 291 PYQs are imported.
- **The fast index (HNSW) was not exercised by the real data.** At 119 rows the database simply scans. The index path and strict-filter behaviour are tested on a forced-index scenario with 150 synthetic rows, not at realistic scale. Real ANN recall and speed numbers need a larger corpus.
- **Search speed numbers (about 51 ms median) are mostly connection overhead** on this Windows/Docker setup, not vector math.
- **Answer keys were not used and are not verified.** That is fine for retrieval, but the book's key has known errors, so 6.2's answer checks need reviewed keys.
- **No student-facing search endpoint yet.** Retrieval is a service function; endpoints come with 6.3.
- Query embeddings are cached for 24 hours in Redis; there is no invalidation beyond the model/dimension in the key.
