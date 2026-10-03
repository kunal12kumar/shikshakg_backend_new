# ADR 002 — Exam notifications and dates

Status: **accepted and built 2026-10-02** (owner: "Build exam events first") · code: `app/modules/examevents/` · migration `de8c2bafcb43` · report: `docs/phase-reports/PHASE_11_REPORT.md`. Differences from the proposal are listed at the end.

## Context
Students plan around dates: notification released, application open/close, admit card, exam date, answer key, result. Today the study plan takes the exam date **in the request** (Phase 9.2) and nothing stores it (open owner question). Plan §7 says these dates are data "never hard-coded in logic".

## Decision (proposed)
A table `exam_events` of dated, sourced facts per exam:
- `kind` in notification / application_open / application_close / admit_card / exam_date / answer_key / result.
- `starts_on` (and optional `ends_on`) are **IST calendar dates**, not timestamps: official notices give dates, and a time zone bug here would shift a deadline by a day.
- `certainty`: tentative / confirmed / cancelled. A change of date creates a new row that `supersedes_id` the old one, so history is kept.
- `source_url` (https, **required**) and `source_checked_at`: every row points at the official page and says when a person last confirmed it. The app shows both ("Source: …, checked 2 Oct").
- Staff-entered only, draft → published → retired, audited. No scraping and no AI-written dates: a wrong application deadline costs a student a year, so a person enters and a second person can verify.

API sketch: `GET /exams/{slug}/events?from=` (signed in, exam-scoped, cacheable briefly); `POST/PUT /admin/exams/{id}/events`.

Events: `exam_event.published` and `exam_event.changed` (outbox) feed reminders (ADR 003) and may, once the owner agrees, set the default exam date for a study plan (the confirmed `exam_date` event for the student's goal exam), removing the need to type it.

## Consequences
- Small and high value; also the foundation for push (003).
- The data is only as good as the people entering it. A stale "confirmed" date is worse than none, so a job can list events whose `source_checked_at` is old and whose date is near.
- Not a calendar product: no per-student calendars, no iCal.

## Rejected
- Scraping official sites: brittle, legal grey area, and no review step.
- Putting dates on the `exams` row: loses history and the several dates per exam cycle.
- AI-extracted dates published automatically: unacceptable error cost.

## Open questions for the owner
1. Who enters dates, and who is the second checker? How often is "checked" refreshed?
2. Should a confirmed exam date set the study-plan date automatically for goal exams?
3. Which exams first (the seeded ones)?

## Tests that would be required
Exam isolation; a superseded event hidden from the upcoming list; IST-date boundary cases; `ends_on >= starts_on` and https-only constraints; staff audit; staleness listing.

## As built: differences from this proposal
- Corrections: a published event is never edited. `POST /admin/exam-events/{id}/revise` creates a draft that supersedes it; publishing the draft retires the old row in the same transaction. One open revision per event.
- Added `recheck` (a person re-confirmed the source now) and the staleness list (`GET /admin/exam-events/stale`).
- The `examevents.published` outbox event was added in Phase 12 (push, ADR 003); publishing and a published correction each emit one, a repeat publish emits none.
- Not built: the automatic study-plan exam date, and a second-person approval rule (the creator and publisher are recorded but may be the same person; owner decision 1 is open).

- Phase 14: an event can be tied to a stage of the exam (`stage_slug`; empty means the whole exam). The stage must belong to the event's exam, enforced by a composite foreign key. Students are matched by the stage in their exam goal.
