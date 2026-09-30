# Phase 6.0 summary — AI foundations

Branch `phase/6-ai-rag` · 2026-09-30 · plan: [`../PHASE_6_PLAN.md`](../PHASE_6_PLAN.md) · technical details in [`PHASE_6_0_REPORT.md`](PHASE_6_0_REPORT.md).

This is the first slice of Phase 6 (AI / RAG). It builds the safety and accounting layer every later AI feature stands on. **No question is embedded, retrieved or generated yet** (that is 6.1 onward).

## What was done

- **AI quota, finally built.** The counters and ledger that were listed in Phase 3 but never built now exist. A request charges the student's quota in one atomic step, so two requests racing for the last unit cannot both win. Sending the same request twice (client retry, worker redelivery) charges once. A failed job refunds exactly what it charged, exactly once. A request that charges several quotas at once either charges all of them or none.
- **Quota periods follow India time.** "Per day" and "per month" roll over at midnight IST, not UTC.
- **Versioned AI policies.** Limits and thresholds live in database rows (global, with an optional per-exam override), not in code. Changing one creates a new version and keeps the old one; exactly one version is active per scope. Staff (admin only) read and publish them at `GET/PUT /api/v1/admin/ai/policy`, and every change is audited. A typo in a setting name is rejected instead of silently ignored.
- **Provenance tables.** `ai_generation_runs` (one per job: models, prompt versions, policy snapshot, tokens, estimated cost), `ai_generation_items` (one per source question, always written, with a reason), and `question_validations` (one row per check per draft). They are empty until 6.2 fills them.
- **Safer Bedrock calls.** Retries now only happen for things that can succeed on a second try (throttling, timeouts, temporary AWS faults), with capped exponential backoff and jitter; invalid requests and permission errors fail at once. A response cut off by the length limit, or blocked by a guardrail, now raises a clear typed error instead of a confusing parse failure. The old setup could retry up to 4 times inside AWS's own client *and* again in ours; there is now one place that counts attempts.
- **Shared Bedrock concurrency limit.** A Redis-based semaphore caps simultaneous Bedrock calls across all workers; a worker that crashes frees its slot when its lease expires.
- **Cost estimates and prompt registry.** Every call can be priced (unknown model means "unknown", never zero). Prompts will live as versioned files whose version and hash are recorded on each run.

## Placeholder values you need to confirm

These were chosen without input and are stored in the policy, so changing them needs no deploy:

| Setting | Placeholder | Meaning |
|---|---|---|
| `free_monthly_units` | 3 | AI practice requests per month for students without the exam's product |
| `exam_daily_units` | 10 | AI practice requests per day for students who bought the exam |
| `max_job_cost_usd` | 1.00 | spending cap per generation job |
| `max_job_output_tokens` | 60,000 | output cap per generation job |
| `max_questions_per_request` | 30 | most questions one request may ask for |
| `max_repair_attempts` | 1 | repairs per failed question |
| `auto_publish` | off | everything generated waits for staff review |
| similarity thresholds | not set | generation will refuse to auto-publish until they are calibrated in 6.1/6.2 |

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **Shell heredocs failed** when writing the first platform files (quotes inside them), so nothing was created. | Wrote the files with the editor tool instead and checked what actually landed on disk before continuing. |
| 2 | **Double retrying.** The Bedrock client already retried inside boto3, so adding our own retry would have multiplied attempts. | Turned boto3's own retries down to one attempt; attempts are counted in one place, and configurable (`BEDROCK_MAX_ATTEMPTS`). |
| 3 | **Type-checker rejected the Redis script call** (numbers passed where text is expected). | Passed them as text, which is what Redis receives anyway. |
| 4 | **A column named `values`** risked clashing with the SQL keyword. | Named it `config` before generating the migration. |
| 5 | **The migration generator does not add the "last updated" triggers.** Without them, `updated_at` would never move on the three new tables that have it. | Added them by hand in the migration and its undo, as earlier phases did. |
| 6 | **A plain (non-async) test placed among the database tests crashed** on Windows because the shared database clean-up runs before every test there. | Moved that pure-logic test to the unit tests. |
| 7 | **Test helper misuse:** `expected_params=ANY` is not valid for the AWS stub library. | Left it out; the stubs still validate request shapes against the real service model. |

## Not finished or not verified

- Nothing here has been run against **real Bedrock**; retry and stop-reason behaviour is verified against AWS's own request/response shapes with a stub, not live. Live runs start in 6.1.
- **Cost prices are estimates** from public list prices, not AWS-billed figures. Check them against the ap-south-1 pricing page before using cost numbers for decisions.
- **No circuit breaker** yet (repeated failures don't pause calls); the concurrency cap and bounded retries are the only protection for now.
- **No student-facing quota endpoint.** That arrives with the practice-test API in 6.3, because it needs the entitlement check.
- The semaphore and quota are tested against local Redis and PostgreSQL only. Type-checking of the **test** folder reports many errors that already existed before this phase; the application code is clean.
