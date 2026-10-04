# Phase 15 report — fixes and small gaps

Branch `phase/15-fixes-and-small-gaps`, base `phase/14-stage-dates-auto-rebuild` (`68eafe8`) · 2026-10-04 · 25 files, +1028 / −54 · plain-language version: [`PHASE_15_SUMMARY.md`](PHASE_15_SUMMARY.md). Scope and order come from [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 15.

One migration, no new tables. One commit per item (`15.1` to `15.12`; `15.10` has no backend commit).

## Items

### 15.1 Commerce admin routes are admin-only
- `app/modules/commerce/router.py`: every `/admin/...` route takes `AdminDep` instead of `StaffDep`.
- `tests/unit/test_route_policies.py`: `test_money_and_ai_admin_routes_are_admin_only` reads the roles each dependency allows (from the `require_roles` closure) for the prefixes `/admin/products|orders|refunds|entitlements|ai|analytics` and asserts exactly `{"admin"}`. A new route under those prefixes with the wrong dependency fails it.
- `tests/integration/conftest.py`: new `editor` fixture (an activated `content_editor`).
- `tests/integration/test_commerce_api_auth.py`: an editor gets 403 `permission_denied` on the four list routes; the admin gets 200.

### 15.2 `rejected` refund state
- `RefundStatus.REJECTED`; `reject_refund` sets it instead of `FAILED`.
- Migration `a7f3c1d9e204` (down revision `03324b4538f9`): drops and recreates `ck_refunds_status_valid` with five values; `UPDATE refunds SET status='rejected' WHERE status='failed' AND processed_by IS NOT NULL`. Downgrade maps `rejected` back to `failed`. `test_orm_models_match_the_migrated_schema` passes, so the model and migration agree.
- The list route already took any `RefundStatus`, so `?status=rejected` works unchanged. The reject test now checks the state, the note and that the refusal appears under `rejected` and not under `failed`.

### 15.3 AI policy by exam slug
- `PolicyService.exam_id_for_slug` and `exam_slug_for_id`.
- `GET /admin/ai/policy?exam_slug=` and `PUT` with `exam_slug` in the body; `exam_id` keeps working; both together must name the same exam (400 `exam_mismatch`); an unknown slug is 404 `exam_not_found`. `PolicyOut` gains `exam_slug`.
- Tests: publish by slug, read back by slug and by id (identical), the global answer has `exam_slug: null`, unknown and conflicting exams.

### 15.4 Question slots on admin test detail
- `TestAdminOut.questions: list[TestQuestionAdminOut] | None`. One test (get, create, publish, archive, new version, replace) fills it: `position, question_id, section_id, status, preview, marks, negative_marks`. The list route passes `with_questions=False`, so it is `null` there and costs no extra query per test.
- The preview is the English stem where there is one, else the first language, whitespace collapsed, 160 characters. Two queries per detail read.
- Test: positions are 1..n, the sections match, a replace shows the new question at its slot in the answer and on the next read, the list returns `null`.

### 15.5 No-store catalog reads for staff
- `catalog/router.py`: `_public(payload, request)` sends `private, no-store` when the request carries a valid bearer token whose `role` claim is `admin` or `content_editor`; everyone else still gets `public, max-age=60`. Applies to the five public catalog routes. An invalid token is treated as anonymous.
- The role comes from the token, not the database, because it only picks a cache header. Staff-only routes still check the database role.
- Test: visitor, student, bad token → public; admin and editor (after a refresh, because the fixtures grant the role after the token is issued) → no-store, and the body equals the visitor's.

### 15.6 Staff lists include inactive
- `GET /admin/exam-categories` (categories with nested exams), `GET /admin/exams?category=`, `GET /admin/exams/{slug}`: all rows, `is_active` and `display_order` included, not cached. New schemas `CategoryAdminOut`, `ExamSummaryAdminOut`, `ExamAdminOut`.
- Test: set `ssc-cgl` inactive, confirm it vanishes publicly (404) and appears in all three staff routes, student 403, anonymous 401; restore in a `finally`.

### 15.7 Blueprint read-back
- `BlueprintDetailOut` (default marks, `sections[]` with subject slug, counts, marks, minutes, difficulty mix, topic weights). `GET .../blueprints/{version}` returns it (404 `blueprint_not_found`); create returns it too. The list keeps `BlueprintOut`.
- The create path refreshes the row so numeric fields read back as stored (`2.000`).
- Test: create, read back equal, positions, subject null, minutes and mix, list has no sections, version 99 is 404.

### 15.8 Taxonomy read and the description rule
- `localized_names` on subject, topic and subtopic outputs; `description` on topics.
- `create_subject` and `create_subtopic` refuse a non-empty `description` with 400 `unsupported_field` (neither table has the column; the old code dropped it). Updating already refused it.
- Tests: Hindi names and the description round-trip, a rename keeps both; the refusals.

### 15.9 Syllabus position and display name
- `SyllabusTopicOut.position` and `display_name` (null when the topic's own name is shown). Position is the stored per-stage order; sorting by it across subject groups restores the saved order.
- Test: save an order interleaving two subjects with one shown-as name; sort by `position` equals the saved order; `name` is the shown-as text and `display_name` is set only there.

### 15.10 Import listing lag (closed, no change)
Measured against the running stack: item creation, job completion and question-list visibility agree within about 70 ms in two runs (`items 481/657 ms, completed 560/651 ms, listable 500/590 ms`). Batches commit before the job is marked completed (`_run_one_batch` then `_finish`), which is the right order. The admin test had opened the first row of the job list, an older finished job. Fixed in the admin repo (commit `8507274`).

### 15.11 Lecture delete
- `DELETE /admin/lectures/{id}` returns the course outline. Refused when the lecture is published (409 `lecture_published`) or when any `lecture_progress`, `lecture_notes` or `bookmarks` row refers to it (409 `lecture_has_student_data`, `details: {progress, notes, bookmarks}`).
- Deleting removes the lecture (topics and resources cascade), its `video_assets` row, and after the commit the stored video and resource files. Audited as `courses.lecture_deleted`. An emptied chapter can then be deleted by the existing route.
- Test: published refused; progress refuses; a draft with nothing from students is deleted with its video row and file (the file path no longer resolves), a second delete is 404, a student gets 403.

### 15.12 Consent after sign-up
- `GET /users/me/consents` → `{terms, privacy, up_to_date}`; each document has `current_version`, `accepted_version`, `accepted_at`, `up_to_date`. `POST /users/me/consents {"accept_terms": true}` records the missing documents under a row lock on the user, so repeats and two tabs record once. `false` or a missing field is 422 and records nothing. Method stays `checkbox` (the only value the table allows).
- Tests: Google sign-up with no checkbox records nothing; status is false; refusal paths record nothing; accept → two rows and `up_to_date`; repeat changes nothing; both routes need a sign-in.

## Verification

| Check | Result |
|---|---|
| Per-item tests while building | each file's tests passed after its commit |
| `tests/unit/test_route_policies.py` (route-coverage guard) | pass |
| Models match migrations (`test_orm_models_match_the_migrated_schema`) | pass |
| Admin console end-to-end suite (115 checks, against the Phase 14 backend) | pass; it does not exercise the Phase 15 routes yet |
| Full backend suite (`python -m uv run pytest`, 14 min) | 1158 passed, 1 skipped (the Tesseract test, no Tesseract installed). An earlier run stopped at one failure in `test_pyq.py::test_concurrent_reports_pull_a_question_into_review_exactly_once`, which passes alone and did not fail again in the full run: a load-dependent flake, not caused by this phase |

New test functions: 14, plus an extended refund test and the `editor` fixture.

## Known limits

See the summary's "Not finished or not verified". The local Docker stack has not been rebuilt, so the running API is still the Phase 14 code until `docker compose up -d --build`, and the migration is not applied to the local development database.

## Files

Application: `ai/policy.py`, `ai/router.py`, `assessments/admin.py`, `assessments/schemas.py`, `catalog/router.py`, `catalog/schemas.py`, `catalog/service.py`, `commerce/admin.py`, `commerce/models.py`, `commerce/router.py`, `courses/admin.py`, `courses/router.py`, `identity/router.py`, `identity/schemas.py`, `identity/service.py`, migration `20261004_0430_a7f3c1d9e204_refund_rejected_state.py`. Tests: `conftest.py`, `test_ai_policy.py`, `test_assessments.py`, `test_auth_google.py`, `test_catalog.py`, `test_commerce_api_auth.py`, `test_commerce_refunds.py`, `test_courses.py`, `test_route_policies.py`.
