# Phase 19 report — current affairs

Branch `phase/19-current-affairs`, base `phase/18-staff-operations` · 2026-10-04 · plain-language version: [`PHASE_19_SUMMARY.md`](PHASE_19_SUMMARY.md). One migration (`a4c7d9e1f263`, three tables), one new module (`modules/currentaffairs`).

## Data

- `current_affairs_items`: `importance` smallint (check 1 to 3), `topic_id` FK topics (nullable, RESTRICT), `source_name` up to 80 (non-empty), `source_url` up to 2000 (check `LIKE 'https://%'`), `published_on` date, `status` (draft, in_review, published, retired), `created_by`, `reviewed_by` (SET NULL), `published_at`. Indexes: partial feed index `(published_on DESC, id DESC) WHERE status='published'`, and `(status, id DESC)` for the staff list. `updated_at` trigger.
- `current_affairs_item_exams (item_id, exam_id)`: the exam link, index `(exam_id, item_id)`.
- `current_affairs_translations (item_id, language)`: `en` or `hi`, headline up to 200, summary up to 600.

## Student feed (`GET /current-affairs`)

`CurrentUserDep`, rate limited (60/min), `Cache-Control: private, max-age=60`. Only `status='published'` rows linked to the exam. Keyset on `(published_on, id)`, newest first. Filters: `from` (inclusive, India date), `topic_id`, `importance` (exact). Language: the user's `preferred_language` if the item has it, else `en`. Out: `{id, headline, summary, importance, topic, source_name, source_url, published_on, language}`.

## Staff routes (`/admin/current-affairs`, `StaffDep`)

List (`exam_slug`, `status`), create (201, draft), get, patch (draft or in_review only, else 409 `item_locked`), `POST /{id}/status {status, note}`. Moves: draft to in_review; in_review to published or draft; published to retired; retired to draft; anything else 409 `invalid_transition`. Publish and retire raise `permission_denied` for non-administrators. Publish needs an English translation (409 `english_required`). Bodies refuse unknown fields. Audit: `current_affairs.created|updated|<new status>`, entity type `current_affairs`. The routes are `StaffDep` (editors write), so they are not in `ADMIN_ONLY_PREFIXES`; the publish and retire rule is in the service.

## Tests

`tests/integration/test_current_affairs.py`, 12 tests: the workflow end to end, the move table, locked edits, 20 invalid bodies (422) and the named domain errors, topic-in-syllabus rule, exam isolation, language fallback, filters, stable paging while publishing, constant query count, route guards, staff list filters and audit counts. `test_migrations` confirms the models match the migration.

## Full suite

The full suite was still running when this branch was pushed. The 12 new tests and the migration tests passed. The full result will be added in a follow-up commit.
