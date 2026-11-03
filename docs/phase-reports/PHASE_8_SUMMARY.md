# Phase 8 summary — telling each student what to do next

Branch `phase/8-recommendations` · 2026-10-01 to 2026-10-02 · technical roll-up in [`PHASE_8_REPORT.md`](PHASE_8_REPORT.md). Each step has its own summary: `PHASE_8_0_SUMMARY.md` … `PHASE_8_2_SUMMARY.md`.

## What a student gets now

One screen, `GET /recommendations`, that answers "what should I do next?" with a short ranked list. Every item says **why** in plain Hindi or English, using the student's own numbers, and carries a ready-made action:

- **Revise your mistakes**: when some are due today (always first).
- **Strengthen a weak topic**: practice on that topic.
- **Learn a weak topic**: a lecture on it.
- **Practise what you just learned**: after finishing a lecture.
- **Continue your course**: at the next lecture.
- **Take your next test**: the first one in the series not yet taken.
- **Start here**: a free test or lecture, for someone brand new.

The student can tap or dismiss an item; a dismissed item stays hidden for a week.

## The rule about paid content

If something needs a purchase the student has not made, they see a **"buy this" prompt with the price of the cheapest product that unlocks it, and nothing else**: no link, no hidden id, nothing that leads into the paid lecture or test. If nothing is on sale that unlocks it, the item is left out, so there is never a dead end. When access is bought, granted or lost, the list updates as soon as the change is processed.

## How it stays fast and fresh

The list is remembered for 5 minutes, wiped immediately when the student's tests are analysed, a lecture is finished, access changes, or feedback is given. The number of database requests stays the same however much content exists. If the memory service is down, everything still works.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | A real leak, found by my own test: a locked item's internal key still contained the id of the paid test. | Locked keys now read "locked"; tests check every part of every locked item and the whole response. |
| 2 | One query per topic would have slowed the list as content grew. | Set-based queries, plus a test that grows the catalogue and counts requests. |
| 3 | The cached list could be overwritten with out-of-date data by a slow computation. | A version counter, read before computing and stored with the list. |
| 4 | Access changes in three places, and lecture progress arrives every few seconds. | One shared "access changed" notice from all three places; the "lecture finished" notice goes out only the first time. |
| 5 | Refreshing twice at once could write duplicate "what was shown" records. | A lock per student and exam. |
| 6 | Docker Desktop was off when I resumed. | I finished the code and tests that need no database first, then restarted Docker from the command line and ran the rest. |

## Not finished or not verified

- **Nothing shows these recommendations help students.** Every score and threshold is my guess, and the feedback taps are collected but not used yet.
- **Three product choices are my defaults, not yours**: the cheapest product wins a "buy" prompt, free students see "buy" prompts, and locked items still show the lecture or test name in the sentence.
- Changes that send no notice (publishing content, price changes) take up to 5 minutes to appear.
- Not load-tested.

## Decisions I need from you

1. Which product should a "buy" prompt prefer: the cheapest, a bundle, or one for that course?
2. Should free students see "buy" prompts at all?
3. Should locked items hide the lecture or test name?
4. Also still open from earlier phases: free or paid mistake book and revision, the optional AI reason-finder, all my placeholder numbers, who reviews AI questions, and who looks at the suspicious-questions list.
