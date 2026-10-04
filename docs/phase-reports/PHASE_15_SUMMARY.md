# Phase 15 summary — fixes and small gaps

Branch `phase/15-fixes-and-small-gaps` (from `phase/14-stage-dates-auto-rebuild`) · 2026-10-04 · technical detail in [`PHASE_15_REPORT.md`](PHASE_15_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md). This phase clears the twelve small things the website and the admin console had to work around, before any new feature is built on top of them. Each item is its own commit with its own test.

## What changed

| # | For whom | What changed |
|---|---|---|
| 15.1 | Security | Money, orders, refunds and entitlements are for administrators only. A content editor used to be able to call them directly; now they get 403. |
| 15.2 | Admins | A refund that staff turn down is its own state, `rejected`. It used to share `failed` with Razorpay errors, so a refusal looked like a payment failure. Existing refusals were moved over. |
| 15.3 | Admins | The AI policy routes take an exam by slug, and the answer says which exam it is for. Per-exam AI policies can now be edited from a screen that only knows slugs. |
| 15.4 | Admins | Reading one test now lists what sits in each question slot (position, question, status, a short preview, marks). Replacing a question is no longer blind. |
| 15.5 | Admins | Catalog reads are never cached for staff. They see their own edit at once; students and visitors still get the one-minute cache. |
| 15.6 | Admins | Staff can list every category and exam, including inactive ones, so an exam switched off can be found and switched back on. |
| 15.7 | Admins | A blueprint version can be read back with its sections, marks and difficulty mix, so a new version can start from an old one. |
| 15.8 | Admins | The topic tree carries Hindi names and topic descriptions. Sending a description for a subject or subtopic is now refused with a clear message. Before, the text was silently thrown away. |
| 15.9 | Students and admins | The syllabus read carries each topic's position and its "shown as" name, so the order staff saved across subjects can be restored. |
| 15.10 | — | Closed without a change. The "import finishes before its questions are listable" problem was not in the backend (see problem 4). |
| 15.11 | Admins | A lecture that is a draft or archived, and that no student has progress, notes or bookmarks on, can be deleted, together with its video and files. This also lets an emptied chapter be removed. |
| 15.12 | Students | A Google sign-up has no checkbox, so acceptance of the terms and privacy notice can now arrive afterwards, once, and the app can ask whether the current versions were accepted. |

## For the frontend team

- **Admin console:** the closed gaps and what the console changes for each are listed in `shikshakg_admin_frontend/docs/BACKEND_NEEDS.md`, Part 2. Nothing breaks if the console is left as it is: every change is additive except two. A description sent when creating a subject or subtopic now returns 400 `unsupported_field`, and a refused refund now reads `rejected` instead of `failed`. The console's new-subject dialog sends a description today and needs a small fix.
- **Website:** `POST /users/me/consents` with `{"accept_terms": true}` records acceptance; `GET /users/me/consents` returns `{terms, privacy, up_to_date}` where each document shows the current version, the accepted version and the date. Use it to ask a Google user who skipped the checkbox.
- The error code for a refused role is `permission_denied` (403), not `forbidden`.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | A test that checks staff get an uncached catalog failed: the test accounts were given their role after their token was issued, and the role is written into the token. | The test refreshes the token first, as a real sign-in does. The header only decides caching; staff-only routes still re-check the role from the database on every request. |
| 2 | I assumed the refused-role code was `forbidden`. It is `permission_denied`. | Fixed in the tests, the admin console's mock and its documents. |
| 3 | A scripted edit stopped halfway on a non-ASCII character and left `catalog/service.py` empty. | I restored the file from git, reapplied the edit with explicit UTF-8, and checked the diff before running anything. |
| 4 | I had reported that a finished import job showed before its questions could be listed. Measured against the live API, the job's items, its completion and the question list all agree within about 70 ms. The admin test had clicked the first row of the job list, which was a finished job from an earlier run. | No backend change. The test now opens the job by its own file name. The wrong row was removed from the console's list of backend gaps. |
| 5 | Subjects and subtopics have no description column, but creating one with a description succeeded and discarded the text. | Creating one with a description is refused, the same way updating already was. Topics, the only level with a description, keep it. |
| 6 | A new blueprint version showed `2` in the create answer and `2.000` when read back. | The create path reloads the stored row, so both read the same. |
| 7 | One full-suite run stopped at a concurrency test about question reports, which passes on its own and passed again alone. | The full suite was run again without stopping at the first failure and passed (1158 passed, 1 skipped), so it was a load flake. It is still the test to look at first if the suite fails under load. |

## Not finished or not verified

- **The local stack is not updated.** The Docker containers still run the old code, and the migration `a7f3c1d9e204` has not been applied to the local database. The test database applies all migrations on every run, so the tests do run it. Rebuild with `docker compose up -d --build` before using the new routes from a console.
- **The frontends are not switched over.** Nothing in the website or the console uses the new routes yet (list in the backend-needs document). The console's catalog tabs, refund label, AI policy and lecture screen are the follow-up.
- **Old cached syllabus answers lack the new fields** for up to their cache lifetime after deployment. They fill in on the next staff edit or when the cache expires.
- **The migration tells old refusals from gateway failures by `processed_by`.** That was how the old code behaved (only the reject route set it on a failed refund), but it is an inference. It could not be checked against production data, because there is none yet.
- **A refused refund can be requested again by the student,** exactly as a failed one could. I did not change that.
- **Lecture delete is final.** There is no undo, and an archived lecture with student data cannot be deleted at all.
- **No load test** of the new reads.

## Decisions I need from you

1. After staff reject a refund, should the student be able to ask again for the same order? Today they can.
2. Should a lecture that students have watched ever be deletable (with their progress), or archive-only as built?
3. The consent route accepts the current terms and privacy versions together. Do you want marketing consent as a separate, optional choice later?
