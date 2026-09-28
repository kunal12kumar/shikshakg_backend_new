# Phase 0 — Foundation: implementation report

| | |
|---|---|
| **Date** | 2026-09-29 |
| **Branch** | `phase/0-foundation` (to be pushed once the GitHub repository exists) |
| **Scope** | Plan §16, Phase 0: repository and platform skeleton, no business features |
| **Status** | Done locally. **CI not yet run** (no remote repository yet). |

## What was built, and where

| Area | Implementation | Files |
|---|---|---|
| Project & tooling | Python 3.13, uv with a lockfile (96 packages pinned), ruff, mypy strict, import-linter, pytest | `pyproject.toml`, `uv.lock`, `.python-version` |
| Settings | pydantic-settings. Deployed envs refuse weak/placeholder JWT secrets, SQL echo and wildcard CORS. Empty env values mean "unset". | `app/core/config.py` |
| Logging | structlog JSON (deployed) or console (local). uvicorn/celery/sqlalchemy routed through one pipeline. Credential-like keys redacted. Celery per-task chatter silenced. | `app/core/logging.py` |
| Errors | One envelope `{"error": {code, message, details, request_id}}`. Validation errors never echo input. 500s never leak internals. | `app/core/errors.py` |
| Request context | Pure-ASGI middleware: request id (validated incoming or UUIDv7), access log, Prometheus metrics by route template, catch-all 500 | `app/api/middleware.py`, `app/api/metrics.py` |
| Health | `/health/live` (process), `/health/ready` (PostgreSQL + Redis, 503 when degraded, no details leaked) | `app/api/health.py` |
| IDs | UUIDv7 per RFC 9562, monotonic within a process (counter + clock-step handling) | `app/core/ids.py` |
| Pagination | Versioned, strictly validated opaque cursors; row-value keyset filter; `Page[T]` | `app/core/pagination.py` |
| Rate limiting | GCRA in one atomic Redis Lua script (Redis clock), hashed identities, trusted-proxy-aware client IP, FastAPI dependency, fail-open with a log | `app/core/rate_limit.py` |
| Database | Async SQLAlchemy 2.1 + psycopg 3, pools and statement timeouts per process role, UTC session time zone, naming conventions, transient-error retry (40001/40P01) | `app/db/*` |
| Migrations | Alembic with a sync psycopg engine, `lock_timeout 5s`, one transaction per migration. `0001`: extensions (vector, btree_gist, pg_trgm), `set_updated_at()` trigger function, outbox tables. | `alembic.ini`, `migrations/` |
| Transactional outbox | `publish_event` in the business transaction → relay with `FOR UPDATE SKIP LOCKED`, backoff, terminal `failed_at` → Celery → consumers deduplicate via `processed_messages`. Retention purge. | `app/platform/outbox/*` |
| Workers | Celery with queues `critical/default/ai/ingest`, acks-late, no result backend, beat schedule (relay every 1 s, purge daily), per-process event loop + engine | `app/workers/*` |
| Bedrock client | Converse text; structured output via tool use + Pydantic re-validation; greedy option (`topK`); Titan-style embeddings | `app/platform/llm/bedrock.py` |
| Containers | Multi-stage Dockerfile (uv builder → slim runtime, non-root uid 10001, healthcheck, 397 MB). Compose: db, redis, migrate (one-off), api, worker, beat, all health-gated. | `Dockerfile`, `docker-compose.yml` |
| CI | Lint/format/mypy/boundaries → tests on real PostgreSQL + Redis with migration upgrade/check/round-trip/single-head → pip-audit + gitleaks → Docker build + Trivy | `.github/workflows/ci.yml` |

## Database

- Tables: `outbox_events` (UUIDv7 PK; `dispatched_at` and `failed_at` terminal states with a check that at most one is set; `attempts >= 0` check; partial index on pending events `(available_at, id)`; partial index on `dispatched_at` for purge) and `processed_messages` (PK `(consumer, event_id)`).
- Constraint names follow the convention (`pk_…`, `ck_<table>_<name>`), verified by a test.
- `alembic check` reports no drift. Upgrade from empty, downgrade to base and upgrade again all pass. Exactly one head.

## Concurrency (proven by tests against real PostgreSQL/Redis)

| Invariant | Mechanism | Test |
|---|---|---|
| An event exists only if its business change committed | Same transaction | rollback → 0 events |
| Concurrent relays never dispatch the same event | `FOR UPDATE SKIP LOCKED` | 4 relays × 200 events → 200 dispatches, 0 duplicates |
| A redelivered event is applied once | `processed_messages` PK + `ON CONFLICT DO NOTHING` in the consumer's transaction | 20 concurrent deliveries → exactly 1 applied |
| A consumer failure doesn't swallow the event | Receipt rolls back with the consumer | failed consumer → later claim succeeds |
| Rate limits hold under concurrency | Single atomic Lua script | 50 parallel hits at limit 10 → exactly 10 allowed |
| Serialization/deadlock errors retried; others not | `retry_on_transient` | unit tests |

## Security

- New JWT secret generated for Shikshag (not QuizerAI's). `.env` is git-ignored, and `.env.example` holds no values.
- Carried from QuizerAI's `.env` into the local `.env` only: AWS, Google client IDs (both accepted, per the owner's answer to Q1; the frontend uses the second), Razorpay test keys, Resend.
- Validation errors drop submitted input. A test asserts a submitted password never appears in the response.
- 500 responses are generic. A test asserts SQL text and secrets in an exception message never reach the client.
- Incoming `X-Request-ID` values are accepted only if they match `[A-Za-z0-9._-]{8,64}`, so no log injection.
- Rate-limit keys store a SHA-256 prefix of the identity, never the email or IP.
- The container runs as uid 10001. No secrets in the image. OpenAPI docs are disabled in production.
- `pip-audit` of the locked runtime dependencies: **no known vulnerabilities** (2026-09-29).

## Performance and operations

- API pool 5 + 5 with a 3 s pool timeout (fail fast); worker pool 2 + 1. Statement timeouts: 5 s API, 120 s workers. Idle-in-transaction timeout 30 s.
- Prometheus labels use route templates. Unmatched paths collapse to `unmatched`, so ids can't explode label cardinality (tested).
- End-to-end in the Docker stack: an event published inside the API container was relayed and consumed by the worker **96 ms after the relay tick**, exactly once (DB shows `attempts=0`, dispatched, one receipt).
- No load testing yet. Nothing in Phase 0 serves user traffic, and capacity numbers come with Phase 4 (plan §15.8).

## AI / RAG: Bedrock spike (full table: `phase-0-bedrock-spike.md`)

| Question | Finding | Consequence |
|---|---|---|
| Access to Nova Pro / Nova Lite `apac.` profiles | ✅ both, ~0.4–0.6 s for a short reply | D7 LLMs usable as planned |
| English structured output via Converse tool use | ✅ both models, forced `tool` and `any` choice | Use tool use for English generation |
| Hindi structured output | ❌ Tool use failed on nearly every attempt (`ModelErrorException`), and plain-text JSON failed every time. Nova escapes each Devanagari character as `\uXXXX`, inflating output ~14× (≈3,800 vs ≈280 tokens) and producing malformed JSON. **Tag-delimited text: Nova Pro 4/5 valid, Nova Lite 0/3 (drops option tags).** | Hindi generation uses tag format + Pydantic validation + repair retries, on Nova Pro only (plan §12.2 updated) |
| Prompt caching | ✅ supported on both, but hits are intermittent (e.g. Lite: miss on call 3), consistent with `apac.` cross-region routing to per-region caches | Budget for partial, not guaranteed, cache savings |
| Titan Text Embeddings V1 (D7) | ❌ **not offered in `ap-south-1`**, neither on-demand nor via an `apac.` profile. The same ID is in QuizerAI's config, so QuizerAI's embeddings may be failing too (not investigated; out of scope). | **Decided (Q11): Titan Text Embeddings V2**, 1024-d, in-region on-demand. Config, client and tests updated. |
| Titan Text Embeddings V2 | ✅ 1024-d. EN↔HI same question 0.323; unrelated pairs 0.001–0.056 | Works today; weak cross-lingual similarity |
| Cohere Embed Multilingual v3 | First run ✅ 1024-d: EN↔HI same question 0.778, paraphrase 0.809, unrelated 0.35–0.53. A later run was denied (`INVALID_PAYMENT_INSTRUMENT`): it's an AWS Marketplace model, and the account's automatic Marketplace subscription was rejected. Nothing was subscribed. | Needs an AWS billing fix before it can be chosen |

These are small samples (a handful of calls), good for go/no-go and direction, not for final model selection. Phase 6's eval harness makes the real measurements.

## Deviations from the plan

| Plan said | Built | Why |
|---|---|---|
| Outbox `processed_at` | `dispatched_at` + `failed_at` | Distinguishes delivered from dead-lettered events; failed events need an operator |
| `test_questions` lock trigger in migration 0001 | Deferred to the Phase 4 migration | Belongs with its tables |
| Local ports 5433 / 6380 | 5442 / 6390 / 8020 | 5432, 5433, 6379, 6380 and 8000 were all taken by other local stacks |
| D7 embeddings = Titan V1 (1536-d) | Titan V2 (1024-d, `amazon.titan-embed-text-v2:0`) | V1 isn't offered in ap-south-1; owner chose V2 (Q11) |
| — | Celery's per-task INFO logs silenced | The 1 s relay tick produced ~170k lines/day of noise; our tasks log what matters |

## Testing

- **91 tests, all passing** (65 unit, 26 integration against real PostgreSQL 17 + Redis 7). Hypothesis property tests for cursors.
- Line coverage **87%**. The uncovered code is the thin Celery wiring (`celery_app.py`, `runner.py`, `tasks/*.py`: 0% under pytest). It was **verified end to end in the Docker stack instead**, and all the logic it calls (relay, purge, idempotent handler) is covered. A Celery eager-mode test is planned for Phase 1.
- Gates: ruff ✅, ruff format ✅, mypy strict ✅ (41 files), import-linter 4/4 contracts ✅, `alembic check` ✅, migration round-trip ✅, pip-audit ✅.

## Remaining risks / not verified

1. **CI has never run.** The workflow is written but untested until the GitHub repository exists. The action versions and image tags pinned there (`setup-uv@v6`, gitleaks `v8.24.3`, trivy `0.58.0`) may need a bump on the first run.
2. **Your C: drive was full** (8 MB free) during this phase, which corrupted Docker Desktop's image store until Docker restarted. It now has ~11 GB free. Docker reports ~60 GB of reclaimable images and ~20 GB of build cache across all your projects, and the pip cache is 1.6 GB. Freeing space is your call; I deleted only my own uv cache (185 MB).
3. The API process can't run directly on the Windows host (psycopg async needs a selector loop that uvicorn doesn't use there). Run it through Docker; tests already handle Windows.
4. No staging environment on AWS yet (Phase 1, per plan).
5. Q1 and Q11 are answered (both Google client IDs accepted; Titan V2). Titan V2's weak Hindi↔English similarity (0.32) is measured properly in Phase 6, with Cohere Multilingual v3 as the fallback once AWS Marketplace billing works.

## How to verify locally

```bash
docker compose up -d              # everything; API on http://localhost:8020
python -m uv run pytest           # 91 tests
python -m uv run python scripts/bedrock_spike.py   # re-run the spike (real, cheap calls)
```
