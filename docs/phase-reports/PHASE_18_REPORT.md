# Phase 18 report — staff operations

Branch `phase/18-staff-operations`, base `phase/17-announcements-daily-quiz` · 2026-10-04 · plain-language version: [`PHASE_18_SUMMARY.md`](PHASE_18_SUMMARY.md). Scope from [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 18. One migration (`f3b6c8d0e549`, two indexes), one new module (`staffops`), one new audit helper (`platform/audit/redact.py`). No new tables.

## People and roles (`staffops/users.py`, `AdminDep` on every route)

- `GET /admin/users?q&role&status&limit&cursor`: newest first by id (keyset). `q` is a case-insensitive substring of email or full name, with `%`, `_` and `\` escaped so they are literal (`ILIKE ... ESCAPE '\'`). Row: `{id, email, full_name, role, status, email_verified, created_at, last_login_at}`. `role` and `status` are validated enums (422 otherwise).
- `POST /admin/users/{id}/role {role, reason}`, `POST /admin/users/{id}/status {status, reason}`, `POST /admin/staff {email, full_name, role}` (201). Bodies refuse unknown fields; `reason` is 1 to 200 characters, stripped, not blank; `role` for staff is `content_editor` or `admin`; the email is validated and lower-cased; the name is stripped and not blank.
- **Rules and codes.** Role: not yourself (409 `cannot_change_own_role`); not an anonymised account (409 `account_anonymized`); not the same role (409 `role_unchanged`); the last active administrator cannot lose the role (409 `last_admin`); unknown user 404 `user_not_found`. Status: only `active` or `suspended` can be asked for, and only an active or suspended account can change (409 `status_not_changeable`); not yourself (409 `cannot_suspend_self`); unchanged (409 `status_unchanged`); the last active administrator cannot be suspended (409 `last_admin`). Staff: an existing email, in any case, is 409 `email_taken` (also on the unique-key race), so inviting never changes an existing account.
- **The last-administrator rule is race-safe.** Every role and status change first takes `SELECT id FROM users WHERE role = 'admin' AND status = 'active' ORDER BY id FOR UPDATE`, then locks the target row. A concurrent change waits, re-reads, and sees the real set. One request at a time the rule cannot fire (the actor is an active administrator other than the target), so the tests prove it with two simultaneous requests.
- **Effects.** The role and status are read from the database on every request (`get_current_user`, `require_roles`), so a change applies on the next request with no token work. Suspending also revokes the person's live `auth_sessions` (reason `logout_all`), so a refresh token cannot be reused after a restore; login and refresh already return 403 `account_suspended`. Reactivating does not restore sessions.
- **Staff invite** creates a `pending_verification` user with the role and stages the `identity.verification_email_requested` outbox event in the same transaction (what `create-admin` does); the owner sets a password through the emailed link.
- **Audit:** `users.role_changed` (before and after role, plus `reason`), `users.suspended` and `users.reactivated` (status and `reason`), `users.staff_invited` (role; the email stays out of the log).

## The action log (`staffops/actionlog.py`)

- `GET /admin/action-log?actor_email&action_prefix&entity_type&entity_id&from&to&limit&cursor` over `admin_audit_log`, left-joined to the actor's email, newest first by id (uuid7, time-ordered), keyset paging. Entry: `{id, at, actor_email|null, action, entity_type, entity_id, before, after}`.
- Filters: `actor_email` substring; `action_prefix` literal prefix (`commerce.` matches `commerce.x`, not `commerce_extra.x`); exact `entity_type` and `entity_id`; `from` and `to` are India dates, both included (`created_at >= IST start of from` and `< IST start of the day after to`); `to` before `from` is 400 `invalid_range`; a bad date is 422.
- `GET /admin/action-log/entity-types` returns the distinct `entity_type` values present, sorted, so the console's filter lists what exists (the backend's real values include `exam_paper`, `pdf_document`, `pyq_pool`, `exam_blueprint`, which the console's fixed list lacked).
- **Redaction** (`platform/audit/redact.py`): keys matching `password|passwd|secret|authorization|api[_-]?key|private[_-]?key|credential|(^|_)token($|_)` (case-insensitive, any depth, lists included) become `"[hidden]"`. Applied in `record_admin_action` before an entry is stored, and in the log read, so an entry written earlier is safe too. "token" is a whole-word match so the AI policy's `max_job_output_tokens` and `generation_max_tokens` stay visible.

## The home numbers (`staffops/dashboard.py`)

`GET /admin/dashboard/stats` (`StaffDep`, `no-store`): `{generated_at, window_days: 7, students: {active, joined_this_week, seen_this_week}, content: {questions_in_review, open_reports, stale_exam_dates}, commerce: {orders_this_week, revenue_this_week, refunds_waiting} | null}`.

- Students: role `student`, not anonymised; `active` has status `active`; `joined_this_week` is `created_at` in the last seven days; `seen_this_week` is an active student with `last_login_at` in the last seven days.
- Content: questions with status `in_review`; question reports with status `open`; published exam events starting within 60 days that were last checked more than 30 days ago (the same defaults as the stale-dates queue).
- Commerce: administrators only (`null` for an editor): orders with status `paid` or `partially_refunded` and `paid_at` in the last seven days (count and sum of `total_amount`, two decimals); refunds with status `requested`.
- Live counts from indexed tables, no cache.

## The migration

`f3b6c8d0e549` adds GIN trigram indexes `ix_users_email_trgm` and `ix_users_full_name_trgm` (extension `pg_trgm` is installed by the foundation migration); the models carry the same indexes, and `test_orm_models_match_the_migrated_schema` passes. Built without `CONCURRENTLY`; on a large production table build them by hand with it.

## Tests (26 new)

| File | Tests | What they pin down |
|---|---|---|
| `tests/unit/test_audit_redact.py` | 3 | secret-named values hidden at any depth and in lists; ordinary values and model-token counts left alone; the input is not changed |
| `tests/integration/test_staff_users.py` | 11 | search by name, email (any case) and filters, literal `%` and `_`; newest-first paging; a role change applies at once to the person's existing sign-in and reverses; every refusal (self, same role, unknown, bad bodies, anonymised); two administrators demoting each other leave exactly one; suspending shuts the account out at once, ends its sessions, blocks refresh and login, and a restored person signs in again; every status refusal (self, unchanged, not changeable, unknown, bad bodies); two administrators suspending each other leave exactly one; new staff are created pending, an outbox email is staged, and after activation they can use the staff routes but not the administrator ones; inviting never changes an existing account; only administrators may use any of the routes (401, 403 for a student and an editor) |
| `tests/integration/test_action_log.py` | 8 | staff changes appear with actor, action, entity and before and after; an operator's action has no actor; filters by person, prefix (the dot counts, `%` is literal), kind, record and day, and the range checks; a day is an India day (18:40 UTC is the next day, 18:20 is not); newest-first paging; secrets hidden when written and when read; the entity types are the ones present; administrators only |
| `tests/integration/test_dashboard.py` | 4 | the student counts over a rolling week (staff, suspended and old accounts handled); content counts follow reports, a question sent back to review, and stale dates (and not far-off ones); money counts this week's paid orders, shows waiting refunds, is `null` for an editor, and drops an old payment; the routes need a staff account and are never cached |

The route-policy guard now lists `/admin/users`, `/admin/staff` and `/admin/action-log` as administrator-only.

## Verification

| Check | Result |
|---|---|
| The 26 new tests, the migration checks and the route guards | pass |
| Full backend suite (`python -m uv run pytest`, 16 min, run on commit `2a69347`) | 1240 passed, 1 skipped (the Tesseract test, no Tesseract installed): the 1215 of phase 17 plus 25 new tests |
| The record-kinds route and its test (added after that run) | `test_action_log.py` (8 tests) and the route guards pass together (12 tests) |

## Files

New: `staffops/{users,actionlog,dashboard,router}.py`, `platform/audit/redact.py`, migration `f3b6c8d0e549`, four test files. Changed: `platform/audit/service.py` (redaction on write), `identity/models.py` (two indexes), `container.py`, `main.py`, `api/router.py`.
