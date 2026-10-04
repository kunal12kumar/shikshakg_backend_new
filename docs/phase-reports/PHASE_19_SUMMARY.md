# Phase 19 summary — current affairs

Branch `phase/19-current-affairs` (from `phase/18-staff-operations`) · 2026-10-04 · technical detail in [`PHASE_19_REPORT.md`](PHASE_19_REPORT.md). The plan is [`../NEXT_PHASES_PLAN.md`](../NEXT_PHASES_PLAN.md), phase 19. The website had a current-affairs feed on sample data and the admin console had an authoring screen on sample data. These are the real routes behind both.

## What changed

- **Students** see a feed of current affairs for the exam they pick: newest news first, in their own language where the item has it (otherwise English), with the source and link. They can narrow it by day, by topic and by importance. Only published items ever show.
- **Staff write items** with a headline and summary in English (Hindi optional), a source and its link, a day, an importance of 1 to 3, an optional topic, and the exams it is for. One item can serve several exams.
- **A review step.** An editor writes and sends the item for review. Only an administrator can publish it or retire it. A published item cannot be edited; retire it, move it back to draft, fix it and send it again. Retiring removes it from students at once.
- **Care with content.** The link must be `https://`. The day cannot be in the future. A topic must belong to the syllabus of one of the exams the item is for. English text is needed before publishing. Every step is in the action log.

## Decision still open for the owner

**D4: who writes current affairs every day?** I built on the default: editors write, administrators publish. If a different person should be able to publish, it is a one-line rule change.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | The console's sample data used `low/medium/high`, one exam and one headline, which cannot serve two languages or several exams. | Importance is 1 to 3, an item links to several exams, and the text is one row per language. The differences are written in the admin repo's `BACKEND_NEEDS.md`. |
| 2 | Paging newest-first by day alone would repeat or skip items published on the same day. | The cursor is the day plus the item id, and a test publishes during paging and checks nothing repeats or is missed. |
| 3 | A feed that loaded each item's text and topic one by one would slow down as pages grow. | One query set per page; a test shows 2 items and 12 items cost the same number of queries. |
| 4 | My first test used an exam in the seed data that has no syllabus. | The test now uses an exam that does, and says so. |
