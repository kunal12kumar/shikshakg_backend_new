# Phase 5 — Courses: implementation report

Branch `phase/5-courses` · 2026-09-30 · plan §7.2 "Courses", §8 #15, §9, §10.

## Exit criteria (plan §16)

| Criterion | Status |
|---|---|
| Playback denied without entitlement or across exams (matrix) | Done. `tests/integration/test_courses.py`: no entitlement -> 403 `entitlement_required` (with the exam slug as a purchase hint); a `TEST_SERIES_ACCESS` entitlement does not unlock a course; a `COURSE_ACCESS` entitlement for another exam does not unlock it; unpublished lectures are 404 to students. The generic route-coverage guard (`tests/unit/test_route_policies.py`) covers every new route. |
| Progress concurrency test #15 | Done. `tests/integration/test_courses_concurrency.py` (5 tests). |
| CloudFront signed playback (spike: MP4 signed URL vs HLS signed cookies) | **Not done.** AWS staging is deferred, so playback uses the local signed-URL stand-in (below). The CloudFront/HLS spike still has to be run once the environment exists. |

Full suite: **489 passed, 1 skipped** (tesseract, pre-existing). `ruff check`, `ruff format --check`, `mypy` (CI scope `app/`), `lint-imports` and `alembic check` are clean.

## What was built

* **Tables (migration `a5c35161eeb2`, revises `dd29d1c011f3`)**: `courses`, `course_sections`, `chapters`, `video_assets`, `lectures`, `lecture_topics`, `lecture_resources`, `course_enrollments`, `lecture_progress` (fillfactor 90, only its primary key indexed), `bookmarks`, `lecture_notes`. `position` uniqueness on sections, chapters and lectures is `DEFERRABLE INITIALLY DEFERRED`, so one transaction can reorder. It also adds the `course_id` foreign keys on `entitlements` and `product_components` that Phase 3 left open. All tables with `updated_at` carry the shared trigger.
* **Public outline**: `GET /exams/{slug}/courses` and `GET /courses/{id}` return titles, durations, free-preview flags and counts, never a media URL (checked by a test that walks every key in the response).
* **Access** (`CourseService._lecture_for`, the only place): the lecture and its course must be published (staff may see drafts), then the lecture is free preview, or the user is staff, or holds an active `COURSE_ACCESS` entitlement for the lecture's exam. The entitlement is exam-wide, like Phase 4's.
* **Playback** `GET /lectures/{id}/playback`: after the access check it returns a signed URL that expires after `LECTURE_PLAYBACK_URL_TTL_SECONDS` (default 1 h), the resume position and completion flag, and records the first open as the enrollment. Responses are `no-store`. The URL serves the file through the existing `/api/v1/files/{token}` route (HMAC-signed, per-token expiry; forged or expired tokens are a 404). `FileUrlSigner.sign` gained an optional per-token TTL.
* **Resources**: PDF/notes/slides uploads (content type checked, size capped while streaming) are downloaded through a 5-minute signed URL after the same access check; `link` resources are plain URLs listed with the lecture.
* **Progress** (§8 #15) `PUT /lectures/{id}/progress`: one guarded upsert. A stale `client_seq` changes nothing (and reports what is stored), `watched_seconds` only grows (`GREATEST`), `completed_at` is sticky (`COALESCE`). A lecture completes when watched time reaches `LECTURE_COMPLETE_THRESHOLD_PCT` (default 90%) of its duration or the client sends `completed`. Course progress is **recomputed from the rows** on completion (count of completed published lectures / published lectures), so it is idempotent and order-independent instead of a counter. Rate limit 30/min per user (heartbeats are meant to be ~15 s apart).
* **Bookmarks**: lectures and questions, idempotent (`ON CONFLICT DO NOTHING`, 201 on create and 200 on repeat), owner-scoped delete, keyset-paginated list. Question bookmarks store only the id, so listing them reveals no content.
* **Notes**: owner-scoped CRUD; needs the same access as watching. Another user's note is a 404 even for staff.
* **Related** `GET /lectures/{id}/related`: the lecture's topics with published-PYQ counts, the practice endpoint to call, and up to five published tests of the exam.
* **Admin**: course CRUD and publish (needs at least one published lecture), sections/chapters/lectures (append, rename, delete when empty, reorder by sending the full new order, which is validated), topic tagging (replace-all; unknown topic or a subtopic of another topic is a 400), MP4 upload (`Content-Type: video/mp4`, duration required), resource upload and link, resource delete. A lecture can only be published once it has a ready video (also enforced by a CHECK constraint). Every write is audited.

## Concurrency (plan §8 #15), each test asserts the resulting state

| Race | Test |
|---|---|
| 20 heartbeats, shuffled `client_seq` 1..20 | final `client_seq` 20, position and watched from the newest, at least one accepted |
| a stale tab reporting less watched time (20 concurrent) | stored `watched_seconds` stays at the earlier maximum |
| 20 heartbeats completing two lectures at once | enrollment shows exactly 2 completed and `100.00`, two progress rows |
| 20 first opens across two lectures | one enrollment row |
| 20 identical bookmark adds | one row; exactly one call reports "created" |

## Deviations from the plan

* **No CloudFront/S3 and no HLS.** Video is stored on the local object store and played as an MP4 through a signed URL (the local stand-in for a CloudFront signed URL, decision D2). `video_assets.hls_prefix` is reserved and unused.
* **Uploads are request bodies buffered in memory**, capped (`LECTURE_VIDEO_MAX_BYTES` 200 MB, `LECTURE_RESOURCE_MAX_BYTES` 25 MB), not presigned direct-to-S3 uploads. Fine for the local environment and for tests; large lecture files need the S3 presigned flow.
* **Enrollment is created on the first playback open**, not on every heartbeat, to keep the hot path to one row write. The course summary is refreshed when a lecture completes.
* The course entitlement is exam-wide; `course_id` on entitlements is not enforced (as with test series in Phase 4).

## Remaining risks / not verified

* **No EXPLAIN and no load test** for the heartbeat and playback paths. `lecture_progress` is designed for HOT updates (fillfactor 90, no secondary indexes) but that was not measured, and there is no throughput claim.
* Piracy protection is limited to short-lived signed URLs and rate limits (no DRM, per plan D2/R16). The local signed URL is valid for its TTL for anyone who has it.
* Video duration is supplied by the uploader; there is no transcoding or probing. Uploading a non-MP4 with an MP4 content type is not detected.
* `lectures.course_id` / `exam_id` are denormalised and set by the admin service, not enforced by a database constraint.
* Old video assets and their files are kept when a lecture's video is replaced (history), so storage is never reclaimed automatically.
* Not run against a rebuilt Docker image or staging.
* AI quota counters/ledger from Phase 3 (plan §11.6) remain unbuilt.
