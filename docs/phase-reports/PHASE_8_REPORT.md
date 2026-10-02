# Phase 8 report — Recommendations (technical roll-up)

Branch `phase/8-recommendations` · 2026-10-01 to 2026-10-02 · plan: [`docs/PHASE_8_PLAN.md`](../PHASE_8_PLAN.md) (plan §13, §38-§40) · detail in `PHASE_8_0` … `PHASE_8_2` reports.

## What exists

| Sub-phase | Delivered | Commit |
|---|---|---|
| 8.0 | `recommendations` module; reason codes `REVISION_DUE`, `LOW_MASTERY`; scoring, per-reason caps, bilingual wording; impression log with 30-minute de-duplication; `GET /recommendations` | e0f16ec |
| 8.1 | Content candidates `LECTURE_FOR_WEAK_TOPIC`, `CONTINUE_COURSE`, `LECTURE_COMPLETED_PRACTICE_NEXT`, `NEXT_TEST`, `START_HERE`; **entitlement-aware** resolution (open, locked with a purchase prompt and no content id, or dropped); cheapest-product prompts; flat query count | 289ece3 |
| 8.2 | Redis cache with version-counter invalidation; two new outbox events (`courses.lecture_completed`, `commerce.entitlement_changed`); feedback endpoint with a 7-day dismissal; impression lock, serve log and retention purge (see git log) |

## Endpoints

| Endpoint | Notes |
|---|---|
| `GET /recommendations?exam_slug=&limit=` | ranked items; each has `reason_code`, `score`, `access` (`open` or `locked`), a bilingual `title` and `reason` built from real numbers, `facts`, an `action` ready to call, and (locked only) a `cta`; response has `batch_id`, `algorithm_version` (2) and `cached` |
| `POST /recommendations/feedback` | `{batch_id, key, outcome: clicked|dismissed}`; first outcome stands |

Both: authenticated, rate-limited (60/min), `Cache-Control: private, no-store`.

## Design rules that held

1. **Rules with reason codes, computed on read** from state that already exists (mistake book, mastery, enrollments, progress, entitlements, catalogue, products). The module writes only its impression log.
2. **A locked item carries no content id anywhere**: not in the action, facts, reason or the item key (a test that checks the whole response body caught a key leak in 8.1). If locked content has no product to buy, or prompts are off, the item is dropped rather than shown as a dead end. Staff always see open items.
3. **A constant number of queries**: measured at 14 SELECTs in 8.1 for a list built from one weak topic or from six; 8.2 adds one (dismissals); a statement-counting test asserts the count is the same for a small and a large catalogue.
4. **Invalidate by events, back-stopped by a short TTL**; a cache or Redis problem never breaks a request.

## Data and jobs

Table `recommendation_impressions` (+ indexes on `(user, exam, served_at DESC)`, `batch_id`, `served_at`); two migrations, both round-tripped (`bd12869ada4d` in 8.0, `47f78abd24a2` in 8.2; 8.1 had none). Settings: `RECOMMENDATION_PURCHASE_PROMPTS`, `_CACHE_TTL_SECONDS` (300), `_DISMISS_DAYS` (7), `_IMPRESSION_RETENTION_DAYS` (180). Beat: `recommendations.purge_impressions` (03:45 IST). Outbox routes: `courses.lecture_completed`, `commerce.entitlement_changed`. The analytics consumer and the pending-attempt sweep now bump the cache after they commit.

## Failure taxonomy

| Failure | Handled by | Student-visible effect |
|---|---|---|
| Redis down | fail-open: lookup is a miss, store skipped, bump logged | slower, still correct |
| A change lands while a list is being built | version read before computing and stored with the list | the stale list is never served |
| A change that sends no event (publish, price, expiry) | 5-minute TTL | up to 5 minutes of old advice |
| Event handler fails | Celery retry with backoff; TTL | up to the TTL |
| Two simultaneous first requests | advisory lock on the impression log | one logged batch |
| Locked content, nothing to buy | item dropped | no dead end |
| Entitlement lapses or is revoked | event bumps the cache; "continue" turns into a purchase prompt | correct on the next request |
| Feedback on someone else's batch or a made-up key | 404 for all | none |
| Impression table growth | nightly purge, `served_at` index | none |

## Verification

Suite: see the closing line. New tests across Phase 8: 19 + 23 + 22 = 64, on real PostgreSQL and Redis where it matters: reason-code rules and the access matrix, the "no content id in any locked response" check, the flat statement count, cache hit without catalogue queries, the race interleaving, outage fail-open, every invalidation trigger (including the full buy-then-refresh flow through the real event), feedback privacy and dismissal, the concurrent-batch lock, and the purge. No Bedrock calls are made by Phase 8, so there is no live-model check.

## Not verified / remaining risks

- **No evidence the recommendations help students.** Every score, threshold (weak below 60 %, evidence 40 %), the 30 % and per-reason caps, the 3-day "fresh lecture" window and the item order are my starting guesses. Clicks and dismissals are now collected but nothing learns from them yet.
- **Owner defaults I chose and you have not confirmed:** the cheapest active product wins a purchase prompt (a bundle is never preferred); free students see buy prompts (one setting turns them off); locked items still show the content's title in the sentence.
- Access is exam-wide today, so "locked" means "no access of that kind for the exam".
- Staleness of up to 5 minutes for changes without events; no single-flight lock on a cache stampede; dismissal is by item key, so one locked prompt's dismissal hides the next of its kind.
- The lecture suggested for a weak topic is the first in course order, not the best match; `START_HERE` appears only for a student with no attempts at all.
- Impressions retention (180 days), cache TTL (300 s) and dismissal window (7 days) are placeholders.
- Not load-tested; no Locust run.

## Open owner decisions

1. Which product should a purchase prompt prefer (cheapest, bundle first, or per-course)?
2. Should free students see "buy" prompts at all?
3. Should locked items hide the content title?
4. The Phase 6 and 7 open items still apply (free vs paid mistake book and revision, optional AI error classifier, all placeholder numbers, who reviews AI questions, who reads the suspicious-questions list).

Full suite after 8.2: 906 passed, 1 skipped (tesseract not installed).
