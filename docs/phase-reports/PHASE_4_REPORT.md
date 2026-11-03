# Phase 4 — Test engine: implementation report

Branch `phase/4-test-engine` · 2026-09-30 · plan §7.2 "Assessments", §8 #9-#11 and #17, §10, §13.

## Exit criteria (plan §16)

| Criterion | Status |
|---|---|
| Concurrency tests #9-#11, #17 pass | Done. `tests/integration/test_assessments_concurrency.py` (5 tests) |
| Scoring property tests pass | Done. `tests/unit/test_scoring.py` (Hypothesis: counts add up, score bounded by max and by total penalty, all-skipped is 0, all-correct is the maximum) |
| Locust "mock-test start burst" with recorded numbers | **Not done.** Locust isn't installed in the project and no load run was made. No capacity claim is made. |
| EXPLAIN plans for the hot queries | **Not done** (see risks). |

Full suite: **457 passed, 1 skipped** (tesseract, pre-existing). `ruff check`, `ruff format --check`, `mypy` (CI scope `app/`), `lint-imports` and `alembic check` are clean.

## What was built

* **Tables (migration `dd29d1c011f3`, revises `0f421da877a7`)**: `test_series`, `tests`, `test_sections`, `test_questions`, `test_attempts`, `attempt_answers` (fillfactor 90), `attempt_topic_stats`. It also adds the foreign key `entitlements.test_series_id` / `product_components.test_series_id` -> `test_series` that Phase 3 had to leave open.
* **Scoring engine** (`assessments/scoring.py`): pure, `Decimal`, no I/O. Marks quantised to 3 places, percentages to 2. `score_pct` can be negative. Multi-correct questions need the exact set.
* **Start / resume** (§8 #9): `pg_advisory_xact_lock` per (user, test) serialises starts; the partial unique index `uq_test_attempts_one_in_progress` is the backstop. A second start returns the live attempt (`resumed: true`). An expired live attempt is closed first, so starting after a timeout begins a fresh one.
* **Marking snapshot**: at start, `scoring_snapshot` freezes each question's marks and negative marks and the duration. The first attempt also sets `tests.locked_at` (conditional UPDATE).
* **Guarded answer save** (§8 #10): one `INSERT ... SELECT ... ON CONFLICT DO UPDATE ... WHERE excluded.client_seq > aa.client_seq` that requires the attempt to be the caller's, `in_progress`, within deadline + `ATTEMPT_SAVE_GRACE_SECONDS`, and the question to belong to the test. Stale sequence numbers are ignored and counted (`ignored_stale`).
* **Submit** (§8 #11): `finalize_attempt` is the only exit from `in_progress` (`UPDATE ... WHERE status='in_progress' RETURNING`), and it scores in the same transaction. User submit, the auto-submit sweeper and admin close all use it. A second submit re-reads and returns the stored result.
* **Results**: only after submit. Score, key, explanations, section and topic breakdown, per-question outcome. `attempt_topic_stats` rows are written in the submit transaction.
* **History**: keyset-paginated `GET /users/me/attempts`.
* **Auto-submit sweeper**: beat task `assessments.auto_submit_expired` every `ATTEMPT_SWEEP_INTERVAL_SECONDS`, oldest deadline first, served by `ix_test_attempts_deadline_in_progress`.
* **Outbox**: `assessments.attempt_submitted` is emitted on every close. Its consumer only records receipt for now (Phase 7 builds analytics on it).
* **PYQ practice**: `POST /exams/{slug}/pyq/practice` builds a user-owned test from the same indexed PYQ query the study view uses. `order=newest` or `random` with a stored seed (same seed, same questions). Someone without the entitlement can only practise on free-preview papers, mirroring `pyq_access`.
* **Admin**: test series CRUD, build a `PYQ_FULL_PAPER` test from a published paper (sections per subject, marks from the paper, else the stage's active blueprint, else 1/0; partial papers refused), metadata update, publish, archive, new version, replace a question (refused once locked).
* **Access rules** (`assessments/access.py`): another user's private test is a 404; a series test needs to be published and then free preview, staff, or an active `TEST_SERIES_ACCESS` entitlement (403 `entitlement_required` with the exam slug as a purchase hint).

## Concurrency mechanisms, and what each test proves

| Race | Mechanism | Test |
|---|---|---|
| 20 parallel starts | advisory lock + partial unique index | exactly 1 attempt row; 1 response with `resumed=false`; all share one id |
| 20 concurrent saves of one question | `client_seq` guard | final row has the highest sequence and its option; accepted + stale = 20 |
| 20 parallel submits | conditional UPDATE + same-tx scoring | one outbox event, 5 scored answer rows, identical results |
| saves racing submits | `FOR SHARE` on the attempt row in the save statement conflicts with submit's UPDATE | no accepted-but-unscored answer: every stored answer is scored and `correct` equals the stored answers |
| edit racing first attempt (#17) | row lock on `tests` (`FOR UPDATE` in edit, `locked_at` UPDATE in start) + trigger `reject_locked_test_change` | the attempt's snapshot equals the test's final question set |

The trigger is also tested directly: a raw DELETE/UPDATE on a locked test's `test_questions` fails in the database.

## Deviations from the plan

* **Topic stats are computed in the submit transaction**, not by the `attempt.submitted` consumer. This keeps result and stats consistent by construction and bounded by test size. `analytics_status` stays `pending` for Phase 7's richer analytics.
* **Entitlement is exam-wide.** Any active `TEST_SERIES_ACCESS` for the exam unlocks all of its series tests; `test_series_id` on entitlements is not enforced yet (Phase 3 also grants exam-wide).
* The full-paper uniqueness index is on `(paper_id, version)` so a new version can be drafted beside the published one.

## Remaining risks / not verified

* **No EXPLAIN and no load test.** The hot statements (start, guarded save, submit, history) use indexes chosen for them, but no plan was recorded on a large data set and nothing here supports a throughput claim.
* **Answer keys are read live at submit.** If staff correct a question's key after a student submitted, the stored score is unchanged but the result view shows the current key. Snapshotting keys would fix this at the cost of size.
* Single-correct questions are not validated on save (selecting two options just scores incorrect).
* `abandoned` exists as a status but nothing sets it.
* Staging and a docker image rebuild were not exercised this phase; verification was against the local Postgres/Redis via the test suite. The new beat task and consumer route are covered by eager task tests.
* AI quota counters/ledger, still open from Phase 3 (plan §11.6), remain unbuilt.
