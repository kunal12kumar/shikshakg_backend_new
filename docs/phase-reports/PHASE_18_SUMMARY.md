# Phase 18 summary — staff operations

Branch `phase/18-staff-operations` (from `phase/17-announcements-daily-quiz`) · 2026-10-04 · technical detail in [`PHASE_18_REPORT.md`](PHASE_18_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 18. The admin console has Users and roles, Action log and Today screens that ran on sample data. These are the real routes behind them. After this, adding a staff member or changing a role no longer needs the command line.

## What changed

### People and roles (administrators only)

- **Find anyone.** Search by part of a name or email (a `%` or `_` you type is just text), narrow by role or by state, newest first, in pages. Each row says role, state, whether the email was verified and when they last signed in.
- **Change a role,** with a reason that is kept in the action log. It takes effect on the person's very next request: their existing sign-in simply starts opening, or stops opening, the staff screens.
- **Suspend or restore an account,** with a reason. A suspended person is shut out on their next request, cannot sign in or refresh, and their sessions are ended. Restoring lets them sign in again with their password. Staff can only move an account between active and suspended: a person who has not verified their email, or an anonymised account, is not a staff decision.
- **Add staff.** Give a name, an email and a role (content editor or administrator). The account is created and its owner gets the usual email to set a password. If someone already has an account with that email, staff are told to change its role instead, so adding staff never alters an existing person.
- **Guard rails.** You cannot change your own role or suspend yourself. The last active administrator can never be demoted or suspended, even if two administrators try to remove each other at the same moment: the administrator rows are locked while the rule is checked.

### The action log (administrators only)

- Every change staff make, newest first, with who did it (empty for something done by an operator command), what, to which record, and the values before and after.
- Filter by person (part of an email), by what the action starts with (`commerce`, `courses.`), by kind of record, by one record, and by India dates (both days included). A short route lists the kinds of record that really exist, so the filter never offers one that is not there.
- **Secrets never appear.** A value whose name says it is a password, token, secret or key is replaced with "[hidden]" when an entry is written and again when it is read, so even an old entry is safe to show. Settings that merely count AI "tokens" are not hidden.

### The numbers on the home screen

Students (active, joined this week, seen this week), content (questions waiting for review, open student reports, exam dates that are close but were last checked long ago) and, for administrators only, money (paid orders and revenue this week, refunds waiting). A content editor gets everything except the money.

## For the frontend team

The routes and rules are in `shikshakg_admin_frontend/docs/BACKEND_NEEDS.md` (sections 1 and 2, with the differences from the sample data listed). The ones that matter most:

- the state the server uses is **`suspended`**, not "disabled", and only `active` and `suspended` can be chosen;
- the action-log filter should be filled from `GET /admin/action-log/entity-types`, not a fixed list;
- the home numbers are a new route, `GET /admin/dashboard/stats`.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The plan and the console called the blocked state "disabled", but the database already has `suspended`, and the sign-in code already refuses it. | I used the existing state. The sample data in the console needs the word changed. |
| 2 | "The last administrator cannot be demoted" can never trigger one request at a time: the person asking is themselves an active administrator and cannot target themselves. It only matters when two administrators act at once. | The check takes the active administrator rows under a lock, and two tests fire both requests together and check that exactly one administrator survives. |
| 3 | A rule to hide secret-looking values would also have hidden the AI policy's `max_job_output_tokens`, which counts model tokens. | The rule matches "token" only as a whole word (`access_token`, `token_hash`). |
| 4 | I named a method `list` again, which hides Python's `list`. | Named `list_page` from the start this time. |
| 5 | My test assumed one student report sends a question back to review. It takes several. | The test checks what really happens, and moves one question into review through the staff route to check that count. |
| 6 | The console's list of kinds of record did not match the backend (`paper` is `exam_paper`, there are `pdf_document`, `pyq_pool` and others, and there is no `current_affairs` yet). | A route returns the kinds that exist. |

## Not finished or not verified

- **The local stack is not rebuilt** (`docker compose up -d --build`), and the new migration is not applied to the local database.
- **The frontends are not switched over.**
- **The people search** uses trigram indexes created by the migration; they are built without `CONCURRENTLY`, which is fine now and must be done by hand on a large production table.
- **The home numbers** are counted live on each request, from indexed tables. There is no cache and no load test; a busy screen polling it would justify one.
- **"Seen this week"** means last sign-in. A student who stays signed in through a refresh token for weeks without signing in again is not counted, because the sign-in time is set when someone activates, signs in with a password or signs in with Google, not when their session is refreshed.
- **Reactivating** a person does not restore their old sessions: they sign in again.
- **Anonymised accounts** cannot be changed here at all.
- **Full suite:** 1240 passed, 1 skipped (Tesseract not installed) on the main commit; the record-kinds route, added after that run, passes its own tests.

## Decisions I need from you

1. Should suspending a person also email them, or stay silent?
2. Should an administrator be able to restore a pending (unverified) account's invitation, that is, resend the activation email? Today there is no route for it.
3. Do you want a separate, smaller role for people who may read the action log but not change anyone's role?
