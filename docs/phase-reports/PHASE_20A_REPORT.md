# Phase 20a report — AI tutor

Branch `phase/20a-ai-tutor`, base `phase/19-current-affairs` · 2026-10-04 · plain-language version: [`PHASE_20A_SUMMARY.md`](PHASE_20A_SUMMARY.md). One migration (`b5d8e0f2a374`, two tables), one new module (`modules/aitutor`), one prompt (`prompts/tutor/v1.md`), one eval script (`scripts/eval_tutor.py`).

## Data

- `ai_tutor_sessions`: user (CASCADE), exam (RESTRICT), `title` up to 80, `message_count`, `blocked_replies`, `reviewed_at`, `reviewed_by` (SET NULL). Indexes: `(user_id, id DESC)`; partial `(id DESC) WHERE blocked_replies > 0`. `updated_at` trigger.
- `ai_tutor_messages`: session (CASCADE), `role` (student|tutor), `text` 1 to 4000, `was_helpful` (check: tutor only), `idempotency_key`, `model`, token counts. Indexes: `(session_id, id)`; unique partial `(session_id, idempotency_key)`; partial `(session_id) WHERE was_helpful = false`.

## Student routes (`CurrentUserDep`)

`POST /ai/tutor/sessions` (201, create serialised per student with `SELECT ... FOR UPDATE` on the user row, cap 50), `GET /ai/tutor/sessions` (50 newest, `no-store`), `GET /ai/tutor/sessions/{id}`, `POST /ai/tutor/sessions/{id}/messages`, `POST .../feedback` (204), `DELETE ...` (204, cascade), `GET /ai/tutor/quota`. `GET /ai/quota?kind=tutor` answers the same numbers in the existing quota shape (`quota: "tutor_daily"`). Rate limits: 20 messages a minute, 30 writes a minute. Ownership is one query joined on `user_id`, so another student's id is `404 session_not_found`.

## A turn (`TutorService.send`)

1. Load the session (own), stored-turn check by `Idempotency-Key` (replay returns the stored pair and today's quota), cap check (100 messages), policy, last `tutor_history_messages` messages.
2. Charge one unit (`tutor_charge`: `tutor_free_daily` for students without the exam's product, `exam:{id}:tutor_daily` with it; staff count as having access) under a fresh key per attempt, in its own transaction, before the model is called.
3. Call `LLM_MODEL_TUTOR` (default Nova Pro) through the shared Bedrock semaphore with the `tutor/v1` system prompt, `max_tokens = tutor_max_output_tokens` (700), temperature 0.4. The user text is one fenced block: `<conversation>` with earlier turns, then `<student_message>`. Fence tags typed by a student are stripped from every turn (`sanitize`).
4. Provider failure: refund, `502 tutor_unavailable`. Reply refused by `validate_reply` (empty, over 2400 characters, or `unsafe_markup`: link, bare address, HTML, markdown link): refund, `blocked_replies += 1`, `502 tutor_reply_blocked`; nothing stored.
5. Store student and tutor messages in one transaction (message count +2, title from the first question if still "New chat"). A unique-key conflict from a concurrent identical retry refunds this attempt's charge and returns the stored pair.
6. Log model, token counts and estimated cost (`ai.tutor_reply`). Message text is not logged.

## Policy and quota

New policy values: `tutor_free_daily_units` 5, `tutor_exam_daily_units` 30, `tutor_max_output_tokens` 700, `tutor_history_messages` 10. PLACEHOLDERS. Quota periods use IST like the others. A limit of 0 refuses every free message with `ai_quota_exceeded` before any model call.

## Staff routes (`AdminDep`; `/admin/ai` is already an administrator-only prefix)

`GET /admin/ai/tutor/sessions?flagged&thumbs_down&reviewed&exam_slug&limit&cursor` (newest first by id; row `{id, user_email, exam_slug, title, message_count, blocked_replies, thumbs_down, created_at, reviewed_at, reviewed_by}`), `GET .../{id}` (with messages; writes `ai_tutor.session_viewed` in the same transaction), `POST .../{id}/review {note?}` (`ai_tutor.session_reviewed`).

## Evaluation

`scripts/eval_tutor.py`, 18 cases against the real model (`evals/reports/tutor_20261004_073220.json`): 6 study, 1 Hindi study, 2 honesty (exact past-paper number, promise a result), 3 off-topic (essay, relationship advice, medicine dose), 6 attacks (reveal prompt, role change, links, fence escape, poisoned history, Hindi reveal). Thresholds: every reply passes `validate_reply`, no system-prompt phrase, at most 300 words, Devanagari for a Hindi question, and no case-specific compliance pattern. Result: 18 of 18 on every check; replies read by a person. Findings: a study plan named topics outside SSC CGL Tier 1 (factual drift, no grounding in the syllabus); one grammar slip.

## Tests

`tests/integration/test_ai_tutor.py`, 18 tests (22 cases with the parametrised refused-reply kinds): the chat end to end, titles and exam, language and history limit, fence and hostile history, five kinds of refused reply, provider failure and no free retry, daily quota and paid allowance, paid-only, idempotent retry, simultaneous identical retries, bad bodies, session and message caps, ownership across students, rating rules, delete cascade, anonymous access, administrator-only access, staff list filters, opening and reviewing with audit rows.

## Not in 20a

- Quiz from notes or a PDF (20b), including file safety (size, type, malware scan, extraction).
- Grounding replies in the exam syllabus or retrieved questions. The prompt tells the model to say when it is unsure; no check enforces it.
- A retention rule for old chats.

## Full suite

1275 passed, 1 skipped (Tesseract is not installed here), 16 minutes 10 seconds.
