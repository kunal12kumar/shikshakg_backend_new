# Phase 8.1 report — content recommendations, entitlement-aware

Branch `phase/8-recommendations` · 2026-10-01 · no migration · plan: [`docs/PHASE_8_PLAN.md`](../PHASE_8_PLAN.md), plan §13 (§38-§40). Algorithm version is now **2**.

## New reason codes

| Code | When | Score | Opens |
|---|---|---|---|
| `LECTURE_FOR_WEAK_TOPIC` | one of the two weakest weak topics has a published lecture (not yet completed first), in a published course of the exam | 0.45 + 0.30 x (1 - mastery) | the lecture, or a purchase prompt |
| `CONTINUE_COURSE` | an unfinished enrolled course, most recently touched; next uncompleted published lecture in course order | 0.75 | the lecture, or a purchase prompt |
| `LECTURE_COMPLETED_PRACTICE_NEXT` | a topic-tagged lecture finished in the last 3 days (up to 3) | 0.80 | topic practice (`POST /ai/practice-tests`), not gated by content access |
| `NEXT_TEST` | first published series test the student has not submitted (series order, then position) | 0.60 | the test (`POST /tests/{id}/attempts`), or a purchase prompt |
| `START_HERE` | the student has no attempt in this exam: the first free-preview test, then the first free-preview lecture (or the first test at all) | 0.65, 0.64 | as above |

`LOW_MASTERY` now points at **topic practice for that topic** (`POST /ai/practice-tests` with the topic slug), which closes the 8.0 gap where "Strengthen X" launched general adaptive practice. Adaptive practice remains available as its own endpoint.

## Entitlement rule

`rules.resolve_access` turns every content offer into exactly one of:

- **open**: the content is a free preview, the student is staff, or they hold the access it needs (`COURSE_ACCESS` for lectures, `TEST_SERIES_ACCESS` for tests; the wrong kind does not unlock). The item carries the real action path.
- **locked**: the item carries only a purchase call-to-action for the **cheapest active product with a current price that grants that access** (ties by product code). Its action is `GET /api/v1/products/{code}`; the response has an `access: "locked"` flag and a `cta {product_code, title, amount, currency, path}`; the reason ends with "Included in <product>".
- **dropped**: locked and no product on sale, or purchase prompts switched off (`RECOMMENDATION_PURCHASE_PROMPTS`, default on). The list never contains a dead end.

A locked item contains **no content id anywhere**: not in the action, the facts, the reason, or the item `key` (keys for locked items read `…:locked`). A test fails if the lecture or test id, or any `/lectures/` path, appears anywhere in a locked response; that test caught a real leak while I was building this (the first version of `start_here` and `next_test` keys embedded the target id, which is served to the client and logged). Staff always get open items. A lapsed entitlement turns "continue course" into a purchase prompt (tested by expiring the entitlement).

## Queries

Everything in `content.py` is set-based: one query for the student's entitlement types, one for the cheapest product per access type (price valid now, product active and not past `valid_until`), one window-function query for the best lecture for all weak topics at once, two for continue-course, one for recent completions, one for the next test, one for "has any attempt", two for first steps. A **statement-counting test** builds a student with 1 weak topic and a small catalogue, then grows it (5 more weak topics each with their own course, 2 more tests in 2 more series) and asserts the number of SELECTs is identical: measured **14 statements both times while the list grew from 2 items to 5** (the plan's "no N+1" exit criterion). The test also asserts the count stays under 16.

## Tests (23 new, several 8.0 tests adapted)

Unit (`test_recommendation_rules.py`, +11): access matrix (free, staff, holder, wrong kind of access, locked with and without products, prompts off but open content still open); lecture candidates only for the two weakest topics that have one; locked candidate is a purchase with no target; continue and next-test need a resolved offer; practice-after-lecture is ungated topic practice; start-here ordering and skipping; locked wording names the product in both languages; and a test that **no locked candidate carries a content id anywhere in its repr, including the key**. Integration (`test_recommendations_content.py`, 12): locked lecture is a purchase prompt for the cheapest of two products and the whole response contains neither the lecture ids nor a `/lectures/` path; the same lecture opens after buying; free preview opens; nothing to buy means the item is left out; prompts can be switched off; a draft course is never recommended; finishing a lecture yields "practise the topic" (above "continue") and moves "continue" to the next lecture; a lapsed entitlement makes "continue" a purchase prompt with no ids; next test locked, then open after purchase, then gone once taken; a new student is offered the free test and stops being "new" after starting; staff never see locked items; and the statement-count test. The 8.0 integration and unit tests were adapted to the content items and the new action for `LOW_MASTERY`. Gates: ruff, format, mypy (176 app files), import-linter (4 kept), `alembic check`.

## Not verified / remaining risks

- **Rules and scores are mine** (0.80 for practice after a lecture, 0.75 continue, 0.60 next test, 0.65 start here). Nothing shows the ordering helps students; no experiment, no teacher review.
- **"Cheapest product" is my default**, not an owner decision; a bundle that costs more but unlocks both courses and tests is never preferred. Prompts are on by default for free students, also unconfirmed.
- Entitlements are exam-wide today (Phase 3/5 design), so "locked" means "no active access of that kind for the exam"; per-course entitlements would need the resolution to look at the course.
- The lecture chosen for a weak topic is the first by course id and position, not the best match for the student's level or language.
- `START_HERE` only fires when the student has **no attempts at all** in the exam; a student who watched lectures but never took a test is not "new" to the course side, and gets "next test" only if a series exists.
- Locked items still show the content's **title** inside the reason (catalogue titles are public in the outline); only ids and paths are withheld. If titles of paid content should be hidden, that is a one-line change.
- Not load-tested; 14 statements per request, no caching yet (8.2).

Full suite: 884 passed, 1 skipped (tesseract not installed) in 847 s.
