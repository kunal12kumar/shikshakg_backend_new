# Phase 6.0 report — AI foundations (technical)

Branch `phase/6-ai-rag` · 2026-09-30 · migration `27527ff5efff` (down: `a5c35161eeb2`).

## Scope

6.0 of [`PHASE_6_PLAN.md`](../PHASE_6_PLAN.md): quota counters + ledger, `ai_policies`, run/item/validation tables, retry classification, Redis semaphore, cost table, prompt registry, stop-reason handling. No embeddings, retrieval or generation.

## Schema (migration 27527ff5efff)

| Table | Key points |
|---|---|
| `ai_quota_counters` | PK `(user_id, quota_key, period_start)`; `used`, `limit_value`; CHECK `0 <= used <= limit_value`; `fillfactor=80` (hot); `updated_at` trigger |
| `ai_quota_ledger` | append-only; UNIQUE `(idempotency_key, quota_key, kind)`; `kind` in (`debit`,`refund`); `amount > 0` |
| `ai_policies` | scope = `exam_id` (NULL = global); `config jsonb`; partial unique indexes: `(exam_id, version)`, `(version) WHERE exam_id IS NULL`, one active per exam, one active global |
| `ai_generation_runs` | mode/status enums via CHECK; `policy_snapshot`, `models`, `prompt_versions` jsonb; token and `estimated_cost_usd` (NULL = unpriced); partial unique `(user_id, idempotency_key)`; partial index on pending/running |
| `ai_generation_items` | UNIQUE `(run_id, position)`; status enum (incl. `skipped_no_context`, `duplicate`, `pyq_clone`, `solve_check_failed`, `over_budget`); `grounding` stores provider/query/title/url, never the text |
| `question_validations` | keyed by `item_id` (a rejected draft never becomes a question); `question_id` nullable; verdict `pass/fail/warn/skipped` |

`updated_at` triggers added by hand for counters, runs and items (autogenerate omits them). Verified: upgrade, downgrade, upgrade, `alembic check` clean.

## Quota design (`app/modules/ai/quota.py`)

- **Debit** = ledger `INSERT … ON CONFLICT DO NOTHING RETURNING` (idempotency gate), then one conditional upsert `… DO UPDATE SET used = used + :n WHERE used + :n <= :limit RETURNING used`. No row returned means exceeded; the savepoint (`begin_nested`) rolls back every ledger row of that request, so a multi-quota charge is all-or-nothing. Charges are applied in `quota_key` order so concurrent requests take row locks in the same order (no deadlock).
- **Refund** re-reads the key's debit rows and, per row, inserts a refund ledger row under the same unique key; only a fresh insert decrements the counter (`GREATEST(used - n, 0)`), so concurrent or repeated refunds apply once.
- Service is stateless and never commits: the caller's transaction also creates the job (6.3), so "charged without a job" cannot commit.
- Periods: IST fixed offset (no DST). `charges_for(policy, exam_id, has_exam_access)`: entitled → `exam:<id>:daily`; otherwise → `free_monthly` (owner decision D3). Unit = one AI practice-test request (**placeholder**, to confirm).

## Policies (`app/modules/ai/policy.py`)

`PolicyValues` (Pydantic, `extra="forbid"`, frozen). Precedence: exam active → global active → built-in defaults (version 0, `policy_id` NULL). Runs will store `policy_snapshot`, so reproducibility does not depend on the default values staying the same in code. Similarity thresholds default to `None` (uncalibrated) and `thresholds_calibrated` is exposed so later stages can refuse to auto-publish. Publish locks the active row, inserts `max(version)+1`, flips `is_active`, audits before/after; a concurrent loser gets a 409 `policy_conflict`.

## LLM platform (`app/platform/llm`)

- `retry.py`: retryable = `ThrottlingException`, `TooManyRequestsException`, `ServiceUnavailableException`, `ModelTimeoutException`, `ModelNotReadyException`, `InternalServerException`, `RequestTimeout`, plus connect/read timeouts and endpoint-connection errors. Full-jitter backoff, hard attempt cap (`BEDROCK_MAX_ATTEMPTS`, default 4; `BEDROCK_RETRY_BASE_SECONDS`, default 0.5). boto3's own retries are set to one attempt.
- `bedrock.py`: `LLMTruncatedError` on `max_tokens` (structured calls), `LLMBlockedError` on `guardrail_intervened`/`content_filtered` (all calls); both are non-retryable by construction. `embed` uses the same retry.
- `semaphore.py`: sorted-set lease semaphore, atomic Lua acquire using Redis `TIME`, expired leases swept on acquire, release in `finally`.
- `costs.py`: per-1M-token USD estimates (Nova Pro 0.80/3.20, Nova Lite 0.06/0.24, Titan V2 0.02); cache reads priced separately; unknown model → `None`.
- `prompts.py`: `prompts/<name>/vN.md`, latest or pinned, SHA-256 recorded, strict name validation (no traversal).

## Tests

54 new (543 total passing, 1 skipped: Tesseract not installed).

- Unit (`test_llm_platform.py`): retry classification and bounds, backoff cap, stop-reason handling and embed retry through botocore's Stubber (request shapes validated against the real service model), cost maths, prompt registry, policy validation, IST period rollover and month/year ends, `charges_for`.
- Integration, real PostgreSQL: quota limit/refusal, refused debit leaves no ledger row, idempotent replay, oversize request, refund once, multi-quota all-or-nothing, period reset, status, DB CHECK backstop. **Races**: 16 concurrent debits against a limit of 5 → exactly 5 succeed and 5 ledger rows; 8 concurrent replays of one key → 1 charge; 8 concurrent refunds of one key → 1 refund.
- Integration, real PostgreSQL + Redis: policy precedence, version history, 6 concurrent publishes leave exactly one active and unique versions, unknown exam, admin-only API (401/403/200), typo/range rejection (422), audit row, semaphore peak ≤ limit under 12 contenders, timeout when full, release on exception, lease expiry frees a crashed holder.

Gates: ruff, ruff format, mypy (app: 138 files clean), import-linter (4 kept), alembic check, full pytest.

## Not verified / remaining risks

- No live Bedrock call in 6.0. Stop-reason strings `guardrail_intervened` and `content_filtered` come from the plan and AWS docs; confirm against a real blocked response in 6.1's live run.
- Prices are list-price estimates. No circuit breaker. No student quota endpoint (6.3). No load test of the debit path (a single-row conditional upsert; no EXPLAIN recorded).
- Quota unit and all limits are placeholders pending owner decision.
- `mypy tests` reports many pre-existing errors across older test files; CI type-checks `app`.
