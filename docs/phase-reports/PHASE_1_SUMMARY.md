# Phase 1 summary — Identity & Catalog

**Date:** 29 Sep 2026 · **Branch:** `phase/1-identity-catalog` · **Result:** done
Technical detail lives in [PHASE_1_REPORT.md](PHASE_1_REPORT.md); this file is the short story.

## What was done

- **Sign-up and activation.** Register with name and email, get an activation link by email, set a password, and you're signed in. This is exactly the flow the existing frontend already uses.
- **Sign-in.** Email and password, or Google (both of your Google client IDs work). Sessions use short 15-minute access tokens plus refresh tokens that rotate on every use and detect theft.
- **Account safety.**
  - Forgot/reset password, change password, log out, log out everywhere.
  - Logged-out tokens stop working immediately.
  - Suspended accounts are blocked at once.
  - Nobody can find out whether an email is registered.
  - Rate limits stop password guessing without blocking a whole campus that shares one IP address.
- **Profile and onboarding.** Edit your name, bio, language, time zone and daily study time. Pick your target exam, stage, year and level, and follow up to 5 exams with one marked primary.
- **Exam catalog.** 9 categories, 28 exams and 43 stages matching the frontend's exam list, a 57-topic syllabus taxonomy, and the full SSC CGL Tier 1 syllabus and exam pattern (100 questions, 200 marks, 60 minutes, −0.5 per wrong answer). Public endpoints serve categories, exams, syllabus and pattern, cached in Redis.
- **Admin tools.** Staff-only API to create and edit categories, exams, stages, subjects, topics, subtopics, syllabus mappings and versioned exam patterns. Every change is recorded in an audit log. Two operator commands: `seed-catalog` and `create-admin`.
- **Proof.**
  - 212 automated tests pass, including concurrency tests: 20 people registering the same email at once get 1 account and 1 email, one activation link used 20 times at once works exactly once, and 10 simultaneous first-time Google sign-ins create 1 account.
  - The whole journey (sign up → real worker-sent activation email → activate → log in → onboarding) works in the Docker stack.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **Database and Redis were down when the phase started.** Docker Desktop had restarted; the app containers came back but `db` and `redis` didn't, because I'd left out their restart policy in Phase 0. | Added `restart: unless-stopped` to both, so they now come back with Docker like everything else. |
| 2 | **The frontend's forms don't match each other:** set-password sends `password`, reset-password sends `new_password`, and register sends an extra `role`. | The backend accepts exactly what each form sends. `role` is read and ignored: a client can never pick its own role (tested with `"admin"`). |
| 3 | **The frontend never asks users to accept the Terms**, though the design has a checkbox. | Consent is recorded only when the frontend sends `accept_terms: true`. Pretending someone agreed would be false evidence. Adding the checkbox is on the frontend list. |
| 4 | **The frontend doesn't save the new refresh token** after refreshing, which clashes with secure token rotation. | Kept rotation (it's what makes a stolen token detectable) and a 30-second grace for two tabs refreshing at once. The frontend needs a one-line fix (`setTokens(data)`), marked **required** in the plan (§20). Without it users are signed out after about 30 minutes. |
| 5 | **Email links must never sit in the database in readable form**, yet the email is sent later by a background worker. | The worker creates the one-time link right before sending, and only its fingerprint (hash) is stored. If a send is retried, the new link replaces the old one. |
| 6 | **Repeated sign-ups could flood someone's inbox.** | A 60-second cooldown per account plus a per-email rate limit. Proven by the 20-at-once registration test (1 email). |
| 7 | **Saving an exam pattern failed:** the parts of a pattern were being written before the pattern itself, and PostgreSQL rejected them. SQLAlchemy only orders inserts by foreign key when models declare relationships, and ours don't. | Found by the tests. The pattern is now saved first, then its sections. The admin API had the same hidden bug and is fixed too. |
| 8 | **The seed's "rows inserted" counter was wrong.** With SQLAlchemy 2.1 + async psycopg, `rowcount` reports `-1` for "insert unless it exists". | Found by the "seeding twice changes nothing" test. Counts now come from the rows the database returns (`RETURNING`), which is exact. The outbox clean-up switched too. |
| 9 | **The security check that every route is protected was silently checking nothing.** FastAPI 0.141 hides included routes behind an internal wrapper, so the check found 0 routes and "passed". The same change stripped `/api/v1` from metric labels. | Switched to the public route walker FastAPI's own docs generator uses (41 routes found), added a minimum-count assertion so it can never pass empty again, and fixed metric labels to full paths (e.g. `/api/v1/exams/{exam_slug}`), with a test. |
| 10 | **Making one exam-pattern version active could fail silently** if the same version was re-activated (the ORM thought nothing had changed). | Caught while reviewing my own code, before it ran. Both steps are now explicit database updates. A test activates two versions at the same moment and confirms exactly one ends up active. |
| 11 | **New deployment safety rules** (no console email, https-only links) broke an existing test that built a production config. | Updated that test with a safe config and added one test per new rule. |
| 12 | **Wrong-password answer on "change password".** A normal 401 would make the frontend think the session expired and sign the user out. | It returns 400 "current password is incorrect" instead. |
| 13 | **Windows quirks:** the async database driver can't use Windows' default event loop, which affects the new CLI and the Celery runner in tests. | Both use a compatible (selector) event loop on Windows; Linux containers are unaffected. |
| 14 | **Pushing to GitHub kept hanging or failing** with "Repository not found", the same issue as in Phase 0. | Root-caused: Git Credential Manager on this machine holds more than one GitHub login, and the default one can't see this private repository. Passing the account name (`kunal12kumar`) on the push command made it succeed immediately. Every push now does that, and your git configuration is left unchanged. |
| 15 | **Staging on AWS would cost money every month.** | Asked you. You chose to defer it, so everything was verified on the local Docker stack instead. |

## Not finished or not verified

- **Frontend changes are needed** to use this (plan §20): the `/api/v1/auth` prefix, **saving the new refresh token** (required), the terms checkbox, reading `error.message`, and loading exams from the API.
- **Real Google sign-in and real Resend emails** are tested with stand-ins (locally signed tokens, a mock email server), not live services. Google gets its first live test when the frontend signs in. Resend needs a verified sender domain.
- **Account deletion (DPDP)** isn't built yet; it's planned for launch hardening.
- **Syllabi for exams other than SSC CGL Tier 1** are for the content team to add through the admin API.
- **CI results** still can't be seen from here (private repo, no GitHub CLI). Check <https://github.com/kunal12kumar/shikshakg_backend_new/actions>.
