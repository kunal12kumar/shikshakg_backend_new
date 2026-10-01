# Phase 7.3 report — error classes, revision schedule, practice my mistakes

Branch `phase/7-analytics` · 2026-10-01 · migration `ac7cbc6ba747` · plan: [`docs/PHASE_7_PLAN.md`](../PHASE_7_PLAN.md), plan §13 (§32, §35, §36).

## 1. Error classification (rules, v1)

`signals.classify_error(signal, difficulty, change_count)` labels **wrong answers only**. Order matters:

| Rule | Class |
|---|---|
| answer changed two or more times, then wrong | `changed_mind` |
| fast + wrong, easy or medium question | `careless` |
| fast + wrong, hard question | `likely_guess` |
| slow + wrong, hard question | `hard_question` (not a red flag) |
| slow + wrong, easy or medium question | `knowledge_gap` |

Stored in two new nullable columns on `attempt_answer_signals` (`error_class`, `classifier_version`) with check constraints (valid values; both set or both null). It is written at the same moment as the time signal, so it inherits the write-once rule: the verdict and the benchmark behind it never change on replay. Surfaced in `GET /analytics/attempts/{id}/signals` per question plus `error_counts` for all five classes. Labelled in the API docs and summary as a hint, not a diagnosis. **No LLM classifier** was built: the plan calls it optional and the owner has not asked for it.

## 2. Spaced revision

The ladder itself (1/3/7/21 days, resolve after 3 correct, IST midnight due) shipped in 7.0. 7.3 adds the **schedule view**: `GET /analytics/mistakes` now returns `upcoming`, the count of open mistakes falling due on each of the next 7 IST days (grouped in SQL by the IST calendar date). Today's and overdue items stay in `due_count`.

## 3. Practice my mistakes

`POST /api/v1/analytics/practice/mistakes` `{exam_slug, count (1-50, default 20), language hi|en|bilingual, topic_slug?}` with a required `Idempotency-Key` header builds an ordinary **owner-only `MISTAKE_PRACTICE` test in status `ready`** in one transaction; the student then attempts it through the normal `POST /tests/{id}/attempts`.

- **Selection:** open mistakes only, published questions only, the student's own book only, optionally one topic and one language. Order: overdue first, then most-missed, then oldest wrong, then id. No AI, no quota.
- **Why no entitlement check:** the questions come from the student's own mistake book, i.e. from tests they were already allowed to take. Whether the feature itself should be paid is an open owner question.
- **Idempotency:** an advisory transaction lock keyed on `(user, key)` serialises retries; the second finds the first's test (`200`, `reused: true`). A test fires 8 concurrent requests with one key and gets exactly one `201` and one test id.
- **Closed loop:** answering the test goes through the same attempt-submitted consumer, so a right answer climbs the question's ladder and a wrong one restarts it (tested).
- Errors: 400 `idempotency_key_required`, 400 `unknown_topic`, 404 `exam_not_found`, 404 `no_mistakes_to_practise`, 422 for a count outside 1-50. 10/min per user, `no-store`. Another user's attempt on the test is a 404.

## Tests (24 new)

Unit (`test_error_classes.py`, 16 with parametrisation): right answers never classed; all six speed x difficulty cells; one change is not indecision; two changes win over speed for every cell. Integration (`test_analytics_practice.py`, 8): auth/key/exam/count validation; empty book; overdue-first ordering with a right answer excluded and the ladder advancing while a repeated mistake restarts; idempotent concurrent retries; privacy; topic filter and unknown topic; error classes on a real attempt (right = none, slow wrong = knowledge_gap or hard_question, 3 changes = changed_mind, all five keys present); the 7-day schedule excludes a due date 20 days out. Gates: ruff, format, mypy (167 app files), import-linter (4 kept), `alembic check`, migration round trip.

## Not verified / remaining risks

- The five rules are my judgement; a fast wrong answer on a medium question is "careless" only by assumption. Nothing was checked against teachers or real students, and "likely_guess" is a guess about a guess.
- "Fast/slow" inherits the 7.1 caveats (blueprint time until 30 attempts; long questions look slow).
- `upcoming` counts only open items, and the IST calendar is fixed (no per-user time zone).
- Retired or unpublished questions drop out of the practice test silently; the shortfall is visible only as `selected < requested`.
- A mistake-practice test is a permanent `tests` row per click-with-a-new-key; there is no clean-up job for unattempted ones.
- Not load-tested; the selection query uses the mistake-book index plus the question join.

Full suite: 803 passed, 1 skipped (tesseract not installed) in 694 s.
