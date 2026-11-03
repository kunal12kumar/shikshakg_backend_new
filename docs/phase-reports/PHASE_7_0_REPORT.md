# Phase 7.0 report — analytics foundations and the mistake book

Branch `phase/7-analytics` · 2026-10-01 · plan: [`docs/PHASE_7_PLAN.md`](../PHASE_7_PLAN.md) · migration `745d3ee7ec82`.

## What was built

- **`app/modules/analytics/`** (new module, may import assessments/questions/catalog; import-linter unchanged and green).
- **Table `mistake_book`** (PK user, question; `status` open/resolved with a consistency check, `wrong_count`, `correct_streak`, `step`, `first/last_wrong_at`, `next_review_at`, `resolved_at`, `last_attempt_id`, `algorithm_version`, `updated_at` trigger). Index `(user_id, exam_id, status, next_review_at)` serves the listing and later "due" queries; `topic_id` index for topic joins. Migration round-trips (downgrade/upgrade) and `alembic check` is clean.
- **`mistakes.fold_history`** (pure): a wrong answer opens or reopens an entry and restarts the ladder; a correct answer to an open entry climbs one rung and extends the streak; reaching the resolve streak resolves it; a correct answer to a resolved or unknown question changes nothing. Revision is due at the start of the IST calendar day `ladder[step]` days later.
- **`mistakes.apply_attempt`**: reads the user's graded answers (skipped ones excluded) to the questions in this attempt across all their closed attempts in submission order, folds, upserts. It never increments in place, so a duplicate, replayed or out-of-order call gives the same state.
- **Consumer** `assessments.handle_attempt_submitted` is no longer a receipt-only stub: it loads the event, claims it (`analytics.attempt_submitted`), applies the attempt and marks `analytics_status = done`, in one transaction. A redelivery returns `duplicate`.
- **`GET /api/v1/analytics/mistakes?exam_slug=&status=&due_only=&limit=`**: counts (open, due, resolved) plus up to 100 items, open and soonest-due first. 60/min per user, `Cache-Control: private, no-store`. 404 `exam_not_found`.
- Settings: `ANALYTICS_REVISION_LADDER_DAYS` ("1,3,7,21", validated ascending) and `ANALYTICS_RESOLVE_STREAK` (3).

## Tests (13 new, 1 changed)

Unit (`test_mistake_fold.py`, 8): no entry without a wrong answer; wrong opens and is due next IST midnight; IST midnight maths at 01:30 and 06:00 IST; ladder climb and resolution; wrong answer reopens a resolved entry and keeps `first_wrong_at`; correct after resolution is a no-op; ladder stops at its last rung; double fold is identical. Integration: consumer end to end (wrong answer enters, skipped and correct do not, `analytics_status` done, second attempt advances step); **replay** (three attempts, table emptied, rebuilt newest-event-first, byte-identical to the live result; concurrency-test #12); API (401, unknown exam, empty book, only the caller's rows, due and status filters). The old consumer test now expects `applied`.

## Not verified / remaining risks

- IST is used for "the user's day"; there is no per-user timezone field yet.
- The list has a `limit` but no cursor; a student with thousands of mistakes sees the top 100. A keyset cursor arrives with "practice my mistakes" in 7.3.
- The ladder and resolve streak are placeholders.
- A question edited after a student answered it keeps their old grading (answers are graded at submit). Retired questions stay in the book.
- Only attempts submitted after this release are folded in; there is no backfill command for older attempts (nothing exists in production yet).
- No load test or EXPLAIN on `mistake_book`.

Full suite: 748 passed, 1 skipped (tesseract not installed) in 1457 s.
