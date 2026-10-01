# Phase 8.0 report — recommendation framework, practice advice, impressions

Branch `phase/8-recommendations` · 2026-10-01 · migration `bd12869ada4d` · plan: [`docs/PHASE_8_PLAN.md`](../PHASE_8_PLAN.md), plan §13 (§38-§40).

## What was built

- **`app/modules/recommendations/`** (new module; imports analytics, assessments and catalog, nothing imports it; import-linter unchanged and green).
- **`rules.py` (pure):** `Candidate` (key, reason code, score, facts, action), the two v1 reason codes, `rank()` and bilingual `wording()`.
  - `REVISION_DUE`: overdue mistakes, score 0.90 + up to 0.10 by backlog (capped at 30), action "practice my mistakes" for at most 20 questions.
  - `LOW_MASTERY`: up to three topics with mastery under 60 % **and** at least medium evidence (confidence 40 %+), score 0.50 + 0.30 x (1 - mastery) + 0.10 x evidence, so 0.50-0.90; action "adaptive practice".
  - Revision therefore always outranks a weak topic; a weaker topic outranks a stronger one; more evidence lifts an equally weak topic.
  - `rank()`: best first by (score, key) so ties are deterministic, duplicate keys keep the best score, at most 3 of any one reason code, at most `limit` (default 8, max 20).
  - Wording in English and Hindi, falling back to English; the facts (counts, mastery, topic name) fill the sentence, so a number shown always comes from the data.
- **`GET /api/v1/recommendations?exam_slug=…&limit=…`:** `{exam_slug, batch_id, algorithm_version, generated_at, items[]}`; each item has `key`, `reason_code`, `score`, `title`, `reason`, `facts` and an `action` (`kind`, `method`, `path`, a ready-to-send `body`, and `requires_idempotency_key`). Language follows the student's `preferred_language`. 60/min, `no-store`; 404 for an unknown exam.
- **Impression log** (`recommendation_impressions`): one row per served item (user, exam, batch, position, key, reason, score, a payload of facts and action, algorithm version), with `outcome`/`outcome_at` columns reserved for feedback in 8.2. Index on `(user_id, exam_id, served_at DESC)` serves the de-duplication lookup, plus one on `batch_id`. **De-duplication:** the served list is hashed; if it equals the student's latest batch and is under 30 minutes old, that batch id is returned and nothing is inserted, so refreshing a screen does not flood the table. An empty list logs nothing.
- Refactor: the "score a stored mastery row" code lived in two places; it is now `mastery.score_stored`, used by the mastery endpoint, adaptive practice and recommendations.

## Tests (19 new)

Unit (`test_recommendation_rules.py`, 13 with parametrisation): no revision candidate with nothing due; revision score rises with the backlog and caps at 1.0, count capped at 20; only weak-and-evidenced topics qualify (60 is not weak; 39 % confidence is not enough; 59.9 / 40 just qualifies); weaker scores higher, at most three; evidence lifts the score; revision outranks any weak topic; ranking is ordered and deterministic regardless of input order; per-reason and total caps; duplicate keys keep the best score; wording fills every language and Hindi is Devanagari with an English fallback. Integration (`test_recommendations.py`, 6): auth, unknown exam, limit bounds; a student with no history gets an empty list and nothing is logged; revision first then the weak topic with correct actions, and **the revision action is actually executed and builds a test of those two mistakes**; Hindi wording and language in the action body; another user sees none of it; the same list is logged once, a changed list gets a new batch with the right positions and reason codes. Gates: ruff, format, mypy (175 app files), import-linter (4 kept), `alembic check`, migration round trip.

## Not verified / remaining risks

- **Rules and weights are mine**: the 60 % weak line, 40 % evidence line, base scores, cap of 3 per reason, 8 items. No teacher or learner evidence that this ordering helps.
- Only practice-type advice exists so far. A student with no practice history gets an empty list (8.1 adds "start here" and content advice).
- The weak-topic item points at adaptive practice in general, not at that topic specifically (the adaptive endpoint takes no topic parameter yet), so "Strengthen X" may build a test whose weakest topic is a different one.
- Two simultaneous first requests can both insert a batch (harmless duplicates; no unique constraint on purpose).
- Impressions grow with every changed list per student; no retention or archival job yet.
- Not load-tested; each request does two small queries plus a latest-batch lookup, and an insert when the list changed.

Full suite: 861 passed, 1 skipped (tesseract not installed) in 910 s.
