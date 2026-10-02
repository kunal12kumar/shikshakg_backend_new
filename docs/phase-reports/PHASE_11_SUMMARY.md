# Phase 11 summary — exam dates students can trust

Branch `phase/11-exam-events` (from `phase/10-extensions`) · 2026-10-02 · you asked for "exam events first" (decision record `docs/adr/002-exam-events.md`). Technical detail in [`PHASE_11_REPORT.md`](PHASE_11_REPORT.md).

## What a student gets now

`GET /exams/{slug}/events`: the dates that matter for an exam (notification, application opens and closes, admit card, exam date, answer key, result), soonest first, with "days until" and an official link on every item, plus the date someone last checked that link. A date that is not yet certain says **tentative**, and a cancelled one says **cancelled** rather than silently disappearing. An event that has ended drops off the list on its own, using the **Indian** date (so nothing vanishes at 5:30 a.m. or lingers past midnight). The page reminds the student to check the official source before acting.

## What staff get

- Add a date as a **draft** (nothing shows to students), edit the draft, then **publish**.
- A published date is never edited in place. To correct it, staff start a **revision**; students keep seeing the old date until the revision is published, and then the old one is retired in the same instant. History is kept.
- **Re-check**: a person confirms the official page still says the same thing; this refreshes the "checked on" date.
- A **"needs checking" list**: dates coming up soon that nobody has checked against their source for a while (default: starting within 60 days and last checked over 30 days ago).
- Every change is recorded in the audit log. Only an official **https** link is accepted (no plain http, no logins in the link).

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | A wrong date costs a student a year, and old facts quietly go stale. | Every date carries its official link and last-checked date; the needs-checking list tells staff what to confirm first; corrections go through a visible revision. |
| 2 | Two staff could start the same correction, or publish and retire at once, leaving two current rows. | The event row is locked while staff act on it. A test fires four simultaneous corrections: one succeeds, three are told one is already in progress. I removed the lock to prove that test fails without it. |
| 3 | Time zones: "today" in UTC is not today in India. | Dates are stored as calendar dates; "today" is the Indian date; a test moves the clock to 00:30 IST while UTC is still the previous day. |
| 4 | My first tests sent the "kind" field when editing, which is not allowed on edits. | Separate request shapes for creating and editing in the tests. |
| 5 | The Phase 10 sketch checker started failing, because it correctly noticed the sketched table now really exists. | Removed the built table from the sketch file and marked the decision record as built. |

## Not finished or not verified

- **Nobody has entered a real date.** The feature is empty until staff do, and its value depends entirely on people keeping it checked. Who does that is your decision.
- I did not build reminders (they need push, decision record 003), and a confirmed exam date does **not** yet fill in the study plan automatically; the plan still takes the date in the request.
- There is no rule that a second person must approve before publishing. The creator and publisher are recorded and can be the same person.
- The "eight simultaneous publishes" test passes even without the lock (publishing again is harmless); the lock is proven by the corrections test, not that one.
- Nothing shows students want or use this.

## Decisions I need from you

1. Who enters dates and who is the second checker? Should I enforce that two different people create and publish?
2. Should a confirmed exam date set the study-plan date for a student's goal exam automatically?
3. Do you want push reminders next (needs your answer on a mobile app versus web)?
