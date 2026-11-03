# Phase 8.2 report — caching, event-driven invalidation, feedback, housekeeping

Branch `phase/8-recommendations` · 2026-10-02 · migration `47f78abd24a2` · plan: [`docs/PHASE_8_PLAN.md`](../PHASE_8_PLAN.md), plan §13.

## Cache (`recommendations/cache.py`)

- A served list is cached in Redis per **(student, exam, language, limit)** for `RECOMMENDATION_CACHE_TTL_SECONDS` (300). The cached payload is the exact JSON that was served, including the impression `batch_id`, so a hit logs nothing and returns the same batch.
- **Invalidation by version counter, not by searching keys.** Each student has `rec:ver:<user>`; every entry stores the version it was computed under; an entry is valid only while the counter still equals it. Bumping the counter retires every cached list of that student, for every exam, in one `INCR`.
- The version is read **before** the list is computed (one pipelined round trip with the entry lookup) and stored with it, so a change that lands while a list is being built makes that list stale on arrival instead of overwriting the invalidation (tested with a deterministic interleaving).
- **Fail-open:** a failed read is a miss, a failed write is skipped, a failed bump is logged. A Redis outage costs speed, never correctness (tested by swapping in a client that raises).
- On a hit the response has `cached: true` and **no query touches the catalogue**: the test counts the SQL of a cached request and asserts it mentions none of the mistake book, mastery, lectures, products or tests tables.

## What retires a cached list

| Trigger | How |
|---|---|
| An attempt's analytics finished (consumer or the 5-minute sweep) | `bump_recommendations` after the transaction commits |
| A lecture is completed for the first time | **new outbox event** `courses.lecture_completed`, published in the progress transaction only when the heartbeat is accepted and the lecture was not already complete (so once per lecture, not once per heartbeat); handler `recommendations.handle_lecture_completed` |
| A purchase is fulfilled, an admin grants access, an admin revokes access | **new outbox event** `commerce.entitlement_changed`, published in the same transaction as the change from `fulfill_order`, `grant_entitlement` and `revoke_entitlement`; handler `recommendations.handle_entitlement_changed` |
| The student gives feedback | immediate, in the request |
| Anything else (staff publishing a course, a price change) | the 5-minute TTL |

End-to-end test: a student with a locked lecture recommendation gets access granted by an admin; the cached list stays stale until the event handler runs (asserted), then the next request is a miss and the same lecture is `open` with its real path.

## Feedback (`POST /api/v1/recommendations/feedback`)

`{batch_id, key, outcome: clicked | dismissed}` from the list's own `batch_id` and item `key`. The first outcome stands: a repeat returns `{recorded: false, outcome: <the first>}`. Someone else's batch, an unknown batch and an unknown key are all the same 404 `recommendation_not_found`. A recorded outcome retires the student's cache. **Dismissed items are hidden for `RECOMMENDATION_DISMISS_DAYS` (7)**: one extra query per uncached request; they return after the window (tested by ageing the dismissal and bumping the cache). Clicks are recorded for later ranking work; they change nothing yet.

## Hardening

- **One impression batch under concurrency:** a per-(student, exam) advisory transaction lock around the "same list as last time?" check; 8 simultaneous first requests share one batch and write exactly one set of rows (tested). Without the lock they could each insert their own.
- **Structured log line per serve** (`recommendations.served`): user, exam, batch id, item count, reason codes, locked count, cache hit or miss, latency. No titles or facts.
- **Retention:** `recommendations.purge_impressions` (beat, 03:45 IST) deletes impressions older than `RECOMMENDATION_IMPRESSION_RETENTION_DAYS` (180) in batches of 5,000 with a cap, served by a new index on `served_at` (migration round-trips). Tested: 200- and 400-day-old rows go, recent ones stay.
- The N+1 test from 8.1 still passes with the dismissal query added (statement count is equal for small and large catalogues).

## Tests (22 new)

Unit (`test_recommendation_cache.py`, 9): store and lookup; bumping retires every list of that student and no one else's; the race (a list computed before an invalidation cannot overwrite it); language and limit have separate entries and the TTL is applied; Redis failures degrade to a miss; no Redis is a permanent miss; both events are routed to registered tasks; the purge is registered and scheduled. Integration (`test_recommendations_cache.py`, 13): hit without catalogue queries; per-student/language/limit entries; TTL; Redis outage; concurrent first requests share a batch; bump then fresh list; buying access flips locked to open through the event; completing a lecture publishes exactly one event and the practice item appears; revoking publishes the event; feedback validation and privacy; first outcome stands; dismissal hides at once and returns after the window; the purge. Gates: ruff, format, mypy (179 app files), import-linter (4 kept), `alembic check`.

## Not verified / remaining risks

- **Staleness windows:** changes with no event (staff publishing or unpublishing content, a price change, a new product, an entitlement that simply expires) show up within the TTL, up to 5 minutes. An event is also only as fast as the outbox relay and worker.
- **Stampede:** simultaneous misses all compute (they share one logged batch, but each runs the queries). Not load-tested; a single-flight lock like the explanation service uses would fix it if it matters.
- **Dismissal is by item key.** Locked items share keys such as `next_test:locked`, so dismissing one locked test prompt hides the next one too for a week.
- Clicks and dismissals are collected but not yet used to learn anything; the ordering is still my hand-set scores, and nothing shows it helps students.
- The cache holds prices and titles for up to 5 minutes; the purchase page is still the source of truth at checkout.
- Impressions are a table that grows with every changed list; 180 days is a placeholder.
- Not load-tested; one Redis round trip per cached request, 15 queries per uncached one.

Full suite: 906 passed, 1 skipped (tesseract not installed). Run in two halves (717 + 189) because the machine was slow and a single run hit the 30-minute background limit; an earlier full run found 5 failures in the 8.0/8.1 ranking tests, caused by the new cache serving stale lists in tests that change state without delivering events, fixed by turning the cache off in those two test files (cache behaviour has its own test file).
