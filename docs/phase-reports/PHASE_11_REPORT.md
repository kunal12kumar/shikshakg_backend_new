# Phase 11 report — Exam events (ADR 002 built)

Branch `phase/11-exam-events` · 2026-10-02 · decision record: [`docs/adr/002-exam-events.md`](../adr/002-exam-events.md).

## Architecture
New module `app/modules/examevents/` (`models.py`, `service.py`, `router.py`), wired in `app/container.py`, `app/main.py`, `app/api/router.py`, `app/model_registry.py`. One table, `exam_events`, migration `de8c2bafcb43` (round-tripped: upgrade, downgrade, upgrade; `alembic check` clean; includes the `set_updated_at` trigger).

## Table
`exam_id` (CASCADE), `kind` (7 values), `title`, `starts_on`/`ends_on` (IST calendar dates), `certainty` (tentative/confirmed/cancelled), `source_url`, `source_checked_at`, `checked_by`, `supersedes_id`, `status` (draft/published/retired), `created_by`, `published_by/at`, staff-only `note`, timestamps. Named checks: kind, certainty, status valid; `ends_on >= starts_on`; https-only `source_url` pattern; status/published_at consistent; publisher paired with published_at. Indexes: partial `(exam_id, starts_on) WHERE status='published'` for the student read; `(status, source_checked_at)` for the staleness list; `supersedes_id`.

## Endpoints
| Endpoint | Who | Notes |
|---|---|---|
| `GET /exams/{slug}/events?from=&kind=&limit=` | signed in | published and not yet ended (`coalesce(ends_on, starts_on) >= from`, default today IST), soonest first, max 100; `Cache-Control: private, max-age=60`; no note/status/author |
| `GET/POST /admin/exams/{slug}/events` | staff | list (filter `status`), create draft |
| `PUT /admin/exam-events/{id}` | staff | drafts only (409 `exam_event_not_draft`) |
| `POST /admin/exam-events/{id}/revise` | staff | published only; one open draft per event (409 `revision_in_progress`) |
| `POST .../publish`, `.../retire` | staff | idempotent; publishing a revision retires its target atomically; retired cannot be published (409 `exam_event_retired`) |
| `POST .../recheck` | staff | published only; sets `source_checked_at`, `checked_by` |
| `GET /admin/exam-events/stale?older_than_days=30&within_days=60` | staff | published, close, long unchecked |

Every staff write is audited (`exam_events.created/updated/revised/published/retired/rechecked`) in the same transaction.

## Concurrency
Each staff action locks the event row (`SELECT … FOR UPDATE`); a revision also locks its target. Verified: 4 simultaneous revisions give one 201 and three 409, one draft row; removing the lock makes that test fail (mutation check). 8 simultaneous publishes give all 200 and one `published` audit row (this test does not by itself prove the lock, since publish is idempotent). Publish racing retire (4 mixed calls) gives all 200 and one current row.

## Security and privacy
Reads need sign-in; writes need Admin or Content editor (students get 403 on every staff route, tested). Links are https only, no credentials, no whitespace, enforced in the API and again by a database check (tested by writing directly to the table). Staff notes never reach students. No personal data is stored or sent.

## Performance
Student read: query count is the same with 1 and 16 events (tested). The read uses the partial index; I did not generate a large synthetic data set or record an EXPLAIN, since the table is expected to hold hundreds of rows per year, not millions. That is an assumption.

## Tests (31 new, `tests/integration/test_exam_events.py`)
Draft invisible and student shape; auth and 403 on all staff routes; ordering, kind filter, ended events hidden, `from`, limit, bad kind; cancelled shown; exam isolation and unknown exam; IST clock boundary (patched clock); edit rules and audit trail; idempotent publish and retire; revision lifecycle and history; revision published after target retired; stale list and recheck; 15 validation cases; database constraints; three race tests; query count.

## Gates
ruff, format, mypy (196 files), import-linter (4 kept), `alembic check`, sketch checker (12 remaining sketches). Full suite: see the closing line.

## Not verified / remaining risks
- No real data, and no process for keeping it checked; staleness is a list, not an alert. Nothing notifies staff.
- Staff can publish their own drafts; no two-person rule.
- The outbox events proposed in the ADR were deliberately not built (no consumer); adding them later is a small change inside the publish/retire transactions.
- Any signed-in student can read any exam's events (public catalogue-style data). Say so if you want it restricted to the student's goal exams.
- `starts_on` is mandatory: an event with only a "month expected" cannot be entered; staff would have to pick a tentative date.

## Open owner decisions
See `PHASE_11_SUMMARY.md`.

Full suite: 1049 passed, 1 skipped (tesseract not installed). Run in two halves (797 + 1 skipped, then 252); 1018 before this phase plus 31 new.
