# AWS first-deployment plan

Written 2026-10-05 from a read of this repository (config, session, Celery app, outbox, test engine, rate limiter, Dockerfile, compose file, CI, launch checklist, runbook, ADR 007, and the website's attempt hook). Nothing here has been run on AWS. Prices are approximate on-demand list prices for `ap-south-1` and must be re-checked in the AWS Pricing Calculator. **Where a number cannot be derived from the repository it says `REQUIRES LOAD TESTING`; none of the sizes below is a measured capacity.**

---

## 0. Words that get mixed up

| Term | Meaning | Why it matters here |
|---|---|---|
| Concurrent users | People with the site or an exam open | Mostly idle. 10,000 of them can be 5 requests per second |
| Concurrent HTTP requests | Requests in flight at one instant | By Little's law = RPS × latency. At 1,500 RPS and 100 ms that is about 150, not 10,000 |
| Requests per second (RPS) | Arrival rate | What sizes API tasks, Redis and PostgreSQL |
| Requests per minute | RPS × 60 | What the code's rate limits use (240 per token, 1,200 per address, per minute) |

"10,000 concurrent users" is therefore not a load figure until we say what each user does. Two profiles for this product:

1. **Browsing and studying** (catalog, practice, tutor, dashboards): a user makes a request every 10 to 60 s. 10,000 users is roughly 150 to 1,000 RPS. REQUIRES LOAD TESTING for the real mix.
2. **Taking a timed test** (the dangerous one): the website's attempt hook (`ShikshakG_frontend/src/lib/hooks/useAttemptSession.ts`) flushes answers 1.2 s after a change and every 8 s on a timer, batching up to 200 answers per `PUT /attempts/{id}/answers`. Upper bound with every flush sent: 10,000 / 8 s = **1,250 saves per second**, plus change-triggered flushes, so plan the test for **800 to 1,600 RPS sustained**, plus two spikes: **start** (everyone, within seconds of the scheduled time) and **submit** (everyone, within seconds of the deadline). Whether a timer flush is sent when nothing changed must be read in the hook before the load test; that single fact moves the figure by 2 to 3 times.

Everything below is sized for profile 2, because it is the one that can hurt us.

---

## 1. What the audit found (the architecture drivers)

### 1.1 Shape of the system

- One FastAPI **modular monolith**, 410 Python files, 21 modules, 36 Alembic migrations, 97 declared indexes. One image serves `api`, `worker`, `beat` and `migrate` (Dockerfile comment; `PROCESS_ROLE`).
- Python 3.13, `uvicorn` with **one process per container** (Dockerfile CMD, "scale with more containers"), no Gunicorn.
- SQLAlchemy 2 **async** with `psycopg 3`, `pool_pre_ping=True`, `pool_recycle=1800`, `pool_timeout=3s` (fail fast to 503), API pool `5 + 5`, worker pool `2 + 1`, API statement timeout 5 s, worker 120 s, idle-in-transaction 30 s (`app/db/session.py`, `app/core/config.py`).
- Redis (redis-py asyncio) for: GCRA rate limits (Lua), session revocation list, cooldowns, catalog cache (versioned, TTL 600 s), recommendation cache, embedding/explanation/grounding/insight caches, a **distributed Bedrock semaphore**, and the **Celery broker**. No result backend. PostgreSQL is the source of truth (`app/core/redis.py` docstring).
- Celery: 4 queues (`critical`, `default`, `ai`, `ingest`), `acks_late`, `reject_on_worker_lost`, prefetch 1, soft/hard limits 300/360 s, `max_tasks_per_child=200`, visibility timeout 3,600 s, 15 beat entries (outbox relay **every 1 s**, auto-submit sweep every 60 s, notifications and announcements every 60 s, several 300 to 600 s sweeps, nightly jobs).
- **Transactional outbox** (`app/platform/outbox`): events are written in the business transaction, a beat task moves them to Celery in batches of 100 with `FOR UPDATE SKIP LOCKED`. At-least-once, consumers dedupe. This is why Redis loss delays work but does not lose it.
- Auth: JWT access tokens (15 min) + rotating refresh tokens in PostgreSQL, Argon2id (19 MiB, t=2) run in `asyncio.to_thread`, session revocation in Redis. **Every authenticated request reloads the user row from PostgreSQL** (`get_current_user`), deliberately, so a suspension takes effect immediately.
- No WebSockets, no SSE, no streaming responses, no `BackgroundTasks`. Uploads are read into memory with a size cap (`read_limited_body`; PDF 50 MB, lecture video 200 MB).
- AI: Amazon Bedrock (Nova Pro/Lite, Titan embeddings v2) through boto3 inside `asyncio.to_thread`, capped by a Redis-backed semaphore (default 8 concurrent). Practice, bank-fill and quiz-from-notes are **jobs** through the outbox and the `ai` queue. The tutor (`aitutor/service.py`) calls Bedrock **inside the HTTP request**, read timeout 60 s with retries.
- Startup **refuses unsafe deployed config** (`Settings._launch_gate_problems`): https CORS origins, `TRUSTED_PROXY_HOPS >= 1`, `METRICS_TOKEN`, ClamAV configured and required, email provider not console, Razorpay keys together and live in production.
- Website and console are **static exports on Cloudflare** (`wrangler.toml`, `[assets]`). So AWS serves only the API.

### 1.2 Endpoint classification

| Class | Endpoints | Notes |
|---|---|---|
| Light | `/health/live`, `/exams`, `/exam-categories`, catalog GETs | Redis-cached (versioned) and `Cache-Control: public, max-age=60` on test-series lists |
| Auth CPU-heavy | `/auth/login`, register, set-password | Argon2id: about 19 MiB and tens of ms of CPU per hash, off the event loop in the default thread pool. A login storm costs CPU, not connections |
| DB-light, many | `PUT /attempts/{id}/answers` | Per call: 1 user SELECT, 1 `_expire_if_due` SELECT, then one guarded INSERT … ON CONFLICT with `FOR SHARE` on the attempt row. 3 connection checkouts, about 5 statements, 1 commit. 4 Redis ops (revocation GET, 2 baseline GCRA scripts, `tests.save` GCRA) |
| DB-heavy burst | `POST /tests/{id}/attempts` (start) | Advisory lock per (user, test), reads the whole question set with translations and media on **every** start, returns up to hundreds of KB, no compression middleware |
| DB-heavy burst | `POST /attempts/{id}/submit` | One transaction: conditional UPDATE, a join over the test's questions and answers, a batch UPDATE via `unnest`, topic-stat insert, outbox insert. Scoring is synchronous, so the student sees a result immediately. Analytics is asynchronous |
| DB-heavy, read | `GET /attempts/{id}/result`, readiness, study plan, recommendations | Existing EXPLAIN work is in `scripts/explain_*.py` |
| External-dependent | tutor (in request), Google sign-in (JWKS), Razorpay create/verify/refund (to_thread), push, email (Resend) | Needs NAT egress |
| Long-running (jobs, not requests) | PDF OCR (Tesseract), question import, AI practice, quiz-from-notes, embeddings, bank fill | Already on the outbox and the `ingest` and `ai` queues |
| Memory-heavy | video upload (up to 200 MB buffered), PDF upload (50 MB), Tesseract, pypdfium2 | Sets task memory floors |

### 1.3 Facts that decide the AWS design

| # | Finding | Evidence | Consequence |
|---|---|---|---|
| F1 | **Storage is a local directory only.** An S3 adapter was deferred (D8) and does not exist. Question images are served by the API from disk through `/files/{token}`. The API and the worker share a volume in compose | `app/platform/storage/local.py`, `app/api/files.py`, ADR 007 | **Blocker.** Fargate tasks do not share a disk. S3 storage must exist before any deploy |
| F2 | Startup requires **ClamAV** reachable (`CLAMAV_HOST`, scan required) in staging and production | `config.py` `_launch_gate_problems` | We must run `clamd` as a service, or the container will not start |
| F3 | `rediss://` (TLS) with Celery needs `ssl_cert_reqs` set; no TLS handling in `celery_app.py` | `celery_app.py` | Code change to use ElastiCache in-transit encryption |
| F4 | DB connections set `options="-c statement_timeout=…"` as a **startup parameter** | `db/session.py` | RDS Proxy pins every such session (useless). Matters only if a proxy is added later |
| F5 | The only beat schedule that scales with load: relay batch 100 per 1 s tick (cap 100 events/s) and the sweeper (200 attempts per 60 s) | `celery_app.py`, `relay.py`, `tasks/assessments.py` | At a 10k submit spike about 170 events/s arrive: the outbox backs up for minutes. Acceptable (async), but must be measured and alarmed |
| F6 | `/health/ready` checks PostgreSQL and Redis | `api/health.py` | Must **not** be the ALB target health check (a database blip would mark every task unhealthy at once) |
| F7 | `BASELINE_LIMIT_PER_IP=1200/min` | `config.py` | About 160 students at 8 s autosave behind one NAT or campus Wi-Fi hit 429. Real risk for coaching-centre use |
| F8 | No response compression | `main.py` | A start returns the full test (bilingual) uncompressed |
| F9 | The Redis client has no `max_connections` | `core/redis.py` | Unbounded pool under spike |
| F10 | Prometheus `/metrics` exists with a bearer token, but nothing on AWS scrapes it | `api/metrics.py` | Decide how metrics reach CloudWatch (section 18) |
| F11 | `alembic` migration 0001 runs `CREATE EXTENSION` for `pg_trgm`, `btree_gist`, `vector` | `migrations/versions/…0001_foundation.py` | The migration role needs rights RDS only gives `rds_superuser`, or the extensions are pre-created once with the master user |
| F12 | Only measurement on record: p95 159 to 202 ms at 20 concurrent users, public routes, laptop | `LAUNCH_CHECKLIST.md` 6.1 | **No capacity number exists.** Everything below is an assumption to be tested |
| F13 | Visibility timeout 3,600 s with `acks_late` | `config.py` | A worker killed by SIGKILL leaves its message invisible for up to an hour |
| F14 | `uvicorn` flags: `--no-access-log` only; keep-alive default 5 s | Dockerfile | Keep-alive must exceed the ALB idle timeout, or the ALB sees resets and returns 502 |

### 1.4 Database audit (what the repo says, not a fresh EXPLAIN)

Positives found: guarded single-statement save with `ON CONFLICT … WHERE excluded.client_seq > aa.client_seq`; per-(user,test) advisory lock for starts (no cross-user contention); sweeper index `ix_test_attempts_deadline_in_progress`; `SKIP LOCKED` relay; `unnest` batch scoring (no per-answer round trip); batched purges; `pg_stat_statements` and 250 ms slow log in compose. Prior EXPLAIN scripts exist for PYQ and Phase 9 queries.

Open items, each to be proven on staging with `pg_stat_statements`:

- **Per-request user SELECT** (every authenticated call) and `_expire_if_due` (every save and get): 2 of the 3 checkouts of a save are pure overhead at 1,250 RPS. Do not change before measuring; options are listed in 4.2.
- **Start reads the same immutable question set 10,000 times.** A test is locked on its first start and versioned afterwards (`locked_at`, `new-version`), so the payload minus the caller's answers is cacheable.
- **`attempt_answers` is a hot upsert table.** Check `n_tup_hot_upd`; set `fillfactor` about 80 only if HOT updates are low.
- **`test_attempts` `FOR SHARE` per save** writes a multixact on the attempt row; fine per user, verify on the profile.
- N+1: no per-row loops were found in the attempt path (translations and media are fetched with `IN`). Not audited exhaustively across all 21 modules.

---

## 2. Decisions

| Question | Decision | Why |
|---|---|---|
| Compute | **ECS Fargate** | A small team with spiky load; no instances to patch or bin-pack; task start is fast enough with scheduled pre-scaling. EC2 only wins on price at a sustained, predictable high floor (not our case) |
| CPU arch | x86_64 for the first deploy; Graviton later (about 20 % cheaper) | Fewer unknowns while the first deploy is being debugged; local images are x86 |
| Server | **Keep 1 uvicorn process per task**, tuned flags | The load is I/O-bound async; one process per vCPU is the natural unit and scaling is by task count; ECS replaces a dead process. Gunicorn would add a layer without benefit |
| Database | RDS PostgreSQL 17, Multi-AZ in production | pgvector is needed; no Aurora yet (cost, no feature need) |
| Pooling | **No RDS Proxy, no PgBouncer at launch** | See section 11 |
| Redis | ElastiCache, Valkey 8 (Redis-compatible, about 20 % cheaper; confirm price) or Redis OSS 7, one replication group, `noeviction`, TLS + AUTH | See section 5 |
| NAT | 1 NAT in staging, **2 in production** | See section 8 |
| WAF | **Not for dev or staging; yes (small) for production before public launch** | See section 17 |
| CloudFront | **Not for the API.** Later, for question media and video only (ADR 007) | The API is dynamic; the sites are on Cloudflare |
| Read replica / Proxy / sharding | **Not yet** | Section 12 |
| Terraform | **Yes, from the start** | Section 24 |
| AWS accounts | Separate accounts for staging and production (AWS Organizations, free) | Blast radius, billing clarity |
| Local dev | Stays on docker compose. No AWS "dev" environment | $0, and it already mirrors the topology |

---

## 3. Target architecture

```
                         Cloudflare (websites, static)            Razorpay / Google / Resend / FCM
                                  |                                          ^   |
 Students, staff  --HTTPS-->  api.<domain>  (CNAME or Route 53 alias)        |   | webhook (raw body)
                                  |                                          |   v
                      +-----------v-----------+    ACM cert (TLS 1.2+), WAF (production)
                      |  ALB  (2 AZ, public)  |
                      +-----------+-----------+
                                  | :8000   (health: /health/live)
 VPC 10.20.0.0/16        ---------v-----------------------------------------------
  private app subnets    |  ECS Fargate cluster                                    |
  (AZ-a, AZ-b)           |   api              (autoscaled, 4 to 40)                |
                         |   worker-critical  (outbox relay, email, payments)      |
                         |   worker-default   (analytics, sweeps, notifications)   |
                         |   worker-ai        (Bedrock jobs)                       |
                         |   worker-ingest    (PDF OCR, imports)                   |
                         |   beat             (exactly 1)                          |
                         |   clamav           (1 to 2, :3310 internal)             |
                         |   migrate          (one-off task per release)           |
                         ---+----------------+---------------+----------------------
                            |                |               |
                  +---------v----+   +-------v-------+   +---v-------------------+
  private data    | RDS Postgres |   | ElastiCache   |   | S3 (uploads, media)   |
  subnets         | 17 Multi-AZ  |   | primary+repl. |   | via gateway endpoint  |
                  +--------------+   +---------------+   +-----------------------+
  egress: NAT (per AZ) -> Bedrock, Razorpay, Google JWKS, Resend, FCM, freshclam, ECR/Logs/Secrets
  ECR (immutable tags) | Secrets Manager | CloudWatch Logs/Metrics/Alarms | GitHub Actions (OIDC)
```

Differences from the template in the request, and why:

- **Four worker services, not one.** Already the plan's own decision (`SHIKSHAG_V1_BACKEND_PLAN.md` 14.4) and the runbook's advice: slow `ai`/`ingest` jobs must not delay `critical` (email, payments).
- **ClamAV service added** (F2). Not optional.
- **S3 added** (F1). Not optional.
- **Cloudflare, not CloudFront,** serves the websites.
- Route 53 is **optional**: needed only if the DNS zone for the API hostname moves to AWS. Otherwise a CNAME at the current DNS host to the ALB is enough, and ACM validates by CNAME.

---

## 4. Code and configuration changes required before deployment

Ordered by blocking severity. "B" = cannot deploy without; "H" = must be done before real traffic; "M" = do after the first load test shows need.

| ID | Sev | Change | Where |
|---|---|---|---|
| C1 | B | **S3 object storage** implementing the same `put/get/delete` interface plus `presigned_url(key, ttl)`; choose by `STORAGE_BACKEND=s3`, `STORAGE_S3_BUCKET`. Replace `path_for` streaming in `/files/{token}` with a 302 to a presigned URL (or stream from S3). Question-media URLs in attempt payloads should be presigned S3 URLs directly, so a 10k test start does not turn into 200k image requests through the API | `app/platform/storage/`, `app/api/files.py`, `app/container.py` |
| C2 | B | Celery over TLS: set `broker_use_ssl={"ssl_cert_reqs": ssl.CERT_REQUIRED}` (and the same for the redis transport options) when the URL is `rediss://` | `app/workers/celery_app.py` |
| C3 | B | Add `?sslmode=require` to the production `DATABASE_URL`, and make the config validator refuse a deployed URL without it | `app/core/config.py` |
| C4 | B | Remove any dependence on `/data/files`: the API must not need a writable disk. Run with `readonlyRootFilesystem` and a `/tmp` ephemeral volume | `Dockerfile`, task definition |
| C5 | H | Metrics reaching CloudWatch (F10): a beat task `system.publish_metrics` every 60 s emitting queue depths (`LLEN` of the 4 queues), oldest un-dispatched outbox age, failed outbox count, expired-but-open attempt backlog, via `put_metric_data` (task role needs `cloudwatch:PutMetricData`). Without it there is no queue-based scaling and no outbox alarm | `app/workers/tasks/system.py` |
| C6 | H | `API_DB_*` and `WORKER_DB_*` stay as they are (see section 11). Set `redis` client `max_connections` (50) | `app/core/redis.py` |
| C7 | H | `BASELINE_LIMIT_PER_IP`: raise for deployed use (suggest 6,000/min) or exempt `PUT /attempts/*/answers` from the per-IP floor, since a shared campus address is the normal case for exams (F7). The per-token floor (240/min) and the route limits remain | config |
| C8 | H | Cache the **immutable question set** of a locked test per (test, language mode) in Redis, keyed by `test_id` and a content version, with single-flight fill (`SET NX` lock plus short wait) and a warm-up task that runs before `available_from`. `start_attempt` then reads only the caller's attempt and answers. Invalidate on `new-version`/replace-question | `assessments/service.py` |
| C9 | H | `GZipMiddleware(minimum_size=1024, compresslevel=4)`; measure CPU cost in the load test (F8). Alternative: store the cached payload (C8) already compressed and serve it | `app/main.py` |
| C10 | H | Uvicorn flags: `--timeout-keep-alive 75 --timeout-graceful-shutdown 25 --limit-concurrency 200` (keep-alive must exceed the ALB idle timeout of 60 s; `limit-concurrency` returns 503 instead of letting one task queue unboundedly; tune after the load test) | task definition `command` |
| C11 | H | `OUTBOX_RELAY_BATCH_SIZE=500` (max 1000) and, better, let one relay run loop until empty or a time budget (F5) | config / `relay.py` |
| C12 | H | `CELERY_VISIBILITY_TIMEOUT_SECONDS=900` (above the 360 s hard limit, well below an hour) so a SIGKILLed worker's message returns in 15 minutes, not 60 (F13). Check no task uses a countdown or ETA longer than that | config |
| C13 | H | Tutor: bound the request under the ALB idle timeout (set the Bedrock read timeout and attempt budget so the worst case is under 55 s) or move it to a job | `aitutor/service.py`, config |
| C14 | H | Pre-create the extensions once with the RDS master user; run migrations as a role that is not a superuser (F11). Add `CREATE EXTENSION IF NOT EXISTS` guards that no-op | runbook, migration |
| C15 | M | Combine or skip the two pre-steps of a save (`get_current_user`, `_expire_if_due`) only if the profile shows them dominating. Option: a 15 to 30 s in-process cache of user status (weakens "suspension is immediate"; owner decision) | `identity/dependencies.py` |
| C16 | M | Sweeper: loop until the backlog is below the batch, or raise `ATTEMPT_SWEEP_BATCH` (max 2000) (F5) | `tasks/assessments.py`, config |
| C17 | M | `fillfactor` 80 on `attempt_answers` only if HOT updates are poor | migration |
| C18 | H | Log volume: sample or demote 2xx `http.request` lines in production (the access line is INFO for every request; at 1,500 RPS that is about 4 GB per day) | `api/middleware.py`, `core/logging.py` |
| C19 | H | Production `ENV=production`, `LOG_JSON` default, `docs` disabled (already). Remove `AWS_ACCESS_KEY_ID` from every deployed environment (tasks use roles) | task definitions |
| C20 | H | Build the Docker image in CI for linux/amd64 with the same Dockerfile; add Trivy scan; no `latest` | CI |
| C21 | M | Split the image into an `api` image without Tesseract (smaller, faster pull and scale-out) and a `worker` image with it, after the first deploy | Dockerfile |

---

## 5. Redis (ElastiCache) design

What it holds: rate-limit state, revocation list (a security control), catalog and recommendation caches, AI caches, Bedrock semaphore, and the Celery broker. Loss behaviour: rate limiter fails open, caches reload, revocations are lost (access tokens last 15 min), queued but un-acked jobs may be lost, and **the outbox and the sweepers re-create them** (analytics, AI practice, import, PDF and notification sweeps exist). So Redis is important, not precious.

| Setting | Value | Reason |
|---|---|---|
| Engine | Valkey 8 (or Redis OSS 7.1+) | Wire-compatible with redis-py and Celery |
| Mode | Replication group, **cluster mode disabled** | Celery's Redis transport and the Lua rate limiter use single-slot keys; cluster mode adds nothing at this size |
| Production nodes | primary + 1 replica, **Multi-AZ, automatic failover** | Failover about 30 to 60 s |
| Production node type | `cache.m7g.large` for 10k validation; **`cache.t4g.medium` ×2 for launch** with a CPU-credit alarm | Redis is single-threaded for commands; the load here (about 5 ops per save, 1,250 RPS ≈ 6k ops/s) is small, but burstable credits can run out on a sustained exam. REQUIRES LOAD TESTING |
| Staging | 1 × `cache.t4g.small`, no replica | Cost |
| Eviction | **`noeviction`** | The broker lists and revocation keys must never be evicted. All app keys already carry a TTL (rate limits, cache, cooldowns, revocation). Alarm on memory at 65 % |
| Encryption | In transit (TLS, `rediss://`) and at rest; **AUTH token** from Secrets Manager | |
| Backup | Daily snapshot, retention 1 day (production), none in staging | Contents are rebuildable |
| Maintenance | A low-traffic window (Sunday 22:00 UTC = 03:30 IST) | |
| Connections | `max_connections=50` per API task (C6); Celery uses a few per child process | ElastiCache supports 65,000 clients |
| Cache strategy | Cache immutable or versioned data only (catalog, locked test question set, explanations); never authorization decisions; single-flight on expensive fills (C8) | Stampede control |
| Later scaling | (1) bigger node type; (2) **split into two groups, broker+state vs cache,** which is configuration only because `CELERY_BROKER_URL` already exists separately from `REDIS_URL`; (3) cluster mode only if keys outgrow one node, which the key types here make unlikely | |

---

## 6. Celery, beat and "what must not run in a request"

Already off the request path (verified): practice generation, bank fill, quiz-from-notes (`ai.*` jobs), PDF extraction and OCR, question imports, emails and receipts (outbox), push, announcements, post-submit analytics, embeddings, recommendation refresh, reconciliation of orders.

Still in the request path and worth watching:

| Operation | Where | Verdict |
|---|---|---|
| Tutor reply via Bedrock | `aitutor/service.py` | Up to 60 s plus retries. Keep only if bounded under 55 s (C13); otherwise make it a job with polling |
| Explanation generation on demand | `ai/explanations.py` | Cached and shared by design; first request per question pays. Pre-generate for popular papers |
| Test scoring on submit | `submission.py` | Keep synchronous (the student waits for a result) but it is one short transaction. Test at 10k (scenario 7) |
| Result with rank or percentile | no rank endpoint was found in the assessments module | If product adds a leaderboard, compute it in a job and cache it; never `RANK()` over all attempts per request |
| Video upload through the API | `courses/router.py` | Dies at scale (ADR 007). Staff-only and rare; move to S3 multipart presigned upload before launching video |

### Worker services

| Service | Queues | Concurrency (prefork) | Task size | Min / normal / max | Scale on |
|---|---|---|---|---|---|
| worker-critical | `critical` | 2 | 0.5 vCPU / 1 GB | 2 / 2 / 6 | `critical` queue depth |
| worker-default | `default` | 4 | 1 vCPU / 2 GB | 2 / 2 / 8 | `default` queue depth and oldest outbox age |
| worker-ai | `ai` | 3 | 1 vCPU / 2 GB | 1 / 1 / 4 | `ai` queue depth |
| worker-ingest | `ingest` | 2 | 1 vCPU / 4 GB | 1 / 1 / 3 | `ingest` queue depth |
| beat | none | n/a | 0.25 vCPU / 0.5 GB | **1 / 1 / 1** | never |

Concurrency numbers are starting values. Prefork children each hold the app imports (about 250 to 400 MB, unmeasured): REQUIRES LOAD TESTING for memory.

**Beat safely:** one ECS service, `desiredCount=1`, no autoscaling, `deploymentConfiguration.minimumHealthyPercent=0`, `maximumPercent=100` so a deploy **stops the old task before starting the new one** (never two at once). Its schedule file is in `/tmp` and is disposable. Alarm if the `outbox.relay` heartbeat metric stops for 3 minutes. If the beat is down, nothing breaks instantly (the relay stops, emails and analytics queue in PostgreSQL), which is the benefit of the outbox. A 60 s gap at a deploy is acceptable.

**Graceful shutdown:** `stopTimeout=120` (the Fargate maximum) so warm shutdown finishes short tasks; `initProcessEnabled=true` to reap prefork children.

---

## 7. Test-series concurrency design

| Phase of an exam | Danger | Existing protection (verified in code) | What to add |
|---|---|---|---|
| Everyone opens the test page | 10k `GET /tests/{id}` | Entitlement check per call | Cache the test detail (immutable once published) |
| **Start at T0** | Thundering herd on one test; DB reads the same rows 10k times; big uncompressed payloads; image requests | Per-user advisory lock, partial unique index (resume instead of duplicate), `START_RULE` 20/min | **Pre-scale API before T0** (scheduled scaling, section 10); **cache the question set with single-flight and warm it before T0 (C8)**; gzip (C9); media from S3 not the API (C1); **client-side random delay of 0 to 20 s before the first start request** (frontend) |
| Answering | 1,000 to 1,600 saves per second | Guarded upsert, `client_seq` wins, FOR SHARE vs submit, 240/min per user | Per-IP floor (C7); measure the three-checkout overhead (C15) |
| **Submit at the deadline** | 10k submits within seconds; row lock contention is per attempt (none across users) | Idempotent UPDATE … WHERE status='in_progress'; sweeper at deadline + 15 s grace; scoring in-transaction | Client submit jitter of 0 to 10 s when the timer ends (frontend); outbox relay batch (C11); sweeper batch (C16) |
| After submit | Analytics for 10k attempts, recommendation bumps | Outbox, idempotent consumers, `claim_message` receipts | Worker-default sized so 10k analytics events drain in minutes, alarmed on outbox age |
| Duplicate submissions | | Idempotent (second submit returns the stored result) | none |
| Race conditions | | Covered by the concurrency catalogue (#9, #10, #11) with 20-way tests | Re-run at 1,000-way in staging |
| Lock contention | | Locks are per user or per attempt; no global counters on this path | Check `pg_locks` waits in scenario 6 and 7 |
| Result and rank | | None found | Do not add a live rank query |

---

## 8. VPC

| Item | Production | Staging |
|---|---|---|
| VPC CIDR | `10.20.0.0/16` | `10.10.0.0/16` (non-overlapping, so peering is possible later) |
| Public subnets (ALB, NAT) | `10.20.0.0/24` (a), `10.20.1.0/24` (b) | `10.10.0.0/24`, `10.10.1.0/24` |
| Private app subnets (Fargate) | `10.20.16.0/20` (a), `10.20.32.0/20` (b) | `10.10.16.0/22`, `10.10.32.0/22` |
| Private data subnets (RDS, Redis) | `10.20.64.0/24` (a), `10.20.65.0/24` (b) | same pattern |
| Spare | `10.20.128.0/17` kept free for AZ-c and future | |
| Route tables | public: 0.0.0.0/0 → IGW. app-a: 0.0.0.0/0 → NAT-a. app-b → NAT-b (production). data: **no default route** | one NAT |
| Gateway endpoint | **S3** (free). Also carries ECR image layers | same |
| Interface endpoints | none at launch (each is about $7 per month per AZ). Add `ecr.*`, `logs`, `secretsmanager`, `bedrock-runtime` only if NAT data cost shows they pay for themselves | |
| DB subnet group | the two data subnets | |
| ElastiCache subnet group | the same two | |
| IPv6 | off | |

Fargate uses one IP per task in awsvpc mode; `/20` per AZ is 4,091 addresses, far more than 80 tasks plus rolling overlap.

### NAT: one or two?

The tasks need outbound internet for Bedrock (until an endpoint is added), Razorpay, Google JWKS, Resend, FCM, Wikipedia, and ClamAV signature updates.

- **One NAT:** about $41 per month, but if its AZ fails, tasks in the other AZ lose all outbound access: no Google sign-in verification, no payments, no email, no AI. Test taking (RDS, Redis in-VPC) would continue.
- **Two NATs (one per AZ, each AZ routes to its own):** about $82 per month plus data. Removes the cross-AZ dependency and the cross-AZ data charge.
- **Decision:** staging 1, **production 2**. A 10k-student exam is exactly when a payment or sign-in outage is unacceptable, and $41 per month is cheaper than the incident.

### Security groups

| SG | Inbound | Outbound |
|---|---|---|
| `alb` | 443 and 80 from 0.0.0.0/0 (80 only to redirect) | 8000 to `api` |
| `api` | 8000 from `alb` | all (to NAT, data tier, clamav) |
| `worker` (all worker services, beat, migrate) | none | all |
| `clamav` | 3310 from `api` and `worker` | all (freshclam via NAT) |
| `rds` | 5432 from `api`, `worker` | none |
| `redis` | 6379 from `api`, `worker` | none |

No bastion. Break-glass access is ECS Exec into a task or a one-off `psql` task, with CloudTrail on.

---

## 9. ECS

### 9.1 API service

| Setting | Value |
|---|---|
| Launch | Fargate, Linux/X86_64, platform 1.4.0 |
| Task | **1 vCPU, 2 GB** (one asyncio process per vCPU; 2 GB covers a 200 MB video upload plus a 50 MB PDF buffered; REQUIRES LOAD TESTING for real memory) |
| Container | image `…/shikshag/backend:sha-<gitsha>`, port 8000, `readonlyRootFilesystem`, user 10001, `initProcessEnabled`, `stopTimeout=30` |
| Command | `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log --timeout-keep-alive 75 --timeout-graceful-shutdown 25 --limit-concurrency 200` |
| Container health check | existing `/health/live` |
| ALB target group | HTTP 8000, health `GET /health/live`, interval 15 s, timeout 5 s, healthy 2, unhealthy 3, **deregistration delay 30 s**, slow start 30 s |
| ALB attributes | idle timeout 60 s, HTTP/2 on, `drop_invalid_header_fields` on, access logs to S3 (staging and production) |
| Count | **min 4 (2 per AZ), normal 4 to 6, max 40** (REQUIRES LOAD TESTING) |
| Deployment | rolling, `minimumHealthyPercent=100`, `maximumPercent=150`, **circuit breaker with rollback on**. 150 rather than 200 keeps the connection ceiling bounded (11) |
| Logging | `awslogs` to `/shikshag/<env>/api`, retention 30 days (14 in staging) |
| Environment | `ENV`, `PROCESS_ROLE=api`, `CORS_ORIGINS`, `FRONTEND_URL`, `TRUSTED_PROXY_HOPS=1`, `AWS_REGION`, `AWS_BEDROCK_REGION`, `LLM_MODEL_*`, `API_DB_POOL_SIZE=5`, `API_DB_MAX_OVERFLOW=5`, `CLAMAV_HOST`, `UPLOAD_SCAN_REQUIRED=true`, `STORAGE_BACKEND=s3`, `STORAGE_S3_BUCKET`, `GOOGLE_CLIENT_ID`, `NOTIFICATION_FROM_EMAIL`, `EMAIL_PROVIDER=resend`, `PUSH_*`, `RAZORPAY_KEY_ID` |
| Secrets | section 16 |

`TRUSTED_PROXY_HOPS=1`: the ALB appends the client address to `X-Forwarded-For`, so the last entry is the real client (`client_ip` takes `parts[-hops]`). If CloudFront or WAF-in-front-proxies are ever added, this becomes 2. Verify with a request from two networks (checklist 3.3).

### 9.2 Why 1 vCPU with one process

A second uvicorn worker in the same task would share the one vCPU. With an I/O-bound async service the process runs at 100 % CPU of one core before it runs out of anything else, so the scaling unit should be a 1-vCPU task. A 2-vCPU task with 2 workers has the same throughput per vCPU, a bigger blast radius, a larger connection pool (2×10 instead of 1×10 per task) and coarser autoscaling steps. Not recommended.

### 9.3 Fargate vs EC2 (answer in the table above)

Fargate costs about 20 to 30 % more per vCPU than the equivalent EC2 at full utilisation. At a floor of 4 to 6 API tasks that is tens of dollars per month, while EC2 would add cluster capacity providers, AMI patching, and slow scale-out (an instance must start before a task). Revisit only if the sustained floor exceeds about 20 tasks for months.

---

## 10. API autoscaling

| Item | Setting |
|---|---|
| Primary policy | **Target tracking on service average CPU = 50 %** (CPU is the true limit for a one-process async service) |
| Secondary | `ALBRequestCountPerTarget` target-tracking **after** the load test gives the per-task RPS at 50 % CPU; until then do not guess a number. Latency alone is a poor trigger (it rises after saturation) |
| Memory | Alarm only (85 %), not a scaling signal |
| Scale-out cooldown | 60 s. Scale-in cooldown 600 s, one step at a time (scale-in is cheap to postpone, expensive to get wrong during a timed test) |
| Min / normal / max | 4 / 4 to 6 / 40 |
| **Scheduled scaling** | Raise **min capacity** 15 minutes before each scheduled test according to expected takers, lower it 60 minutes after the deadline. Driven from the tests table (`available_from`) by a small EventBridge-scheduled job or manually from the runbook at first. Reason: target tracking reacts after the CPU metric moves (about 1 to 3 minutes) and a Fargate task then needs about 1 to 2 minutes to pull, start and pass health checks, so a step spike from zero to 1,000 RPS cannot be met reactively |
| Deployment capacity | Never deploy during an exam window (a GitHub environment rule and a calendar check) |

Traffic levels (every figure REQUIRES LOAD TESTING; they only show how to read the load test):

| Level | Assumed RPS | Rough API tasks if one task ≈ 100 to 250 RPS at 50 % CPU |
|---|---|---|
| Normal | 20 to 100 | 4 (the floor) |
| 2× | 40 to 200 | 4 to 6 |
| 5× | 100 to 500 | 6 to 12 |
| Sudden spike | 0 to 1,500 in 30 s | pre-scaled to 16 to 24 |
| 10k test-takers | 800 to 1,600 | 14 to 32, cap 40 |

---

## 11. Database connection capacity (the calculation)

**Ceiling = Σ over processes of (pool_size + max_overflow).** Starting settings and the worst case at maximum scale:

| Group | Tasks (max) | Processes per task | Ceiling per process | Total |
|---|---:|---:|---:|---:|
| api | 40 | 1 | 5 + 5 = 10 | 400 |
| worker-critical | 6 | 2 | 2 + 1 = 3 | 36 |
| worker-default | 8 | 4 | 3 | 96 |
| worker-ai | 4 | 3 | 3 | 36 |
| worker-ingest | 3 | 2 | 3 | 18 |
| migrate, operators, monitoring | | | | about 30 |
| **Total ceiling** | | | | **about 616** |
| During an API rolling deploy at `maximumPercent=150` (api up to 60) | | | | about 816 |

RDS default `max_connections` is `LEAST(DBInstanceClassMemory / 9,531,392, 5000)`: about 900 on an 8 GiB instance, about 1,800 on 16 GiB, about 3,600 on 32 GiB. So **`db.m7g.large` is too tight at maximum scale plus a deploy; `db.m7g.xlarge` is not.** That is a reason to size the 10k validation on 16 GiB or more, and to forbid deploys during exams.

**The ceiling is not the load.** By Little's law, connections busy at one instant = checkouts per second × hold time. At 1,250 saves per second × 3 checkouts × about 4 ms = **about 15 busy connections across the whole fleet**. The pool is a safety limit, not a throughput setting.

**Why raising `pool_size` and `max_overflow` makes it worse at scale:**

1. Throughput of PostgreSQL does not rise with more active backends past roughly 2 to 4 times its vCPUs; beyond that, context switching, lock queues and cache pressure make **every** query slower.
2. A pool that is too large hides a slow query: requests pile into the database instead of failing fast, latency climbs for everyone, and the retry storm from clients multiplies it.
3. Each backend costs memory (about 5 to 10 MB plus `work_mem` per sort), and the multiplication by task count is silent: doubling the pool doubles the ceiling for every task you add later.
4. A small pool with `pool_timeout=3 s` turns overload into a quick 503 with `Retry-After`, which the autosave client already handles with backoff. That is the correct failure mode for an exam.

**Recommendation:** keep `API_DB_POOL_SIZE=5`, `API_DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT_SECONDS=3`, `DB_POOL_RECYCLE_SECONDS=1800`, `pool_pre_ping=True` (needed after Multi-AZ failover); keep worker pools at 2 + 1. Raise only if the load test shows pool-timeout 503s **while** DB CPU and active connections are low (which would mean latency per checkout, not capacity, is the problem). Use RDS default `max_connections`; alarm at 70 %.

**RDS Proxy or PgBouncer?** Not needed at launch: the ceiling (about 620) fits under 1,800, connections are long-lived and pooled, and a proxy adds latency, a failure domain and cost. Two code facts make RDS Proxy a bad fit as it stands: the `options=-c statement_timeout=…` startup parameter pins every session (F4), and psycopg3 server-side prepared statements pin too. If a proxy is ever needed, first move the timeouts to `ALTER ROLE … SET`, set `prepare_threshold=None`, and re-test. **Trigger to revisit:** ceiling above 70 % of `max_connections` at maximum scale, or reconnect storms after failover that the pool cannot absorb.

---

## 12. RDS PostgreSQL

| Setting | Staging | Production (launch) | Production (10k validation, REQUIRES LOAD TESTING) |
|---|---|---|---|
| Engine | PostgreSQL 17 (pgvector, `pg_trgm`, `btree_gist`, `pg_stat_statements`) | same | same |
| Class | `db.t4g.medium` (2 vCPU, 4 GB) | `db.m7g.large` (2 vCPU, 8 GB) | **`db.m7g.xlarge` (4 vCPU, 16 GB)**, step to `2xlarge` if CPU > 60 % |
| Multi-AZ | no | **yes** | yes |
| Storage | gp3, 50 GB | gp3, 100 GB, autoscale to 500 GB | gp3, 200 GB, 6,000 IOPS, 250 MB/s |
| Encryption | KMS | KMS | KMS |
| Backups | 7 days | **14 days**, PITR on, copy to another region after paying students exist | same |
| Monitoring | Enhanced 60 s, Performance Insights 7 days (free tier) | same, PI on | same |
| Parameter group | `rds.force_ssl=1`, `shared_preload_libraries` includes `pg_stat_statements`, `log_min_duration_statement=250`, `log_lock_waits=on`, `deadlock_timeout=1s`, `track_io_timing=on`, `idle_in_transaction_session_timeout` set by the app | same | same, `random_page_cost` stays 1.1 on gp3 |
| Protection | | deletion protection on, final snapshot required, auto minor version upgrade in a maintenance window | |
| Roles | master (Secrets Manager managed), `shikshag_migrator` (owns objects), `shikshag_app` (DML only, `ALTER DEFAULT PRIVILEGES`) | same | same |

One-time bootstrap with the master user, before the first migration: `CREATE EXTENSION pg_trgm, btree_gist, vector, pg_stat_statements;` and create the two roles (C14).

**Scaling path, in this order:** (1) read `pg_stat_statements`, fix slow or high-total-time queries; (2) indexes, and `EXPLAIN (ANALYZE, BUFFERS)` for the start, save, submit and result queries; (3) cut round trips (C8, C15); (4) vertical scale; (5) a read replica, **only** with code that routes reads (there is a single `DATABASE_URL` today, so this is real work, which is why it is last but one); (6) partition `attempt_answers` and `attempt_topic_stats` by time or hash when a table passes about 100 million rows (10k takers × 100 answers = 1 M rows per big test); (7) nothing else. **No sharding:** there is no requirement and one primary on a 16 to 64 GiB instance handles the write rate this product can plausibly reach.

---

## 13. FastAPI server configuration

Keep `uvicorn[standard]` (uvloop and httptools are in). Workers per container: 1. Memory per task 2 GB, CPU 1 vCPU. Keep-alive 75 s (longer than the ALB's 60 s). Graceful shutdown 25 s (ALB deregistration 30 s, task `stopTimeout` 30 s). `--no-access-log` stays (the app writes its own structured line; see C18). Health endpoint for the ALB and ECS: `/health/live`. `/health/ready` is for deploy smoke tests and external monitoring only (F6).

Argon2: each hash takes the default thread-pool slot and about 19 MiB. A login storm at one task is bounded by threads (min(32, vCPU + 4) = 5 on 1 vCPU), so logins queue rather than blow memory, but they do compete for the one vCPU. Test scenario "10,000 users log in around T0" separately; tokens last 15 minutes, so a sign-in wave before an exam is plausible.

---

## 14. ECR and images

| Item | Decision |
|---|---|
| Repositories | one: `shikshag/backend` per account (one image runs all roles) |
| Tags | **`sha-<12 char git sha>` only for deploys**, plus optional `v1.4.0` release tags. **Tag immutability ON.** No `latest`, and no mutable environment tags (`staging`, `prod`) because immutability forbids moving them. The environment is recorded by which task definition revision references which image digest |
| Scanning | ECR scan on push (basic; enhanced if budget) **and** Trivy in CI blocking on fixable HIGH/CRITICAL |
| Lifecycle | keep the last 30 `sha-*` images, expire untagged after 7 days; never expire an image referenced by an active task definition (keep `v*` tags for 1 year) |
| Platform | linux/amd64 first |
| Signing | optional later (cosign) |

---

## 15. CI/CD (GitHub Actions)

AWS auth with **GitHub OIDC** (no stored keys), one IAM role per environment. GitHub Environments: `staging` (no reviewers), `production` (required reviewers, a deployment window rule).

```
PR:       lint+mypy+import-linter -> tests (PG+Redis services, already in ci.yml) -> docker build (no push) -> trivy
main:     same -> build amd64 -> trivy -> push ECR sha-<sha>
          -> deploy staging:   snapshot not needed
                               run migrate task (ecs run-task, wait, assert exit 0)
                               update beat (stop-then-start) -> workers -> api (wait-for-stability)
                               smoke: /health/ready, public routes, synthetic sign-in + start/save/submit with a test student
          -> manual approval (production environment)
          -> deploy production: RDS snapshot -> migrate -> beat -> workers -> api (circuit breaker rollback)
                               smoke -> 10 min error-rate watch (alarm state check) -> done
Rollback: ECS circuit breaker auto-rolls the service; manual = redeploy the previous task definition revision.
          Migrations are additive first (runbook), so code rollback is safe. DB rollback = forward fix.
```

The migrate task uses the same image with `command: ["alembic","upgrade","head"]`, `PROCESS_ROLE=migrate`, the migrator role secret, and `essential: true`. The order (migrate, then beat and workers, then api) is the one in `docs/RUNBOOK.md`.

---

## 16. Secrets and configuration

| Kind | Items | Where |
|---|---|---|
| Secrets Manager (injected through the task definition `secrets`, `valueFrom` ARN with a JSON key) | `DATABASE_URL` (app role), a separate migrator `DATABASE_URL`, `REDIS_URL` (with AUTH token, `rediss://`), `JWT_SECRET_KEY`, `METRICS_TOKEN`, `RESEND_API_KEY`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `FCM_SERVICE_ACCOUNT_JSON` | One secret per item (about 9, about $4 per month). The **execution** role reads them; the application never calls Secrets Manager |
| Plain environment | `ENV`, `CORS_ORIGINS`, `FRONTEND_URL`, `GOOGLE_CLIENT_ID`, `RAZORPAY_KEY_ID`, regions, model ids, pool sizes, limits, `CLAMAV_HOST`, bucket names, `TRUSTED_PROXY_HOPS` | In the task definition from Terraform variables |
| Never | `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (roles), any key in the image, `.env` | `.dockerignore` already excludes `.env`; `.gitleaks.toml` exists |

Rotation follows `docs/RUNBOOK.md`. Rotating a secret needs a new deployment (ECS reads secrets at task start). Set the secrets' recovery window to 30 days. **Pending owner action:** rotate the Firebase key that was pasted in a chat (checklist 2.1) before it is put in Secrets Manager.

---

## 17. Security

- **Network:** private tasks, RDS and Redis; security groups in section 8; no public IPs on tasks; S3 reached through the gateway endpoint.
- **IAM:** (a) *execution role*: ECR pull, log write, `secretsmanager:GetSecretValue` on the listed ARNs, `kms:Decrypt`; (b) *task role api*: S3 `Get/Put/Delete` on the uploads prefix, `bedrock:InvokeModel*` on the Nova and Titan model ARNs **and the `apac.` inference profile ARNs and the foundation-model ARNs in every region the profile routes to** (a common cause of AccessDenied), `cloudwatch:PutMetricData`; (c) *task role worker*: same S3 and Bedrock; (d) *beat*: metrics only; (e) *GitHub deploy role*: ECR push, `ecs:RegisterTaskDefinition/UpdateService/RunTask`, `iam:PassRole` limited to the task and execution roles.
- **TLS:** ACM certificate, listener 443 with `ELBSecurityPolicy-TLS13-1-2-2021-06`, 80 redirects to 443, RDS `rds.force_ssl`, Redis in-transit encryption. HSTS is the website's job; add it on the API response too.
- **CORS:** explicit https origins (already enforced at start).
- **Rate limiting:** application GCRA stays (it fails open if Redis is down: that is the reason WAF exists below).
- **JWT:** 15 min access, rotating refresh with reuse detection, revocation list; `JWT_SECRET_KEY` at least 32 chars (enforced).
- **Containers:** non-root user 10001, read-only root filesystem, no secrets in the image, ECR scan plus Trivy.
- **Uploads:** magic-byte checks and ClamAV, fail closed (already built).
- **Audit:** CloudTrail on in the account, ECS Exec logged.

**WAF: required?** Not for the application to work. **Recommended for production before public launch,** because (1) the app's rate limits run after we have paid the CPU to reach them and fail open when Redis is down, (2) the public endpoints are sign-in, register, password reset and a payment webhook, which are the usual credential-stuffing targets, (3) it is cheap (about $5 for the web ACL, $1 per rule, $0.60 per million requests). Start with: one **rate-based rule per IP** (for example 2,000 per 5 minutes with a lower one for `/auth/*`), the AWS IP-reputation managed list, and the Core rule set in **count mode first**; exempt `/api/v1/payments/webhooks/razorpay` from body-inspecting rules. Not in staging, not in dev. Revisit the per-IP value together with C7 (shared campus addresses).

**CloudFront: required?** No, for the API. It would add a second proxy hop (`TRUSTED_PROXY_HOPS=2`), cache nothing useful, and change how the Razorpay webhook body is seen. Yes, later, for question media and lecture video (ADR 007).

---

## 18. Observability

**Decision for launch:** use native AWS signals plus logs, not a Prometheus stack (F10). The in-app `/metrics` endpoint stays available for a later ADOT collector sidecar if the team wants Grafana.

| Source | How |
|---|---|
| App latency percentiles per route | CloudWatch Logs Insights over the JSON `http.request` lines (`route`, `status`, `duration_ms`); metric filters for 5xx and for `pool` timeouts and `rate_limit.unavailable_fail_open`; dashboards from saved queries |
| Whole-service latency | ALB `TargetResponseTime` with p50, p95, p99 statistics |
| ECS | Container Insights (CPU, memory, running task count, restarts) |
| RDS | CloudWatch metrics, Enhanced Monitoring, Performance Insights, log export of `postgresql` (slow queries, lock waits, deadlocks) |
| Redis | ElastiCache metrics (EngineCPU, DatabaseMemoryUsagePercentage, Evictions, CacheHitRate, CurrConnections, ReplicationLag) |
| Queues and outbox | the custom metrics from C5 |
| Synthetic | an external uptime check on `/health/ready` (Route 53 health check or a free external service) |

### Alarms

| Alarm | Threshold | Severity |
|---|---|---|
| ALB 5xx rate | > 1 % for 5 min | page |
| ALB target 5xx | > 20 in 1 min | page |
| ALB p95 `TargetResponseTime` | > 1 s for 5 min | warn |
| `UnHealthyHostCount` | > 0 for 5 min | page |
| `HealthyHostCount` | < 2 | page |
| ECS API CPU | > 85 % for 10 min (means scaling is at max or lagging) | page |
| ECS memory (any service) | > 85 % | warn |
| Running tasks < desired | 5 min | page |
| RDS CPU | > 80 % for 10 min | page |
| RDS connections | > 70 % of `max_connections` | warn |
| RDS FreeableMemory | < 1 GB | warn |
| RDS FreeStorageSpace | < 20 % | warn |
| RDS Read/Write latency | > 20 ms for 5 min | warn |
| RDS deadlocks and lock waits | any `deadlock detected` log | warn |
| RDS failover event | any | notify |
| Redis EngineCPU | > 70 % | warn |
| Redis memory | > 65 % (policy is `noeviction`) | page |
| Redis evictions | > 0 | page (means policy changed) |
| Redis CPU credits (t4g only) | low | warn |
| Queue depth `critical` | > 200 for 5 min | page |
| Queue depth `default` | > 2,000 for 15 min | warn |
| Oldest pending outbox event | > 60 s | warn, > 300 s page |
| Failed outbox events | > 0 | warn |
| Beat heartbeat missing | 3 min | page |
| Expired-open attempts backlog | > 500 | warn |
| ClamAV service down | any | warn |
| `UPLOAD` refusals `scan_unavailable` | any | warn |
| Billing | 80 % and 100 % of budget | notify |

---

## 19. Load-testing plan

**Tool:** **k6**, run from several load-generator tasks (Fargate or EC2) **in the same region**, not from a laptop. 10,000 virtual users need about 4 to 8 generators; Locust works but needs more processes for the same load. The existing `scripts/load_test.py` (GETs only) stays as a smoke check.

**Environment:** a staging that matches production **in shape** (Multi-AZ RDS and Redis at the production class for runs 4 to 8) with a **separate** short-lived capacity stack so staging is not disturbed. Seed 10,000 student accounts and entitlements for the test; mint tokens just before each run (tokens last 15 min; the login path is tested in its own scenario because Argon2 would otherwise dominate). For capacity runs set `BASELINE_LIMIT_PER_IP` to 0; run one separate pass **with** the limits on to prove 429 handling and C7. Bedrock is called for real in scenario 8 at a small scale only, otherwise stubbed, to avoid cost and quota effects.

| # | Scenario | Shape | Measure |
|---|---|---|---|
| 1 | 100 concurrent users | mixed journey: catalog, dashboard, practice, 1 test | baseline p50/p95/p99, error rate |
| 2 | 1,000 concurrent | same | where each tier's CPU sits |
| 3 | 5,000 concurrent | same | first scaling events, pool waits |
| 4 | 10,000 concurrent (profile 1, browsing) | ramp 10 min, hold 20 min | sustained RPS, scaling behaviour |
| 5 | Sudden spike | 0 → 3,000 VUs in 30 s, then 0 → 10,000 in 60 s, with and without scheduled pre-scaling | 5xx, 503 from pool, ALB 5xx vs target 5xx, time to healthy capacity |
| 6 | **10,000 start the same test** | all start within 20 s, then with 0 to 20 s jitter | DB CPU, start p99, Redis CPU, cache stampede (cache miss count), image requests, egress GB |
| 7 | **10,000 test-takers saving then submitting** | 8 s save cadence for 30 min, then all submit within 10 s | save p99, pool timeouts, WAL and IOPS, lock waits, outbox lag, queue drain time, **zero lost or double-scored attempts** |
| 8 | Heavy background | 500 AI practice jobs + 20 PDF OCR + 10k analytics events at once, with a live exam running | `critical` queue latency stays under 10 s, API unaffected, Bedrock throttling behaviour, semaphore |
| 9 | Login wave | 10,000 sign-ins in 5 minutes | CPU on API, p99 login, 429 rate |
| 10 | Soak | scenario 7 profile, 4 hours | memory growth, connection growth, bloat, autovacuum |
| 11 | Failure drills during load | kill 1 AZ's tasks, RDS failover, Redis failover, stop beat | recovery time, errors, lost work |

### Pass/fail limits (to be agreed; proposed)

| Metric | Limit |
|---|---|
| 5xx rate | < 0.1 % (excluding intentional 429) |
| `PUT answers` p95 / p99 | < 300 ms / < 800 ms |
| `POST start` p95 / p99 | < 1.5 s / < 3 s |
| `POST submit` p95 / p99 | < 1 s / < 2.5 s |
| Public GET p95 | < 300 ms |
| Lost answers or double scores | **0** (reconciled by count after every run) |
| Pool-timeout 503s | 0 at steady state; tolerated only inside a spike under 60 s |
| API CPU at steady state | < 70 % at the planned task count |
| RDS CPU / connections / write latency | < 60 % / < 60 % of max / < 10 ms |
| Redis CPU / memory / evictions | < 50 % / < 60 % / 0 |
| Queue drain after a spike | `critical` < 60 s, `default` < 10 min, outbox age < 5 min |
| Recovery | AZ loss: no error spike > 60 s; RDS failover: < 3 min |

**Do not state "10k capable" until scenarios 6, 7, 10 and 11 pass on the production-shaped stack.**

---

## 20. Capacity plan

Starting values and ceilings, not measurements.

| Component | Initial (launch) | Normal | Peak (scheduled exam) | Maximum | Basis |
|---|---|---|---|---|---|
| API tasks | 4 | 4 to 6 | 16 to 24 | 40 | Min 2 per AZ for AZ-loss tolerance. Peak from 1,250 to 1,600 RPS ÷ assumed 100 to 250 RPS per task at 50 % CPU. REQUIRES LOAD TESTING |
| CPU per API task | 1 vCPU | 1 | 1 | 1 | One async process per vCPU |
| RAM per API task | 2 GB | 2 | 2 | 2 | Upload buffers (200 MB video, 50 MB PDF). REQUIRES LOAD TESTING for the baseline RSS |
| API workers per task | 1 | 1 | 1 | 1 | Section 9.2 |
| Celery services | critical 2, default 2, ai 1, ingest 1, beat 1 | same | critical 2, default 6 to 8 | critical 6, default 8, ai 4, ingest 3, beat 1 | Section 6. REQUIRES LOAD TESTING for drain times |
| Celery concurrency | 2 / 4 / 3 / 2 | same | same | same | Memory per child unmeasured |
| ClamAV | 1 task, 1 vCPU / 3 GB | 1 | 1 to 2 | 2 | Signature DB around 1.2 GB resident. A single task fails closed (uploads refused) while it restarts, a degradation not an outage |
| RDS | `m7g.large` Multi-AZ, gp3 100 GB | same | `m7g.xlarge` Multi-AZ | `m7g.2xlarge` | Connection ceiling (section 11) and write rate. REQUIRES LOAD TESTING |
| Redis | `t4g.medium` primary + replica | same | `m7g.large` + replica | `m7g.xlarge` | 6k ops/s is light; credit and failover safety |
| ALB | 1 | 1 | 1 (request AWS pre-warm for a known 10k event if the load test shows ALB-originated 503s) | 1 | LCUs scale automatically but not instantly |
| NAT | 2 | 2 | 2 | 2 | Section 8 |
| S3 | 1 uploads bucket | | | | Versioning on, lifecycle for temp uploads (1 day) |

---

## 21. Disaster recovery

| Asset | Mechanism | RPO | RTO |
|---|---|---|---|
| RDS, AZ failure | Multi-AZ synchronous standby, automatic failover | **0** | about 1 to 2 min |
| RDS, bad deploy or logical error | PITR (log shipping about every 5 min), 14 day retention; pre-migration snapshot in CI | **about 5 min** | 30 to 90 min (restore to a new instance, repoint the secret, redeploy). A decision for the owner (runbook) |
| RDS, region loss | Not covered at launch. Add cross-region snapshot copy once paying students exist | 24 h (when added) | many hours |
| Fargate tasks | Services replace failed tasks; redeploy from ECR | 0 (stateless) | minutes |
| ECR images | Lifecycle keeps 30 releases; enable cross-region replication later | n/a | minutes |
| Redis | Multi-AZ failover; contents rebuildable; outbox and sweepers recreate lost jobs | n/a | 30 to 60 s failover, cold cache minutes |
| S3 uploads | Versioning on, replication later | near 0 | minutes |
| Secrets | Secrets Manager (regional, replicated across AZ), 30 day recovery window; the inventory (names, not values) lives in the repo; values in the owner's password manager | 0 | minutes |
| Terraform state | S3 with versioning and native locking | 0 | minutes |

Initial targets: **RPO 5 minutes, RTO 15 minutes for an AZ failure, RTO about 1 to 2 hours for a data-corruption restore.** Run the restore drill (`scripts/backup_restore_drill.sh` or the managed equivalent) on staging before launch and monthly.

---

## 22. Cost estimate (monthly, USD, approximate `ap-south-1` list prices; excludes Bedrock, Resend, Razorpay fees)

Fargate x86 about $0.0425 per vCPU-hour and $0.0047 per GB-hour: 1 vCPU/2 GB ≈ $38 per month; 0.5/1 ≈ $19; 1/4 ≈ $45; 0.25/0.5 ≈ $9.

| Item | Staging | Production (launch, HA) | Production at 10k concurrency (event days autoscaled) |
|---|---:|---:|---:|
| ECS (api + workers + beat + clamav) | 130 | 400 | 800 to 1,400 (API averages 8 to 12 tasks; a 24/7 floor of 40 tasks would add about $1,100) |
| RDS (instance + storage + PI) | 70 (t4g.medium) | 300 (m7g.large Multi-AZ, 100 GB) | 650 to 800 (m7g.xlarge Multi-AZ, 200 GB, provisioned IOPS) |
| Redis | 30 (t4g.small) | 100 to 130 (2 × t4g.medium, Valkey) | 270 (2 × m7g.large) |
| ALB (hours + LCU) | 20 | 25 | 40 to 80 |
| NAT (hours + data) | 45 (1) | 90 to 110 (2) | 110 to 180 |
| ECR | 2 | 3 | 5 |
| CloudWatch (logs, metrics, alarms, Container Insights) | 15 | 40 | 100 to 200 (logs dominate; sample 2xx lines) |
| Secrets Manager | 4 | 4 | 4 |
| Route 53 / ACM | 1 | 1 | 1 |
| WAF | 0 | 15 to 25 | 40 to 100 (per-request fee) |
| Data transfer out + S3 | 10 | 30 | 100 to 330 (compression and S3-served media matter) |
| **Total** | **about 330** | **about 1,000 to 1,150** | **about 2,200 to 3,500** |

- **Development:** $0. Keep dev on docker compose.
- **Staging** can drop to about $200 by scaling services to zero and stopping RDS outside working hours (a stopped RDS restarts after 7 days).
- **Cost-optimised production that is still safe** (about $650 to 800): keep Multi-AZ RDS and Redis replica, 1 NAT only if the owner accepts an outbound-internet SPOF (not recommended), merge worker-ai and worker-ingest at launch, 2 API tasks minimum instead of 4 (loses AZ-loss headroom for traffic spikes, acceptable before launch marketing), 1 ClamAV.
- **High-availability production** is the table's middle column.
- Savings later: Graviton (about 20 %), Fargate and RDS Savings Plans or Reserved Instances once the floor is proven (30 to 40 %).

---

## 23. Deployment phases

Each phase lists resources, dependencies, validation and rollback. "Tf" = Terraform.

| Phase | Do | Dependencies | Validate | Rollback |
|---|---|---|---|---|
| 1. Code readiness audit | This document; re-read the hook's flush condition; read the access path of every `Depends` on the attempt routes | none | The findings table (section 1) is accepted | n/a |
| 2. Fix scalability issues | C1 to C14, C18 to C20 in section 4, each with a test (storage adapter unit and integration tests against LocalStack or a real bucket; Celery TLS test; a concurrency test for the question-set cache single-flight) | 1 | `uv run pytest`, mypy, import-linter green; deployed-config validator tests extended | revert the commit |
| 3. Production Dockerfile | Keep multi-stage and non-root; add nothing new except `readonlyRootFilesystem` compatibility (`/tmp` writable), pin the base image digest, drop `/data/files`, optional split (C21) | 2 | `docker run --read-only --tmpfs /tmp` serves `/health/live`; image scan clean | previous tag |
| 4. PostgreSQL preparation | Bootstrap SQL (extensions, roles, grants), parameter group values, a rehearsal restore of the local dump into a scratch RDS | 3 | `alembic upgrade head` as the migrator on an empty RDS; `alembic current` equals head; the app role cannot DDL | drop the scratch instance |
| 5. Redis preparation | TLS and AUTH URL format, Celery TLS (C2), `max_connections` (C6), memory policy documented | 2 | A worker and API connect to a TLS Redis with a token | n/a |
| 6. ECR | Tf: repository, immutability, scanning, lifecycle; first manual push | 3 | `aws ecr describe-images` shows the digest; re-push of the same tag is refused | delete the test image |
| 7. VPC | Tf: VPC, 6 subnets, IGW, NAT per AZ, route tables, S3 gateway endpoint, flow logs to CloudWatch (staging only, 14 days) | accounts, region | Instances in a private subnet reach the internet via NAT but are unreachable inbound; data subnets have no default route | `terraform destroy` of the module |
| 8. Security groups and IAM | Tf: SGs (section 8), execution role, task roles, GitHub OIDC provider and roles | 7 | `terraform plan` clean; IAM Access Analyzer finds no public or wildcard grants; a deny test (task role cannot read another bucket) | revert the Tf |
| 9. RDS | Tf: subnet group, parameter group, instance, master secret; run phase 4 bootstrap | 7, 8 | Connect over TLS from a one-off task; `SHOW max_connections`; extensions present; PITR window shown | restore from snapshot, or destroy (staging) |
| 10. ElastiCache | Tf: subnet group, parameter group (`noeviction`), replication group, AUTH secret | 7, 8 | `PING` over TLS from a task; failover test in staging | destroy and recreate (contents are rebuildable) |
| 11. ECS cluster | Tf: cluster, Container Insights, log groups, Cloud Map namespace `shikshag.local` for ClamAV | 7 | Cluster active | destroy |
| 12. API service | Tf: task definition (section 9), service, target group, autoscaling (CPU 50 %), scheduled-scaling hooks; first the **migrate** task | 6, 9, 10, 11, S3 bucket | Task healthy on `/health/live`; `/health/ready` ok through the ALB; startup validator passes (any failure is printed in the logs and is the checklist) | `desiredCount=0`, previous revision |
| 13. Worker services | Tf: four worker services + beat (`min=0%`, `max=100%`) + clamav service; `inspect ping` health check | 12 | `celery inspect ping`; a `system.ping` outbox event round-trips; exactly one beat task; EICAR PDF refused as `unsafe_file` | scale the service to 0 |
| 14. ALB | Tf: ALB, listeners 80 (redirect) and 443, target group, attributes, access logs | 7, 8 | HTTP to HTTPS redirect; `curl -I` shows the TLS policy; unhealthy-host alarm fires when a task is stopped | detach the listener rule |
| 15. HTTPS, ACM, DNS | Request the ACM certificate (DNS validation), create `api.<domain>` (Route 53 alias, or CNAME at the existing DNS provider), set `FRONTEND_URL` and `CORS_ORIGINS`, register the Razorpay webhook URL | 14, a domain decision | `curl https://api.<domain>/health/ready`; the website's browser calls pass CORS; Razorpay "send test webhook" returns 200 with the body untouched | point DNS back |
| 16. Secrets Manager | Tf: secrets (values entered by the owner out of band), rotation notes, 30 day recovery | 8 | Task starts with all secrets; `git grep` for key patterns is empty | restore the secret version |
| 17. CloudWatch | Tf: dashboards, metric filters, alarms (section 18), SNS topic to email/phone, budget alarm; deploy C5 | 12, 13 | Force each alarm once in staging (stop a task, fill a queue) | disable the alarm |
| 18. CI/CD | Workflows: build, scan, push, deploy staging, approval, deploy production, smoke, rollback; GitHub environments | 6, 8, 12, 13 | A trivial change flows PR to staging end to end; a deliberately failing health check rolls back | revert the workflow |
| 19. Staging deployment | Full stack at staging size; seed catalog; create an admin; real Razorpay **test** keys (checklist 1.1 is owner-blocked); ClamAV; Resend; FCM | 1 to 18 | The launch checklist rows 3.1 to 3.8 turn Done; website pointed at staging passes its e2e | destroy the stack |
| 20. Load testing | Section 19 scenarios 1 to 11 on the capacity stack | 19 | Pass/fail table | n/a |
| 21. Performance tuning | Act on findings: indexes, C8, C9, C15, C16, pool, task sizes, Redis class, DB class; rerun the failed scenarios | 20 | Every limit in section 19 met | revert the tuning change |
| 22. Production deployment | Apply Tf to the production account at launch size; same pipeline with approval; pre-migration snapshot; DNS cutover; Razorpay live keys and webhook (the server refuses to start with test keys) | 21, owner items (checklist sections 1, 2, 5) | Smoke test; synthetic purchase with a live-mode micro-order and refund (owner); 10 minutes of error-rate watch | roll the service back; DNS back to maintenance page |
| 23. 10k validation | Run scenarios 5, 6, 7, 10, 11 on the production-shaped stack; then a scheduled real exam with pre-scaling and a human on the dashboard | 22 | All limits met **with evidence saved in `evals/reports/`** | scale-down plus feature flag (limit concurrent starts) |

---

## 24. Terraform

**Yes, use it from day one.** The first deployment will be rebuilt several times (staging then capacity stack then production). Click-built infrastructure cannot be repeated or reviewed. Use Terraform or OpenTofu, S3 backend with native locking (no DynamoDB table needed on current versions), one state per environment, GitHub OIDC for CI.

```
infra/
  modules/
    network/        VPC, subnets, route tables, NAT, S3 endpoint, flow logs
    security/       security groups
    iam/            execution role, task roles, GitHub OIDC roles
    ecr/            repository, lifecycle, scanning
    secrets/        secret shells (values entered out of band)
    rds/            subnet group, parameter group, instance, alarms
    redis/          subnet group, parameter group, replication group, alarms
    alb/            load balancer, listeners, target group, access logs
    ecs-cluster/    cluster, log groups, Cloud Map
    ecs-service/    ONE reusable module: task definition + service + autoscaling
                    (used for api, worker-critical/default/ai/ingest, beat, clamav)
    storage/        S3 buckets
    edge/           ACM, DNS records, WAF (production only)
    monitoring/     dashboards, metric filters, alarms, SNS, budgets
  environments/
    staging/        main.tf, variables.tfvars, backend.tf
    production/     main.tf, variables.tfvars, backend.tf
  README.md
```

Two changes from the layout in the request: **one reusable `ecs-service` module** instead of a monolithic `ecs/` (seven services share one shape), and **no `dev/` environment** (dev stays on docker compose). Add `ecr`, `secrets`, `storage`, `edge` modules. Terraform code is written after this architecture is accepted.

---

## 25. Final summary

### A. Recommended architecture

See section 3.

### B. Initial production configuration

| Component | Recommendation |
|---|---|
| ECS | Fargate, x86_64, one cluster, 7 services (api, 4 workers, beat, clamav) |
| API tasks | min 4, normal 4 to 6, max 40 (scheduled pre-scale before exams) |
| CPU / memory | API 1 vCPU / 2 GB; workers per section 6 |
| API workers per task | 1 uvicorn process |
| Celery workers | critical 2×2, default 2×4, ai 1×3, ingest 1×2; beat exactly 1 |
| RDS | PostgreSQL 17, `db.m7g.large` Multi-AZ, gp3 100 GB, 14 day PITR, PI on; `m7g.xlarge` for the 10k validation |
| Redis | Valkey/Redis 7, primary + replica Multi-AZ, `cache.t4g.medium`, `noeviction`, TLS + AUTH |
| ALB | one, 2 AZ, idle 60 s, health `/health/live`, TLS 1.3/1.2 |
| VPC | 10.20.0.0/16, 2 AZ, public / app / data tiers |
| NAT | 2 in production, 1 in staging; S3 gateway endpoint |
| Auto scaling | API target tracking CPU 50 % + scheduled; workers on queue depth |
| CloudWatch | Logs, Container Insights, ~30 alarms, custom queue and outbox metrics |
| WAF | small production-only web ACL (rate-based + reputation), count mode first |
| CloudFront | none for the API |
| Terraform | yes |

### C. Main scalability risks (ranked)

1. No S3 storage adapter (F1): the API cannot run on more than one task, and question images pass through it.
2. No measured capacity at all (F12): every size here is an assumption.
3. The start spike: the same large question set read and sent 10,000 times, uncompressed, with image requests through the API.
4. Reactive autoscaling is slower than a scheduled exam's step spike.
5. The submit spike: 10,000 scoring transactions at once and an outbox relay capped at 100 events per second.
6. Per-IP rate limit (1,200 per minute) will 429 shared campus or carrier addresses (F7).
7. Three connection checkouts and two Redis scripts of overhead per autosave request, multiplied by up to 1,600 RPS.
8. Connection ceiling during rolling deploys on a small RDS class (up to about 816).
9. Redis is both broker and security state under `noeviction`: a full Redis fails writes (memory alarm needed).
10. Beat is a single point (alarmed; the outbox makes a short gap harmless); ClamAV is a single point for uploads (fail-closed by design); tutor requests that can outlast the ALB idle timeout.

### D. What must be fixed before deployment

Section 4: C1 to C14 and C18 to C20; plus owner items: Firebase key rotation, Razorpay keys, domain decision, Resend domain.

### E. What must be load tested

Section 19: scenarios 5, 6, 7, 8, 9, 10, 11 are critical; 1 to 4 are the baseline.

### F. What we should NOT build yet

RDS Proxy, PgBouncer, read replicas, Aurora, sharding, CloudFront in front of the API, EKS or EC2 capacity, blue/green with CodeDeploy, service mesh, Amazon Managed Prometheus and Grafana, multi-region, DRM or MediaConvert (until ADR 007 is answered), a separate dev AWS environment, VPC interface endpoints.

### G. Exact deployment order

Fix code (C1 to C14) → production Dockerfile → bootstrap SQL and rehearsal restore → ECR → VPC → security groups and IAM → RDS → ElastiCache → ECS cluster → S3 bucket → migrate task → API service → worker and beat and ClamAV services → ALB → ACM and DNS → Secrets (values) → CloudWatch → CI/CD → **staging** end to end → load tests → tuning → production → 10k validation.

---

## 26. Updates after owner review (2026-10-05)

- **Autosave load is the high estimate.** `useAttemptSession.ts` skips a flush only when nothing is marked changed, but its 8 s timer first records time spent on the current question, which marks it changed. Every active student therefore sends one save about every 8 s (10,000 takers is about 1,250 saves per second). Sending time-spent only with real answer changes, or every 30 to 60 s, would cut the rate 4 to 7 times with no server change. Frontend decision for the owner.
- **DNS stays at Cloudflare** (`api.shikshakg.com`). No Route 53. ACM is validated by a CNAME added at Cloudflare. The API record must be **DNS only (grey cloud)** so the ALB is the only proxy and `TRUSTED_PROXY_HOPS=1` stays correct.
- **One shared AWS account** (110796371195, no Organization) that also hosts another project's production resources (`samarthya-prod-db`, `samarthya-media-prod`). Section 2's "separate accounts for staging and production" is therefore deferred: staging and production live in the same account in separate VPCs (10.10.0.0/16, 10.20.0.0/16), all names prefixed `shikshag-`, every root restricted by `allowed_account_ids`. Move production to its own account before public launch.
- **Terraform 1.9.8 is installed**, so state locking uses a DynamoDB table (native S3 locking needs 1.10).
- **Infrastructure code** is in `infra/` (see `infra/README.md`): validated, and `terraform plan` for staging shows 151 resources to add and none changed or destroyed. Not applied.
- **C1 (S3 storage) and C8 (question-set cache) are built** (2026-10-05).
  - *Storage:* `STORAGE_BACKEND=local|s3`, an `ObjectStorage` interface, `S3ObjectStorage` (boto3 in worker threads, task-role credentials, keys validated like the local backend). With S3, question images and lecture files get **direct presigned S3 URLs**, so the API never carries the bytes; `/files/{token}` redirects to a fresh presigned URL. Deployed settings now **refuse `local` storage**. The bucket has a CORS rule for the website and console origins (Terraform).
  - *Cache:* `modules/assessments/content_cache.py`. Starting or reloading an attempt reads the test's sections, questions, translations and media keys from a shared copy: process memory (15 s), then Redis (1 h), then PostgreSQL loaded **once** (single-flight inside a process and with a Redis lock across tasks). The database transaction ends before the cache is consulted, so a wait never holds a connection or the advisory lock. Per-student data (saved answers, deadline) is never cached, and media URLs are signed per request from cached storage keys. Question edits, status changes and image changes bump an epoch that retires every copy. Redis trouble fails open to the database. Metric: `shikshag_attempt_content_lookups_total{source=local|redis|loaded|waited|fallback|disabled}`.
  - *Not changed:* the 4-checkout-per-save overhead (C15), compression (C9), `GET /tests/{id}` detail caching. Measure first.
- **C2, C3 and C5 are built** (2026-10-05).
  - *C2:* the Celery app passes `broker_use_ssl` (certificate required) for a `rediss://` broker. Deployed settings also **refuse a non-TLS `REDIS_URL`**.
  - *C3:* deployed settings **refuse a `DATABASE_URL` without `sslmode=require`, `verify-ca` or `verify-full`** (the Terraform-generated URL already carries `require`).
  - *C5:* beat task `system.publish_metrics` every 60 s on the `critical` queue publishes `QueueDepth{Queue}`, `OutboxOldestAgeSeconds`, `OutboxFailed`, `ExpiredOpenAttempts` and `BeatHeartbeat` to CloudWatch namespace `Shikshag` (`CLOUDWATCH_METRICS_ENABLED=true` in AWS; locally it logs). These are exactly the metrics the Terraform alarms and the worker backlog-per-task autoscaling read.
  - *Known limit:* `OutboxFailed` counts with a capped scan of `outbox_events` (no index on `failed_at`); fine at one query a minute, add a partial index if the table grows very large.

---

## 27. Low-traffic launch profile (2026-10-06)

The owner found the earlier estimate too high. The USD 2,200 to 3,500 figure in section 22 is the **10,000-concurrent-user peak design**, not what today's traffic needs. Section 22's launch column (about USD 1,000) assumed two environments, Multi-AZ everywhere and two NAT gateways. For low traffic the stack is cut to what is needed to run safely, and each cut is reversible with one value.

### What changed (Terraform `environments/production`, 133 resources)

| Item | Before | Now | Why it is acceptable |
|---|---|---|---|
| Environments | staging and production | **one stack**, `ENV=staging` until launch, then `production` | A second copy of everything doubles the bill before there is anyone to protect |
| API | 4 to 40 tasks of 1 vCPU / 2 GB | **2 to 6 tasks of 0.5 vCPU / 2 GB** | Still one task per AZ; scales on CPU |
| Workers | four services | **one service, all four queues, on Fargate Spot** | Tasks are acked late and idempotent; the outbox keeps events; an interruption delays work by a minute or two |
| ClamAV | 1 vCPU / 3 GB | **0.5 vCPU / 2 GB on Spot** | Fails closed: uploads are refused while it restarts |
| Beat | 1 task | 1 task, on demand | Cheap, and must not vanish |
| Database | `m7g.large` Multi-AZ | **`db.t4g.small`, single AZ**, 30 GB, 7 days PITR | AZ loss means minutes of downtime, RPO about 5 minutes. **Turn Multi-AZ on before paying traffic** |
| Redis | 2 nodes `t4g.medium` | **1 node `cache.t4g.micro`** | Contents are rebuildable; the outbox re-creates lost jobs |
| NAT | 2 gateways | **none**: tasks in IGW-routed subnets with public IPs, inbound closed by security groups | Saves about 45 a month. RDS and Redis stay in subnets with no internet route |
| Container Insights | on | off | Costs per task; worker autoscaling is off anyway |
| WAF, CloudFront, read replica, RDS Proxy | not planned for launch | same | |

### Estimated monthly cost (USD, approximate `ap-south-1` list prices; excludes Bedrock, Resend, Razorpay)

| Item | Cost |
|---|---:|
| Load balancer (hours, 2 public IPs, light LCU) | 28 |
| API: 2 tasks, 0.5 vCPU / 2 GB | 45 |
| Worker on Spot (1 vCPU / 3 GB; about 12 to 15 at Spot prices) | 14 |
| ClamAV on Spot (0.5 vCPU / 2 GB) | 7 |
| Beat (0.25 vCPU / 0.5 GB) | 10 |
| Public IPv4 addresses on 5 tasks | 18 |
| RDS `t4g.small` single AZ, 30 GB, monitoring | 32 |
| ElastiCache `t4g.micro` (Valkey) | 10 |
| Secrets Manager (11 secrets) | 5 |
| CloudWatch logs and about 20 alarms | 8 |
| ECR, S3, private DNS, data transfer | 6 |
| **Total** | **about 180 to 220** |

Further savings if needed: one API task instead of two (about 26, but a task failure then means a brief outage); scale services to zero and stop RDS outside working hours while nobody uses the stack (RDS restarts itself after 7 days); AWS Savings Plans once the floor is steady.

### What this configuration does NOT give you

It is not the 10,000-concurrent design and must not be described as such. A single `t4g.small` database, 0.5 vCPU API tasks and one Spot worker are for a few hundred students at a time. Before a large scheduled exam, follow the growth table in `infra/README.md` and run the load tests in section 19.

### Security trade-offs of "no NAT"

Tasks hold public IPs but no security group admits inbound traffic except the load balancer to the API on port 8000. The weakness is a mistake in a security group rather than an open door by design, which is why the group rules live in Terraform. The database and Redis have no route to the internet at all.
