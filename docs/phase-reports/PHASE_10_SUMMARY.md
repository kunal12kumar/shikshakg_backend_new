# Phase 10 summary — what we could add next, written down (nothing built)

Branch `phase/10-extensions` · 2026-10-02 · technical detail in [`PHASE_10_REPORT.md`](PHASE_10_REPORT.md). The plan says Phase 10 is design only unless requested, so I wrote decisions and table sketches and **did not add any feature, table or endpoint**.

## What exists now

Six short decision records in `docs/adr/`, each with the reasoning, what I rejected, the questions only you can answer, and the tests that would be needed:

| Idea | My recommendation |
|---|---|
| **Exam dates and notifications** (application open/close, admit card, exam date, result) | The best first one: small, useful, and it lets study plans and reminders know the exam date. Entered by staff, each with an official link and a "last checked" date. |
| **Push notifications** | After the dates feature. Off until a student opts in, a daily cap, quiet hours, nothing sensitive on the lock screen. Depends on whether you plan a mobile app. |
| **Current affairs** | Worth it only if someone will write and review it every day. Otherwise it goes stale. |
| **More languages** | Do not add one until it passes recorded quality checks (search quality, scanned-paper reading, a fluent reviewer). First, replace the hard-wired Hindi/English lists with one language table. |
| **Community discussion** | **Not yet.** The cost is moderation and legal exposure, not code. If you want it, only on questions, moderated, short text, no images or messages. |
| **Machine-learned ranking** | Not yet. The recommender is not randomised, so its history cannot teach a model what is good. First log how likely each item was to be shown and whether the student improved afterwards. |

Also a file of table sketches and a small checker that runs them against the real database and rolls them back, so I know they are valid SQL against real tables (I confirmed the checker fails on a bad reference and leaves nothing behind).

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | Design documents can drift from the real database without anyone noticing. | The sketch file is machine-checked against the live schema; I proved the check can fail. |
| 2 | The plan still described a single readiness score after your decision to drop it. | Corrected the plan text. |
| 3 | The checker first crashed on Windows (database driver and event loop mismatch). | Gave it the loop type the driver needs. |

## Not finished or not verified

- Nothing is built, so nothing is tested beyond the sketches parsing.
- No student, teacher or lawyer has reviewed these. The order of priority is my reasoning, not evidence. Whether students want any of it is unknown.
- All caps and thresholds are placeholders. I did not check FCM or AWS model language support against current documentation.
- Legal questions (consent for notifications, duties for user-posted content) are flagged, not answered.

## Decisions I need from you

1. Do you want any of these built now? If so, which (my suggested order: exam dates, push, current affairs, languages)?
2. Native mobile app, web push, or neither?
3. Who would enter exam dates and write current affairs, and who checks them?
4. Which extra language, for which exam, and who reviews it?
5. Is community wanted at all? Who would moderate?
6. Earlier open questions still stand (who confirms plan thresholds and enters prerequisites, exam date on goals, free versus paid features, AI reason-finder, purchase-prompt defaults, placeholder numbers, AI question reviewers).
