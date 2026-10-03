# Phase 13 summary — the study plan can use the official exam date

Branch `phase/13-study-plan-exam-date` (from `phase/12-push-notifications`) · 2026-10-03 · technical detail in [`PHASE_13_REPORT.md`](PHASE_13_REPORT.md). This answers the open question "should a confirmed exam date set the study-plan date?" — you said go ahead.

## What a student gets now

- **No more typing the exam date.** When they ask for a study plan and don't send a date, the plan uses the exam's **next published exam date** (the one admins enter). If there is none, they are told "no official exam date is published yet, send the date you're preparing for."
- **A date they type always wins.** The official date is only a default.
- **The plan says where its date came from:** "official" or "you gave it", and for an official date whether it was **tentative or confirmed** when the plan was made.
- **The plan notices when the official date moves.** A study plan is a snapshot, so it does not change by itself, but when an admin publishes a corrected date the plan shows the new official date and a flag saying it differs. The app can then offer "your exam date changed, rebuild your plan?" — rebuilding with no date picks up the new one.
- **A preview call** (`GET /study-plans/exam-date?exam_slug=…`) so the app can show "Your plan will target 9 Dec 2026 (tentative)" before the student presses the button.

## For the frontend

Make the exam date optional in the create-plan form (prefill it from the preview call), show the "tentative" label, and show a banner when `official_date_differs` is true. Details are in the report.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | An exam has several stages (for example Tier 1 and Tier 2) with different dates, and our dates are not tied to a stage. | The default is the soonest upcoming exam date. The preview and the plan both say which date was used, and the note tells students with other stages to send their own date. A proper link between dates and stages is not built. |
| 2 | A retry of "create plan" after the official date changed must not quietly build a different plan. | The retry returns the original plan, as before. A test changes the official date between the two calls. |
| 3 | The database tool didn't create the two new safety rules (allowed values, and "an official date always records how certain it was") when it generated the migration. | I added them by hand, and a test proves the database refuses bad combinations. |
| 4 | My first downgrade of the migration failed because the constraint names were double-prefixed. | Used the exact names; the up/down/up round trip now passes. |
| 5 | I removed the "ignore cancelled dates" rule to check my own test, and the test failed, as it should. | Restored the rule. |

## Not finished or not verified

- Dates aren't linked to exam **stages**; students preparing for a later stage must send their own date.
- Existing plans keep working and are labelled "you gave it".
- The plan does not rebuild itself when the date moves; it only tells the student.
- If an admin publishes a wrong exam date, new plans silently use it (it shows as official in the plan); admin care and the "last checked" date are the safeguards.

## Decisions I need from you

1. Should dates be linked to a stage (Tier 1, Tier 2…) so each student gets the right one automatically?
2. When the official date moves, should the app rebuild the plan automatically, or only offer to?
