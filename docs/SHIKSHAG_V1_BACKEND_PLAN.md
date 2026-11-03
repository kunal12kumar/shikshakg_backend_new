# Shikshag V1 Backend — Architecture & Implementation Plan

| | |
|---|---|
| **Status** | Draft v1 — for review before implementation |
| **Date** | 2026-09-28 · revised 2026-09-29 (AI models → Nova Pro / Nova Lite / Titan V1, decision D7) |
| **Scope** | New backend, built from scratch at `C:\ShikshakG_organisation\shikshag_backend` |
| **Source of requirements** | "SHIKSHAG V1 — Master Backend Engineering & Architecture Prompt" (sections referenced as §N) |
| **Not in scope** | Anything from `QuizerAi_backend_org` (institutional LMS). It is used only as a source of *external service credentials* and as a reference for what **not** to carry over. |

> **One-line summary.** A modular-monolith FastAPI + PostgreSQL (pgvector) + Redis + Celery backend for a B2C, exam-specific prep platform. Purchases create **exam-scoped entitlements**. PostgreSQL is the source of truth for PYQs, pgvector handles semantic retrieval only, and AI questions are generated ahead of time into a **validated bank**. The database enforces invariants and every state transition is atomic and idempotent.

---

## Table of contents

1. [Decisions log](#1-decisions-log)
2. [Current state (workspace audit)](#2-current-state-workspace-audit)
3. [Target state](#3-target-state)
4. [Gap analysis](#4-gap-analysis)
5. [Conflicts found between the spec and existing artifacts](#5-conflicts-found-between-the-spec-and-existing-artifacts)
6. [Architecture](#6-architecture)
7. [Database plan](#7-database-plan)
8. [Concurrency & idempotency catalogue](#8-concurrency--idempotency-catalogue)
9. [Authorization & exam isolation](#9-authorization--exam-isolation)
10. [API plan](#10-api-plan)
11. [Commerce plan](#11-commerce-plan)
12. [AI / RAG plan](#12-ai--rag-plan)
13. [Performance intelligence & recommendations](#13-performance-intelligence--recommendations)
14. [Infrastructure, DevOps & observability](#14-infrastructure-devops--observability)
15. [Testing strategy](#15-testing-strategy)
16. [Implementation phases](#16-implementation-phases)
17. [Risk register](#17-risk-register)
18. [Open questions](#18-open-questions)
19. [Configuration inventory](#19-configuration-inventory)
20. [Frontend impact (for the frontend team)](#20-frontend-impact-for-the-frontend-team)

---

## 1. Decisions log

### 1.1 Confirmed by the product owner (2026-09-28)

| # | Decision | Consequence |
|---|---|---|
| D1 | **Clean `/api/v1/*` domain routes, QuizerAI-compatible auth payloads** | Auth request/response field names stay the same (`id_token`, `access_token`, `refresh_token`, `token_type`, `user{id,email,full_name,...}`), so the frontend's auth change is limited to the path prefix. Billing and quiz screens get rewired to the new product/entitlement APIs. |
| D2 | **Lecture video on S3 + CloudFront signed URLs** | Private S3 bucket and short-lived CloudFront signed URLs (or signed cookies for HLS), issued only after an entitlement check. No DRM in V1, so piracy protection is limited (see risk R16). |
| D3 | **Free tier = admin-flagged free previews + a small AI quota** | `is_free_preview` on tests, papers and lectures. AI generation is metered by quota counters: small for free users, larger for entitled users. Everything else requires an entitlement. |
| D4 | **PYQ data arrives as both JSON and PDF** | Phase 2a builds the validated JSON import (spec §16 format). Phase 2b adds a PDF → OCR/LLM extraction → **human review** → import pipeline. |
| D5 | **Sign-in methods: Google + email/password** | Google uses the GIS **ID-token** flow (already used by the frontend). Email/password uses the design's flow: register (name, email) → activation link → set password. |
| D6 | **Reuse external-service credentials from the old `.env`** | Carry over Google client ID, Razorpay (test), AWS/Bedrock/S3 and Resend. **Do not** reuse the old JWT `SECRET_KEY` (see §19), the database, or the Redis instance. |
| D7 | **AI models = the QuizerAI Bedrock set** (confirmed 2026-09-29): Amazon **Nova Pro** for quality-critical work, **Nova Lite** for latency-critical and judge work, **Titan Text Embeddings V1** (1536-d), all through `apac.` inference profiles in `ap-south-1` | LLM calls go through boto3's Bedrock **Converse API** (no Anthropic SDK). Route-to-model mapping is in §12.2. `apac.` profiles route across the APAC region group, which settles Q7. **Amended by the Phase 0 spike (2026-09-29):** Titan V1 is not offered in `ap-south-1`, so embeddings use **Titan Text Embeddings V2** (1024-d, in-region on-demand; confirmed by the owner, Q11). Nova cannot reliably emit Hindi inside JSON, so Hindi generation uses a tag-delimited text format (§12.2). |
| D8 | **AWS staging deferred** (confirmed 2026-09-29): Phase 1 is verified against the local Docker stack; the frontend integrates with `http://localhost:8020`. Staging gets its own step before launch hardening. | Avoids ~$100–200/month of AWS cost before anything needs it. Terraform is not written yet. |
| D9 | **Consent is recorded only when the client sends it** (2026-09-29): the current register form and Google button collect no terms acceptance, so `accept_terms` is optional and a consent row is stored only when it is `true`. | Recording consent the UI never asked for would be fabricated evidence (DPDP). The frontend must add the checkbox (§20). |
| D10 | **Interim PYQ access until commerce exists** (Phase 2a, 2026-09-29): staff see every published PYQ; everyone else studies only questions from papers flagged `is_free_preview`. Paper lists stay public. | `app/modules/questions/access.py::pyq_access(session, user, exam_id)`. Phase 3 replaces its body with the TEST_SERIES entitlement check; no caller changes. Responses carry `access: "full" \| "free_preview"` so the frontend can show an unlock prompt. |
| D11 | **Student reports pull a question back into review, never retire it** (Phase 2a): at `QUESTION_REPORT_REVIEW_THRESHOLD` (default 5) open reports, a published question moves to `in_review` (hidden from students) until staff fix or re-publish it. | Reversible and harder to abuse than auto-retirement. The transition happens exactly once under concurrent reports (conditional UPDATE, tested with 12 parallel reports). |
| D12 | **One catalog exam per recruiting body** (2026-09-30): "BSSC Exams" is one exam; each sitting (BSSC Auditor, 07.10.2012) is a paper under it. | Keeps the student-facing exam list short. Papers are grouped by (exam, date, shift, printed name), so two recruitments on one day stay separate papers. |
| D13 | **Shared PYQ pools** (2026-09-30): admins group exams that share general-studies PYQs (seeded: BPSC + BSSC + Bihar Police, general-studies subjects only). | A question is stored once, under the exam it was really asked in, and appears for every pooled exam with its true source (`source` in the API). `pyq_pools`, `pyq_pool_exams`, `pyq_pool_subjects`; the read path runs one ordered index scan per exam in scope and merges them. |
| D14 | **Compilation PYQs may have no original number, and their papers are marked partial** (2026-09-30): `exam_papers.is_partial`, mirrored on `questions.paper_is_partial` by the composite FK. | A book gives the exam and date but not the question's number in the real paper. Partial papers never claim a question count, list in import order, and the database refuses to mark one complete while any of its questions lacks a number. Phase 4 must not build a "full paper" test from a partial paper. |

### 1.2 Architectural decisions made in this plan (with rationale)

| # | Decision | Why |
|---|---|---|
| A1 | **Modular monolith, domain-first packages** (`app/modules/<domain>/…`), boundaries enforced by `import-linter` | §111 asks for a monolith. With about 12 domains, layer-first folders (`models/`, `services/`) become a tangle of cross-imports. Domain-first keeps each bounded context (commerce, assessments…) cohesive and extractable later. This adapts §110 as that section allows. |
| A2 | **PostgreSQL 17 + pgvector ≥ 0.8** (image `pgvector/pgvector:pg17`) | Available on RDS. pgvector 0.8 adds *iterative index scans*, which matter for strict metadata-filtered vector search (§21). |
| A3 | **Primary keys: UUIDv7, generated in the application** for every entity table. Pure child/association tables use a deliberate composite natural PK (e.g. `attempt_answers(attempt_id, question_id)`). | UUIDv7 is time-ordered, which gives good B-tree locality and lets `id DESC` double as a keyset sort key. It is safe to expose in URLs and not enumerable (authorization never relies on that). One rule, applied consistently (§49). |
| A4 | **Enums as `text` + named `CHECK` constraints**, not native PG enums | Easy to extend in migrations. Native enum value removal is painful. |
| A5 | **One async data-access layer** (SQLAlchemy 2.x async + **psycopg 3**). Celery tasks run async service code on a per-worker-process event loop and engine. | A single repository/service codebase for API and workers, with no duplicated sync/async code. psycopg 3 supports both modes if a sync path is ever needed. |
| A6 | **Global syllabus taxonomy** (Subject → Topic → Subtopic) **plus a per-exam syllabus mapping** (`exam_syllabus_topics` with weightage and display-name overrides) | "History / Mauryan Empire" is the same concept across BPSC, SSC and UPSC. Mapping gives reuse without duplication. **Exam isolation is enforced by `exam_id` on content** (questions, tests, courses, products), not by the taxonomy. |
| A7 | **Bilingual questions: `questions` (language-neutral: taxonomy, answer key, difficulty) + `question_translations` (per-language stem/options/explanation)** | Deviates from the spec's flat one-language JSON. The answer key lives once, so Hindi and English can never disagree, and a student can toggle language mid-test. The §16 JSON imports cleanly: records sharing `(paper_id, question_number)` merge into one question with several translations. |
| A8 | **Course hierarchy simplified to Course → Section (subject) → Chapter → Lecture, with Lecture ↔ syllabus Topic/Subtopic tagging (M:N)** | A separate course-level "Topic" node would duplicate the syllabus taxonomy. Tagging gives the Lecture → Topic → PYQ → AI-practice linkage that §13 wants. |
| A9 | **AI practice is served from a pre-validated AI question bank; generation fills gaps asynchronously** ("generate ahead, serve fast") | Student requests become fast and cost becomes predictable. Every served question has already passed validation (§23), and per-user "not seen before" filtering is possible. |
| A10 | **Entitlement expiry is evaluated at read time** (`status='active' AND (expires_at IS NULL OR expires_at > now())`). A cron job only updates status for reporting. | Correctness must not depend on a scheduler running on time. |
| A11 | **Scoring = a pure, deterministic Python function over `Decimal`**, persisted in bulk inside the submit transaction | Easy to property-test (Hypothesis) and reproducible from the stored scoring snapshot (§30). |
| A12 | **Topic mastery is recomputable derived state**, a function of the user's answer history with recency decay, recomputed per touched topic | Recomputation is idempotent by construction, so a re-delivered event can never double-count (§19 of the golden rules). |
| A13 | **One thin `LLMClient` adapter over boto3 `bedrock-runtime`** (Converse / ConverseStream for Nova, InvokeModel for Titan embeddings). Model ID per route from env, defaults per D7. | Keeps provider details in `platform/llm`, so changing a route's model is a config change and swapping providers stays a contained change. Structured JSON comes from Converse tool-use with a JSON schema and is **always re-validated with Pydantic**. Bulk work fans out via Celery with a concurrency semaphore. |
| A14 | **Transactional outbox** for every "DB change + async side effect" (emails, analytics, embeddings, AI jobs). Relay uses `FOR UPDATE SKIP LOCKED`. Consumers are idempotent via `processed_messages`. | §47. A DB commit followed by a Celery publish is not atomic. |
| A15 | **No Celery result backend.** Job state lives in PostgreSQL tables. | Redis is never the source of truth (§76). Job status is queryable and durable. |
| A16 | **Password hashing: Argon2id** (`argon2-cffi`), run in a thread so it doesn't block the event loop | This is the current OWASP recommendation, and there are no legacy hashes to migrate in a new database. |
| A17 | **Recommended phase-order swap: Test Engine (Phase 4) before Courses (Phase 5)** | PYQs (Phase 2) feed straight into tests, so the first sellable product (Test Series) and the core LEARN → PRACTICE → ANALYZE loop ship earlier. Courses depend on video production. *Easy to revert if you disagree.* |

---

## 2. Current state (workspace audit)

`C:\ShikshakG_organisation` is **not** a git repository. It contains:

| Folder | What it is | Relevance to the new backend |
|---|---|---|
| `QuizerAi_backend_org/` | Existing FastAPI backend for the **institutional** product (teachers, classrooms, live sessions via IVS/Chime, subscriptions and credits). Postgres 16 + pgvector (Titan V1, 1536-d), Celery, Razorpay subscriptions, Resend/SES, Firebase, Bedrock. | **Credentials only.** Its domain (teacher/institution/subscription/credits) is explicitly excluded by §119. Its question bank is CBSE/ICSE board questions, **not** competitive-exam PYQs, so there is nothing to migrate. Secrets (`.env`, Firebase JSON, SQL dumps) are **not** tracked in its git history (verified). |
| `ShikshakG_frontend/` | Next.js 16 web app. Auth uses GIS ID token + Bearer tokens in `localStorage` (`sg_token`, `sg_refresh_token`) with a refresh-on-401 flow against `/api/v1/g/auth/*`. Billing uses QuizerAI **monthly subscriptions + credit packs**. The exam catalog is **hard-coded** on the frontend ("backend has no Exam entity"). Pages include tests, practice, performance, preparation plan, AI tutor, quiz generator, current affairs and daily quiz. | The primary consumer. Auth stays compatible (D1). Billing, catalog and test flows must be rewired (§20). |
| `shikshag_mobile/` | Expo 57 / RN 0.86 skeleton with tabs (home, exams, practice, analysis, profile) and no API integration yet. | A future consumer of the same API. Needs its own Google OAuth client IDs (Android/iOS) and secure token storage. |
| `shikshag_application_design/` | Five design mockups: home, about, pricing/FAQ/contact, blog/careers, auth flows. | Confirms the auth flow (register → "check your email" → set/reset password). **Also shows Teacher/School Admin roles and per-teacher pricing, which conflicts with §119** (see §5). |
| `ICON_TO_BE_USED/` | Branding assets | None |

Tooling available locally: **Python 3.13.7** and **Docker 28.4**. `psql` is not on PATH (use the container).

Configured services in the old `.env` (key names only): local Postgres/Redis, HS256 JWT (60 min access / 7 day refresh), Resend (+ SES SMTP), AWS keys (`ap-south-1`) + S3 bucket, Bedrock (`ap-south-1`), **two** Google client IDs (QuizerAI's and ShikshakG's), Razorpay **test** keys + webhook secret + subscription plan IDs, Firebase FCM, IVS/Chime regions, platform-admin seed credentials.

---

## 3. Target state

A single deployable backend (API + workers + beat) that implements the §1 journey:

```
Student → Account (Google / email+password) → Onboarding (target exam, year, stage, level, language, study time)
→ Browse exam products (Course | Test Series | Combo) → Purchase (Razorpay) → Exam-scoped entitlements
→ Learn (lectures, notes, bookmarks, progress) → Practice (PYQ full/subject/topic, AI topic/full-mock/adaptive)
→ Test engine (timed, server-authoritative, deterministic scoring) → Performance intelligence (accuracy, speed, topic mastery,
  error classes, mistake book, spaced revision) → AI insights (facts computed by backend, explained by LLM)
→ Recommendations (course ↔ test, weak topics, revision) → Improvement loop
```

Non-functional targets (measured, never claimed without measurement; see §15.6):
- Every protected read resolves **user → entitlement → exam → object** server-side.
- No correct answer leaves the server before submission.
- Payment, entitlement, submission and AI-job transitions are **atomic and idempotent** under concurrency, retries and duplicate delivery.
- Every schema change goes through Alembic. CI fails on ORM ↔ migration drift.
- Structured logs, metrics and traces for API, DB, workers, payments and AI jobs.

---

## 4. Gap analysis

Everything is a gap because this is a new codebase. The table below records what can be **reused as knowledge or credentials** versus what must be built.

| Capability | Status | Notes |
|---|---|---|
| Project skeleton, config, logging, errors, CI, Docker | **Build** | Carry over good *practices* seen in the old repo (pinned deps, fail-fast on placeholder secrets, per-role DB pools, Celery time limits), but no code. |
| Auth (Google ID token, email/password activation, refresh) | **Build** | Wire-compatible with the current frontend (D1). Add refresh-token rotation and reuse detection (the old flow had neither). |
| Exam catalog / syllabus / blueprints | **Build** | Frontend has only a hard-coded list; seed from it. |
| Question bank (PYQ, bilingual, media), import pipelines | **Build** | Old bank is CBSE/ICSE, not reusable. |
| Commerce (products, orders, payments, refunds, entitlements, upgrades) | **Build** | Old system is subscriptions + credits. The new model is one-time orders with exam entitlements. |
| Test engine (attempts, timer, scoring, negative marking, sections) | **Build** | |
| Courses & video | **Build** | S3/CloudFront signed URLs (D2). CloudFront distribution and key group must be created (not in `.env`). |
| AI/RAG (embeddings, retrieval, generation, validation, explanations, insights) | **Build** | Bedrock access exists. Verify model access in `ap-south-1` in Phase 0. |
| Analytics, mastery, mistakes, revision, recommendations, readiness | **Build** | |
| Observability, rate limiting, outbox, idempotency | **Build** | |

---

## 5. Conflicts found between the spec and existing artifacts

| # | Conflict | Resolution in this plan |
|---|---|---|
| C1 | Designs show **Teacher / School Admin** signup options, teacher pricing, and "manage classes / assignments" FAQs. | Out of V1 (§119). The backend has only `student`, `content_editor` and `admin` roles, and the client can never choose its role. **The design and frontend should drop teacher/school options.** |
| C2 | Frontend pricing is **monthly Free/Pro/Premium subscriptions + AI credit packs**. | Replaced by exam-specific **Course / Test Series / Combo** products with entitlements (§5–§11). The "small free AI quota" (D3) replaces credits. |
| C3 | Frontend **hard-codes the exam catalog** and sends exams as free text. | The backend owns exams (`/exams`). The frontend must use exam **slugs/ids** from the API. |
| C4 | Frontend has **"generate quiz from uploaded PDF/notes"** and a **general AI Tutor chat**. | Not listed as V1 core in the spec (V1 AI modes are topic / full-mock / adaptive, plus explanations and insights). Open question Q5. Excluded until confirmed, since user uploads are also a cost and abuse vector. |
| C5 | Old `.env` has **two Google client IDs** (QuizerAI's + ShikshakG's) accepted as `aud`. | Accept **only Shikshag's** client IDs (web now, Android/iOS later). Otherwise an ID token minted for QuizerAI's app could sign in to Shikshag. Needs Q1 answered. |
| C6 | Register payload from the frontend includes `role: "g_student"`. | Accepted and **ignored** for compatibility. Role is always assigned server-side. |

---

## 6. Architecture

### 6.1 Technology baseline (versions pinned in Phase 0 from the then-current stable releases, locked with `uv.lock`)

| Concern | Choice |
|---|---|
| Language / runtime | Python 3.13 (matches the local machine; 3.14 upgrade later) |
| Web | FastAPI, Uvicorn (Gunicorn process manager in prod), Pydantic v2, pydantic-settings |
| DB | PostgreSQL 17, pgvector ≥ 0.8, SQLAlchemy 2.x (async) + psycopg 3, Alembic |
| Extensions | `vector`, `btree_gist` (price-window exclusion), `pg_trgm` (admin search), `pg_stat_statements` |
| Cache / broker | Redis 7 (cache, rate limits, Celery broker, short-lived locks) |
| Background | Celery 5 (queues: `critical`, `default`, `ai`, `ingest`) + Celery beat (single instance) |
| AI | Amazon Bedrock via boto3 `bedrock-runtime`: Nova Pro / Nova Lite (Converse API, tool-use JSON schemas) and Titan Text Embeddings V1 (1536-d), `apac.` inference profiles |
| Storage | S3 (private) + CloudFront (signed URLs/cookies) |
| Payments | Razorpay Orders API + Standard Checkout + webhooks |
| Email | Resend (primary), SMTP fallback, sent only via outbox |
| Auth libs | `google-auth` (ID-token verification), PyJWT (HS256 access tokens), `argon2-cffi` |
| Observability | structlog (JSON), OpenTelemetry (FastAPI/SQLAlchemy/Celery/httpx), Prometheus metrics, optional Sentry |
| Quality | uv, ruff (lint + format + `S` security rules), mypy, pytest (+ pytest-asyncio, Hypothesis), import-linter, pip-audit, gitleaks, Trivy |
| Load testing | Locust (Python, scripted student journeys) |
| Deploy target | AWS: ECS Fargate (api, worker-critical, worker-default, worker-ai, worker-ingest, beat), RDS PostgreSQL, ElastiCache Redis, S3 + CloudFront, Secrets Manager, ALB. IaC with Terraform (Phase 1 staging). |

### 6.2 Repository layout

```
shikshag_backend/
├── pyproject.toml / uv.lock / .python-version
├── Dockerfile                      # multi-stage; targets: runtime, runtime-ingest (adds OCR libs)
├── docker-compose.yml              # postgres(pgvector pg17), redis, api, worker, beat — healthchecks, no sleeps
├── alembic.ini / migrations/       # versions/YYYYMMDD_HHMM_<slug>.py
├── docs/                           # this plan, ADRs, runbooks
├── .github/workflows/              # ci.yml, deploy.yml
├── scripts/                        # seeders, one-off admin CLIs
├── loadtests/                      # locust scenarios
├── tests/                          # unit/, integration/, concurrency/, security/, migrations/
└── app/
    ├── main.py                     # app factory, routers, middleware
    ├── cli.py                      # create-admin, seed, reindex-embeddings…
    ├── core/                       # config, security (jwt, hashing), logging, errors, ids (uuidv7), time, pagination,
    │                               # rate_limit, cache, request context
    ├── db/                         # engine/session (async), base + naming conventions, mixins, tx helpers (retry)
    ├── platform/                   # cross-cutting infrastructure adapters
    │   ├── outbox/                 # outbox model, relay task, consumer idempotency
    │   ├── storage/                # S3 presign, CloudFront signer
    │   ├── payments/razorpay/      # client, signature verification
    │   ├── email/                  # resend/smtp, templates
    │   └── llm/                    # bedrock claude client, embeddings client, prompt registry, cost accounting
    ├── modules/
    │   ├── identity/               # users, auth, sessions, google, profile, onboarding, consents
    │   ├── catalog/                # exam categories, exams, stages, taxonomy, syllabus, blueprints
    │   ├── questions/              # questions, translations, media, papers, import (json/pdf), review, reports
    │   ├── access/                 # entitlements + the policy layer (can_view_test, can_play_lecture, …)
    │   ├── commerce/               # products, prices, quotes/upgrades, orders, payments, refunds, reconciliation
    │   ├── courses/                # courses, sections, chapters, lectures, resources, progress, bookmarks, notes
    │   ├── assessments/            # test series, tests, sections, attempts, answers, scoring
    │   ├── ai/                     # retrieval, generation, validation, bank, jobs, explanations, quotas
    │   ├── analytics/              # attempt stats, mastery, mistakes, revision, insights, question stats
    │   ├── recommendations/
    │   ├── notifications/          # email consumers now; in-app/push later
    │   └── admin/                  # admin routers composing module services + audit log
    └── workers/                    # celery_app.py, queue routing, beat schedule, async task runner
```

Each module has the same internal shape: `models.py`, `schemas.py` (DTOs; **separate student vs admin schemas**), `repository.py` (data access only, never commits), `service.py` (business logic + transaction boundary), `router.py` (thin), `policies.py` (where applicable) and `tasks.py`.
**import-linter contracts:** modules import other modules only through their `service`/public interface, `platform/*` never imports `modules/*`, and routers never import repositories.

### 6.3 Request & transaction conventions

- **Unit of work in the service layer:** `async with uow.begin():`. Repositories never commit. Routers never touch sessions directly.
- **Never hold a transaction across external I/O** (Razorpay, Bedrock, S3, email). Pattern: *tx1 (record intent) → external call → tx2 (conditional state transition)*.
- Default isolation **READ COMMITTED**. Invariants are held by constraints and conditional `UPDATE … WHERE status = :expected RETURNING`. `SELECT … FOR UPDATE` is used only where read-decide-write is unavoidable (refund sum, upgrade supersede). SERIALIZABLE is not used by default.
- A `@retry_on_transient` decorator (SQLSTATE `40001`, `40P01`) with jitter, max 3 attempts, applied only to idempotent units.
- **Lock ordering convention:** `users → orders → payments → refunds → entitlements`; `test_attempts → attempt_answers`.
- Timeouts: `statement_timeout` 5 s (API role) / 120 s (worker role), `idle_in_transaction_session_timeout` 30 s, `lock_timeout` 5 s in migrations.
- CPU-heavy work (Argon2, PDF parsing) runs off the event loop (`anyio.to_thread` / workers).

### 6.4 Process topology

```
             ┌────────────── ALB ───────────────┐
 Web/Mobile ─┤  api (FastAPI, N tasks)           │── RDS PostgreSQL 17 + pgvector
             └───────────────────────────────────┘── ElastiCache Redis (cache, rate-limit, broker)
 Razorpay ──► /api/v1/payments/webhooks/razorpay ──► payment_events (dedupe) ──► fulfill (tx) ──► outbox
 outbox relay (beat, 1 s) ──► Celery queues:
     critical : payment follow-ups, emails, entitlement events         (worker-critical)
     default  : attempt analytics, mastery, mistakes, recs, embeddings (worker-default)
     ai       : AI generation/validation, explanations, insights       (worker-ai, low concurrency, rate-limited)
     ingest   : JSON/PDF imports, OCR, bulk embeddings                 (worker-ingest, OCR image)
 Bedrock (Nova Pro / Nova Lite + Titan embeddings) ◄── worker-ai / worker-default
 S3 + CloudFront ◄── presigned uploads (admin) / signed playback (students)
```

Separate worker pools stop a flood of AI jobs from starving payment fulfillment.

---

## 7. Database plan

### 7.1 Conventions

- **Naming convention** (SQLAlchemy `MetaData(naming_convention=…)`): `pk_<table>`, `fk_<table>_<col>_<reftable>`, `uq_<table>_<cols>`, `ck_<table>_<name>`, `ix_<table>_<cols>`. Stable names are required for reviewable migrations (§51).
- **PK:** `id uuid` (UUIDv7, app-generated) on entity tables. Composite PKs only on pure child/association tables.
- **Timestamps:** `timestamptz` only, stored in UTC. `created_at default now()`, `updated_at` maintained by a DB trigger `set_updated_at()` so bulk SQL updates can't forget it. Calendar facts (`exam_date`) use `date`. User-facing day boundaries (streaks, daily quotas, "review tomorrow") are computed in the **user's timezone** (default `Asia/Kolkata`).
- **Money:** `numeric(12,2)` in rupees, with Python `Decimal`. Converted to integer paise only at the Razorpay boundary (`(amount * 100).to_integral_exact()`), never via float (§53).
- **Marks/scores:** `numeric(6,3)` per question, `numeric(9,3)` aggregates, Decimal arithmetic, rounded only for display. Negative marking uses the officially published decimal penalty (e.g. 0.25, 0.5, 0.66).
- **Analytics statistics** (mastery, speed) are computed as float64 and stored as `numeric(5,2)` or `numeric(4,3)`. This is analytic, not exact.
- **Status/type columns:** `text` + `CHECK (col IN (…))`.
- **Delete behavior:** users, exams, products, orders, payments, entitlements, tests-with-attempts and questions-in-tests are **never hard-deleted** (`ON DELETE RESTRICT`). They are retired, archived or anonymized. `CASCADE` is used only for true composition (question → translations/media/embeddings, test → test_questions/sections, attempt → answers).
- **Users are anonymized, not deleted** (DPDP data-deletion requests). Financial and attempt history is kept with FKs intact.
- **JSONB** only for genuinely flexible data (option maps, blueprint weight maps, provenance, raw webhook payloads, scoring snapshots). All filterable fields are relational columns (§70–§71).

### 7.2 Tables by domain

Pseudo-DDL. Types abbreviated. `uuid` = UUIDv7 PK. `→ t` = FK to t (RESTRICT unless noted).

#### Identity

```
users
  id uuid · email text NOT NULL (lower-cased) · email_verified_at · full_name text NOT NULL
  avatar_url · phone text NULL · bio · role text DEFAULT 'student' · status text DEFAULT 'pending_verification'
  preferred_language text DEFAULT 'en' · timezone text DEFAULT 'Asia/Kolkata' · daily_study_minutes smallint NULL
  onboarding_completed_at · last_login_at · anonymized_at · created_at · updated_at
  uq_users_email(email) · uq_users_phone(phone) WHERE phone IS NOT NULL
  ck role IN ('student','content_editor','admin') · ck status IN ('pending_verification','active','suspended','anonymized')
  ck email = lower(email) · ck daily_study_minutes BETWEEN 0 AND 1440 · ck preferred_language IN ('en','hi')

password_credentials            -- absent for Google-only users
  user_id → users PK · password_hash text (argon2id) · password_changed_at · updated_at

auth_identities
  id uuid · user_id → users · provider text ('google') · provider_subject text · email_at_link · created_at
  uq_auth_identities_provider_provider_subject · ix(user_id)

auth_sessions                   -- one row per refresh token; rotation chain via family_id
  id uuid (sid claim) · user_id → users · family_id uuid · refresh_token_hash bytea (sha256)
  user_agent · ip inet · created_at · last_used_at · expires_at · revoked_at · revoke_reason
  uq_auth_sessions_refresh_token_hash · ix(user_id) WHERE revoked_at IS NULL · ix(family_id)

auth_tokens                     -- single-use email tokens
  id uuid · user_id → users · purpose text ('verify_email','reset_password') · token_hash bytea
  expires_at · consumed_at · created_at
  uq_auth_tokens_token_hash · ix(user_id, purpose) WHERE consumed_at IS NULL

user_exam_goals
  user_id → users · exam_id → exams · exam_stage_id → exam_stages NULL · target_year smallint
  preparation_level text · goal text · is_primary bool · created_at · updated_at
  PK(user_id, exam_id) · uq(user_id) WHERE is_primary · ck target_year BETWEEN 2024 AND 2100
  ck preparation_level IN ('beginner','intermediate','advanced')

user_consents                   -- DPDP: terms/privacy/marketing, versioned
  id uuid · user_id → users · consent_type · document_version · granted_at · withdrawn_at · ip
```

#### Catalog & syllabus

```
exam_categories   id · slug UQ · name · display_order · is_active
exams             id · category_id → exam_categories · slug UQ · name · short_name · conducting_body
                  description · localized_names jsonb · is_active · display_order · metadata jsonb · timestamps
exam_stages       id · exam_id → exams · slug · name · sequence smallint · uq(exam_id, slug) · uq(exam_id, sequence)
subjects          id · slug UQ · name · localized_names jsonb
topics            id · subject_id → subjects · slug · name · localized_names · uq(subject_id, slug)
subtopics         id · topic_id → topics · slug · name · localized_names · uq(topic_id, slug)
exam_syllabus_topics                            -- what an exam stage covers
                  exam_stage_id → exam_stages · topic_id → topics · subject_id → subjects (denorm)
                  weightage numeric(5,2) NULL · display_name NULL · position
                  PK(exam_stage_id, topic_id) · ck weightage BETWEEN 0 AND 100
exam_blueprints   id · exam_stage_id → exam_stages · version int · name · duration_seconds · total_questions
                  total_marks numeric(9,3) · default_correct_marks · default_negative_marks · is_active
                  uq(exam_stage_id, version) · uq(exam_stage_id) WHERE is_active · ck counts/marks > 0
blueprint_sections id · blueprint_id → exam_blueprints (CASCADE) · position · name · subject_id → subjects NULL
                  question_count · marks_per_question · negative_marks · duration_seconds NULL
                  difficulty_mix jsonb · topic_weights jsonb · ck question_count > 0
```

#### Questions (PYQ / AI / admin)

```
exam_papers                                        -- one row per real PYQ paper (shift)
  id · exam_id → exams · exam_stage_id → exam_stages · paper_code text UQ (e.g. BI_2025_PRELIMS_01)
  year smallint · exam_date date · shift text NULL · title · total_questions · duration_seconds
  marking jsonb · source_url · source_file_key · is_free_preview bool · status ('draft','published') · timestamps
  ck year BETWEEN 1950 AND 2100 · ix(exam_id, year DESC) WHERE status='published'

questions                                          -- language-neutral identity + answer key
  id · external_id text NULL (import id, e.g. "history_266")
  exam_id → exams NOT NULL · exam_stage_id → exam_stages NULL
  subject_id → subjects NOT NULL · topic_id → topics NULL · subtopic_id → subtopics NULL
  source_type ('PYQ','AI_GENERATED','ADMIN_CREATED') · paper_id → exam_papers NULL · question_number int NULL · year smallint NULL
  difficulty ('easy','medium','hard') · question_type text (direct_fact, conceptual, application, …) · pattern ('single_correct_mcq', 'multi_correct_mcq', …)
  correct_options text[] NOT NULL · status ('draft','in_review','published','rejected','retired')
  ai_generation_run_id → ai_generation_runs NULL · reviewed_by → users NULL · reviewed_at · report_count int DEFAULT 0
  version int DEFAULT 1 · created_by → users NULL · timestamps
  uq_questions_external_id(external_id)
  uq_questions_paper_id_question_number(paper_id, question_number)
  ck pyq_fields:        source_type <> 'PYQ' OR (paper_id, question_number, year) all NOT NULL
  ck ai_provenance:     source_type <> 'AI_GENERATED' OR ai_generation_run_id IS NOT NULL
  ck published_classified: status <> 'published' OR topic_id IS NOT NULL
  ck question_number > 0 · ck cardinality(correct_options) >= 1
  -- query-driven partial indexes (validated with EXPLAIN on a 200k-question seed):
  ix(exam_id, topic_id, year DESC, id)   WHERE status='published' AND source_type='PYQ'   -- topic-wise PYQs
  ix(exam_id, subject_id, year DESC, id) WHERE status='published' AND source_type='PYQ'   -- subject-wise PYQs
  ix(exam_id, topic_id, difficulty, id)  WHERE status='published' AND source_type='AI_GENERATED' -- AI bank selection
  -- full paper served by uq(paper_id, question_number)

question_translations                              -- PK(question_id, language), CASCADE from questions
  question_id · language ('hi','en') · stem text · options jsonb {"A":…,"B":…} · explanation text NULL
  content_hash bytea (normalized stem+options) · timestamps
  ck jsonb_typeof(options)='object' · ix(content_hash)
  -- NO unique on content_hash: the same PYQ legitimately recurs across papers/years (useful "asked in 2019, 2022" signal).
  -- Option keys must equal across translations and ⊇ correct_options → validated in service at write time.

question_media        id · question_id (CASCADE) · storage_key · media_type · placement ('stem','option_A',…,'explanation') · alt_text · width · height
question_reports      id · question_id · user_id · attempt_id NULL · reason · details · status · created_at · uq(question_id, user_id)
question_stats        question_id PK · attempts · correct · avg_time_ms · p50_time_ms · empirical_difficulty numeric · updated_at   -- nightly derived
question_import_jobs  id · source ('json','pdf') · file_key · status · total/imported/skipped/failed counts · report jsonb · created_by · timestamps
question_import_items import_job_id (CASCADE) · record_index · status · question_id NULL · error jsonb · PK(import_job_id, record_index)
pdf_extraction_pages  (Phase 2b) import_job_id · page_no · ocr_text · extracted jsonb · review_status · PK(import_job_id, page_no)
```

#### Embeddings / RAG

```
question_embeddings
  id · question_id → questions (CASCADE) · language · model text · model_version text · dimensions smallint
  embedding vector(1024)            -- Titan Text Embeddings V2 (Q11); a model change = new model_version + re-embed
  text_hash bytea                   -- skip re-embedding unchanged text
  -- denormalized, indexed filter columns (NOT JSONB) — kept in sync by outbox-driven embedding job:
  exam_id · exam_stage_id · subject_id · topic_id · subtopic_id · source_type · difficulty · is_active · timestamps
  uq(question_id, language, model, model_version)
  HNSW (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)
  ix(exam_id, language, topic_id) WHERE is_active   -- exact-search path for small filtered candidate sets

content_documents / content_chunks   (Phase 6b — trusted learning material from lecture notes/PDFs; same exam-scoped filter columns)
```

#### Access & commerce

```
products
  id · code text UQ (SSC_CGL_COMBO_2027) · exam_id → exams NOT NULL · product_type ('COURSE','TEST_SERIES','COMBO')
  title · description · status ('draft','active','retired') · validity_type ('FIXED_DAYS','FIXED_END_DATE')
  validity_days int NULL · valid_until timestamptz NULL · display_order · timestamps
  ck validity: (validity_type='FIXED_DAYS' AND validity_days > 0) OR (validity_type='FIXED_END_DATE' AND valid_until IS NOT NULL)

product_components                               -- what a product grants; COMBO = 2 rows
  id · product_id → products (CASCADE) · entitlement_type ('COURSE_ACCESS','TEST_SERIES_ACCESS')
  course_id → courses NULL · test_series_id → test_series NULL        -- optional narrower scope
  uq(product_id, entitlement_type)
  ck (entitlement_type='COURSE_ACCESS' AND test_series_id IS NULL) OR (entitlement_type='TEST_SERIES_ACCESS' AND course_id IS NULL)

product_prices
  id · product_id → products · currency 'INR' · amount numeric(12,2) · list_amount numeric(12,2) NULL
  tax_inclusive bool DEFAULT true · gst_rate numeric(5,2) · valid_from · valid_to NULL
  ck amount >= 0 · ck list_amount IS NULL OR list_amount >= amount
  EXCLUDE USING gist (product_id WITH =, tstzrange(valid_from, coalesce(valid_to,'infinity')) WITH &&)   -- no overlapping prices

orders
  id · user_id → users · status ('created','pending_payment','paid','failed','cancelled','expired','refunded','partially_refunded','needs_review')
  currency · subtotal · discount_total · upgrade_credit_total · tax_total · total_amount   (numeric(12,2), ck >= 0)
  idempotency_key text · provider ('razorpay') · provider_order_id text NULL · paid_at · expires_at · timestamps
  uq(user_id, idempotency_key) · uq(provider, provider_order_id) · ix(user_id, id DESC)
  ck total_amount = subtotal - discount_total - upgrade_credit_total   (tax-inclusive pricing)

order_items
  id · order_id → orders · product_id → products · product_snapshot jsonb (code/title/components at purchase)
  unit_price · discount · upgrade_credit · tax_amount · line_total  (numeric(12,2), ck >= 0)
  credited_entitlement_ids uuid[]  -- entitlements whose value was credited (upgrade)

payments
  id · order_id → orders · provider · provider_payment_id text · provider_order_id · amount numeric(12,2) · currency
  status ('created','authorized','captured','failed','refunded','partially_refunded') · method · error_code · raw jsonb · captured_at · timestamps
  uq(provider, provider_payment_id) · ix(order_id)

payment_events                                   -- raw webhook log + dedupe
  id · provider · provider_event_id text · event_type · signature_valid bool · payload jsonb
  received_at · processed_at · processing_status ('pending','processed','ignored','failed') · error
  uq(provider, provider_event_id) · ix(received_at) WHERE processing_status IN ('pending','failed')

refunds
  id · order_id → orders · payment_id → payments · provider_refund_id text NULL · amount numeric(12,2) · reason
  status ('requested','processing','processed','failed') · initiated_by → users · timestamps
  uq(provider_refund_id) · ck amount > 0

entitlements
  id · user_id → users · exam_id → exams · entitlement_type · course_id NULL · test_series_id NULL
  product_id → products · source_order_id → orders NULL · source_order_item_id → order_items NULL
  grant_source ('purchase','admin_grant','trial') · status ('active','expired','revoked','refunded','superseded')
  starts_at · expires_at NULL · revoked_at · revoke_reason · superseded_by → entitlements NULL · timestamps
  uq(source_order_item_id, entitlement_type)                                 -- idempotent fulfillment
  UNIQUE NULLS NOT DISTINCT (user_id, exam_id, entitlement_type, course_id, test_series_id) WHERE status='active'
  ix(user_id, exam_id, entitlement_type) WHERE status='active'                -- the hot access-check path
  ck expires_at IS NULL OR expires_at > starts_at
```

#### Courses

```
courses            id · exam_id → exams · slug UQ · title · description · language · thumbnail_key · status · published_at · timestamps
course_sections    id · course_id (CASCADE) · subject_id → subjects NULL · title · position · uq(course_id, position) DEFERRABLE INITIALLY DEFERRED
chapters           id · section_id (CASCADE) · title · position · uq(section_id, position) DEFERRABLE INITIALLY DEFERRED
video_assets       id · storage_key · hls_prefix NULL · status ('uploaded','processing','ready','failed') · duration_seconds · size_bytes · timestamps
lectures           id · chapter_id → chapters · course_id (denorm) · exam_id (denorm) · title · description · position
                   duration_seconds · video_asset_id → video_assets NULL · is_free_preview · status · timestamps
                   uq(chapter_id, position) DEFERRABLE INITIALLY DEFERRED   -- reorder inside one tx
lecture_topics     lecture_id (CASCADE) · topic_id → topics · subtopic_id → subtopics NULL · PK(lecture_id, topic_id) · ix(topic_id)
lecture_resources  id · lecture_id (CASCADE) · kind ('pdf','notes','slides','link') · storage_key · file_name · content_type · size_bytes
course_enrollments user_id · course_id · first_opened_at · last_lecture_id · completed_lectures int · progress_pct numeric(5,2) · updated_at · PK(user_id, course_id)
lecture_progress   user_id · lecture_id → lectures · position_seconds int · watched_seconds int · client_seq int
                   completed_at NULL · updated_at · PK(user_id, lecture_id)       -- HOT-friendly: no index on hot columns; fillfactor 90
bookmarks          id · user_id · lecture_id NULL · question_id NULL · note · created_at
                   ck num_nonnulls(lecture_id, question_id) = 1 · uq(user_id, lecture_id) · uq(user_id, question_id)
lecture_notes      id · user_id · lecture_id · at_seconds int · body text · timestamps · ix(user_id, lecture_id)
```

#### Assessments

```
test_series        id · exam_id → exams · slug UQ · title · description · status · display_order · timestamps
tests
  id · exam_id → exams NOT NULL · exam_stage_id NULL · test_series_id → test_series NULL · owner_user_id → users NULL
  paper_id → exam_papers NULL · blueprint_id → exam_blueprints NULL
  test_type ('PYQ_FULL_PAPER','PYQ_SUBJECT','PYQ_TOPIC','AI_TOPIC','AI_FULL_EXAM','AI_ADAPTIVE','MISTAKE_PRACTICE','MIXED')
  title · language_mode ('en','hi','bilingual') · duration_seconds · total_questions · total_marks numeric(9,3)
  marking_scheme jsonb (defaults + per-section) · selection_config jsonb (rules/seed/request)
  status ('draft','generating','ready','published','archived','failed') · is_free_preview · available_from · available_until
  max_attempts smallint NULL · position · locked_at NULL (set at first attempt → questions immutable) · created_by · timestamps
  ck duration_seconds > 0 · ck total_questions > 0 · ck total_marks >= 0
  ck user_owned_not_in_series: owner_user_id IS NULL OR test_series_id IS NULL
  ck ai_tests_owned: test_type NOT LIKE 'AI_%' OR owner_user_id IS NOT NULL
  ck full_paper: test_type <> 'PYQ_FULL_PAPER' OR paper_id IS NOT NULL
  ix(test_series_id, position) WHERE status='published' · ix(owner_user_id, id DESC) WHERE owner_user_id IS NOT NULL

test_sections      id · test_id (CASCADE) · position · name · subject_id NULL · question_count · duration_seconds NULL
                   correct_marks numeric(6,3) · negative_marks numeric(6,3) · uq(test_id, position)
test_questions     test_id (CASCADE) · position int · question_id → questions (RESTRICT) · section_id → test_sections
                   marks numeric(6,3) · negative_marks numeric(6,3) · PK(test_id, position) · uq(test_id, question_id)
                   trigger: reject INSERT/UPDATE/DELETE when tests.locked_at IS NOT NULL

test_attempts
  id · user_id → users · test_id → tests · exam_id (denorm for isolation/analytics) · attempt_no smallint
  status ('in_progress','submitted','auto_submitted','abandoned') · language · started_at · deadline_at · submitted_at
  submit_source ('user','timeout','admin') · scoring_snapshot jsonb NOT NULL (copied at start)
  score numeric(9,3) · max_score numeric(9,3) · negative_marks_total numeric(9,3)
  attempted/correct/incorrect/skipped smallint · accuracy_pct numeric(5,2) · score_pct numeric(6,2) (can be < 0)
  time_taken_seconds int · analytics_status ('pending','done') · timestamps
  uq(user_id, test_id, attempt_no)
  uq(user_id, test_id) WHERE status='in_progress'                            -- one live attempt per test
  ck deadline_at > started_at · ck status='in_progress' OR submitted_at IS NOT NULL
  ck accuracy_pct BETWEEN 0 AND 100 · ck (status='in_progress') OR attempted = correct + incorrect
  ix(user_id, exam_id, id DESC) · ix(deadline_at) WHERE status='in_progress'   -- history · auto-submit sweeper

attempt_answers                                  -- PK(attempt_id, question_id); fillfactor 90 (HOT updates mid-test)
  attempt_id (CASCADE) · question_id · selected_options text[] NULL · client_seq int · time_spent_ms int
  visits smallint · change_count smallint · marked_for_review bool · is_correct bool NULL · marks_awarded numeric(6,3) NULL
  first_answered_at · last_answered_at · ck time_spent_ms >= 0

attempt_topic_stats attempt_id · topic_id · subject_id · total · attempted · correct · incorrect · time_ms · marks numeric(9,3) · PK(attempt_id, topic_id)
```

#### AI, analytics, recommendations, platform

```
ai_generation_jobs   id · user_id NULL (NULL = system bank-fill) · exam_id · job_type ('AI_TOPIC','AI_FULL_EXAM','AI_ADAPTIVE','BANK_FILL','EXPLANATION','INSIGHT')
                     request jsonb · idempotency_key · status ('pending','processing','completed','failed','cancelled')
                     progress smallint · result_test_id → tests NULL · attempts smallint · locked_until · error_code · error_message
                     input_tokens · output_tokens · cost_estimate numeric(12,4) · timestamps · started_at · finished_at
                     uq(user_id, idempotency_key) · ix(status, locked_until) WHERE status IN ('pending','processing')
ai_generation_runs   id · job_id · purpose ('generate','solve_check','classify_topic','judge_difficulty','explain','insight','classify_error','extract_pdf')
                     model_id · prompt_name · prompt_version · params jsonb · retrieved_context jsonb (ids only)
                     input_tokens · output_tokens · cache_read_tokens · latency_ms · stop_reason · status · error · created_at
question_validations question_id (CASCADE) · check_name · check_version · passed · score numeric · details jsonb · run_id · created_at · PK(question_id, check_name, check_version)
ai_policies          id · exam_id NULL (NULL = global default) · key · value jsonb · version · is_active   -- thresholds, quotas, auto-publish rules
ai_explanations      id · question_id · language · variant ('generic' | 'chose:B') · content · model_id · prompt_version · created_at
                     uq(question_id, language, variant, prompt_version)
ai_quota_counters    user_id · quota_key · period_start date · used int · limit_value int · PK(user_id, quota_key, period_start) · ck used <= limit_value
ai_usage_ledger      id · user_id · job_id UQ · quota_key · period_start · units · status ('debited','refunded') · created_at

user_topic_mastery   user_id · exam_id · topic_id · mastery numeric(5,2) · confidence numeric(4,3) · attempted int · correct int
                     last_practiced_at · algorithm_version · updated_at · PK(user_id, exam_id, topic_id)
                     ck mastery BETWEEN 0 AND 100 · ck confidence BETWEEN 0 AND 1
mistakes             id · user_id · exam_id · question_id · topic_id · first_attempt_id · last_attempt_id · wrong_count
                     error_category ('CONCEPT_GAP','KNOWLEDGE_GAP','CALCULATION_ERROR','CARELESS_MISTAKE','MISREAD_QUESTION','TIME_PRESSURE','GUESS','UNKNOWN')
                     error_confidence numeric(4,3) NULL · classifier ('rules','llm') · classifier_version · status ('open','resolved')
                     revision_step smallint · next_review_at · revision_count · resolved_at · timestamps
                     uq(user_id, question_id) · ix(user_id, exam_id, next_review_at) WHERE status='open'
ai_insights          id · user_id · exam_id · attempt_id NULL · scope ('attempt','weekly') · facts jsonb (verified inputs)
                     content text · generator ('llm','template') · model_id · prompt_version · created_at
recommendation_impressions id · user_id · exam_id · rec_type · target_type · target_id · reason_codes text[] · score · served_at · clicked_at
readiness_snapshots / study_plans   (Phase 9)

outbox_events        id · aggregate_type · aggregate_id · event_type · payload jsonb · created_at · available_at
                     attempts · last_error · dispatched_at · failed_at (terminal after OUTBOX_MAX_ATTEMPTS)
                     ck dispatched_at IS NULL OR failed_at IS NULL
                     ix(available_at, id) WHERE dispatched_at IS NULL AND failed_at IS NULL  (purge dispatched > 14 d)
processed_messages   consumer text · event_id uuid · processed_at · PK(consumer, event_id)
admin_audit_log      id · actor_user_id · action · entity_type · entity_id · before jsonb · after jsonb · ip · created_at
```

**Extension points only (Phase 10, not built in V1):** `current_affairs_items` (exam/subject/topic/date/importance/language tags, not coupled to PYQs), `exam_events` (notification/application/admit card/answer key/result dates with official source URLs, never hard-coded in logic), `push_devices`.

### 7.3 Index policy

- Every index in the first migrations is tied to a named query in the repository layer (documented next to the query).
- Low-cardinality columns (`status`, booleans) appear only as **partial-index predicates** or trailing composite columns, never as standalone indexes (§65).
- Before each phase closes, run `EXPLAIN (ANALYZE, BUFFERS)` for hot queries against a realistic seed (e.g. 200k questions, 50k users, 2M answers) and record the results in the phase report.
- `pg_stat_statements` + `pg_stat_user_indexes` reviewed before adding or removing any index. Redundant, prefix and duplicate indexes are audited in CI with a query over `pg_index`.

### 7.4 Migration strategy

- Alembic only. `create_all()` is never used outside throwaway unit fixtures (§106). Autogenerate is a **draft**, always hand-reviewed.
- File naming `YYYYMMDD_HHMM_<slug>.py`. Every migration has a working `downgrade()` or an explicit "irreversible because…" note.
- Migration 0001 creates extensions (`vector`, `btree_gist`, `pg_trgm`), the `set_updated_at()` function and the outbox tables. The `test_questions` lock trigger ships with its tables in Phase 4.
- Large-table safety (§107): `CREATE INDEX CONCURRENTLY` (autocommit block), constraints added `NOT VALID` then `VALIDATE`, expand → backfill (Celery, batched) → contract for column changes, `SET lock_timeout='5s'`.
- Reference/seed data (exam categories, initial exams) is loaded by idempotent seed commands, not migrations.
- CI: `alembic upgrade head` on an empty DB → `alembic check` (no ORM drift) → `downgrade -1` / `upgrade head` round-trip.
- In deploys, migrations run as a **one-off task before** the new API version rolls out, never on container start.

### 7.5 Connection pool budget

`Σ processes × (pool_size + max_overflow) ≤ max_connections − reserved(superuser, migrations, monitoring)`.
Starting point: API process `pool_size=5, max_overflow=5, pool_timeout=3s` (fail fast → 503 instead of queueing), worker process `2+1`, `pool_pre_ping=True`, `pool_recycle=1800`. Tune from load-test data (§75). PgBouncer is considered **only if** measurements show connection pressure (note: psycopg prepared statements need `prepare_threshold=None` behind a transaction-mode pooler).

---

## 8. Concurrency & idempotency catalogue

| # | Operation | Failure modes considered | Mechanism | Proof (test) |
|---|---|---|---|---|
| 1 | Register same email | Double click, 20 parallel requests | `uq_users_email` + `INSERT … ON CONFLICT DO NOTHING`. Identical 202 response either way (no account enumeration). | 20 concurrent registers → 1 user, ≤ N emails queued via outbox |
| 2 | Consume activation/reset token | Double submit, replay | `UPDATE auth_tokens SET consumed_at=now() WHERE token_hash=:h AND consumed_at IS NULL AND expires_at>now() RETURNING user_id` | Parallel consume → exactly 1 success |
| 3 | Refresh token rotation | Two tabs refreshing at once, stolen token replay | Conditional `UPDATE … WHERE revoked_at IS NULL RETURNING` then insert successor in the same tx. Reuse of a *rotated* token after a 30 s grace window revokes the whole `family_id`. Inside the grace window it returns 401 without revoking (benign race). | Reuse-detection and grace-window tests |
| 4 | Create order | Network retry, double click | `Idempotency-Key` header → `uq(user_id, idempotency_key)`. Replay returns the same order. | 20 parallel creates, same key → 1 order |
| 5 | Razorpay webhook | Duplicate, concurrent, out-of-order, invalid signature | Signature verified over the raw body → `payment_events` `ON CONFLICT DO NOTHING` on `provider_event_id`. State machine moves forward only (conditional UPDATEs). | 20 identical webhooks → 1 fulfillment |
| 6 | Client verify vs webhook race | Both arrive together | Both call the single `fulfill_order(order_id, payment)`: `UPDATE orders SET status='paid' WHERE id=:id AND status IN ('created','pending_payment') RETURNING`. The loser is a no-op. | verify ∥ webhook × 20 → 1 set of entitlements |
| 7 | Entitlement creation | Retried fulfillment, duplicate combo component | `uq(source_order_item_id, entitlement_type)` + active-uniqueness partial index | 20 concurrent fulfills → invariants hold |
| 8 | Refund amount | Two admins refunding at once | `SELECT … FROM payments WHERE id=:p FOR UPDATE` → check Σ refunds + new ≤ captured → insert | Parallel refunds never exceed the captured amount |
| 9 | Start attempt | Double click, two devices | Partial unique `(user_id, test_id) WHERE status='in_progress'`. `ON CONFLICT DO NOTHING` → return the existing attempt (resume). | 20 parallel starts → 1 attempt |
| 10 | Save answer | Out-of-order saves from 2 devices, save after deadline, question not in test | Single guarded statement: `INSERT … SELECT … FROM test_attempts a JOIN test_questions tq … WHERE a.id=:a AND a.user_id=:u AND a.status='in_progress' AND now() < a.deadline_at + grace ON CONFLICT (attempt_id, question_id) DO UPDATE … WHERE excluded.client_seq > attempt_answers.client_seq` | 20 concurrent updates → last `client_seq` wins, counts correct |
| 11 | Submit | Double submit, submit vs auto-submit sweeper, retries | `UPDATE test_attempts SET status='submitted' … WHERE id=:a AND user_id=:u AND status='in_progress' RETURNING`, with scoring in the same tx. 0 rows → re-read: already submitted → return the stored result (idempotent 200). Otherwise 409. | 20 parallel submits → scored once |
| 12 | Post-submit analytics | Event redelivered, worker crash mid-way | Outbox → consumer checks `processed_messages` in its own tx. Topic stats are upserted and mastery is **recomputed** from history (A12). | Replaying the event twice → identical state |
| 13 | AI job execution | Duplicate enqueue, worker crash, retry | Lease: `UPDATE ai_generation_jobs SET status='processing', locked_until=now()+'10 min' WHERE id=:j AND (status='pending' OR (status='processing' AND locked_until<now())) RETURNING`. Bank-based generation fills only the *missing* count. The test is assembled in one tx with conditional job completion. | Kill worker mid-job → retry completes with no duplicate test |
| 14 | AI quota debit | 20 parallel generation requests | `INSERT counters ON CONFLICT DO NOTHING` then `UPDATE … SET used=used+:n WHERE … AND used+:n <= limit_value RETURNING`, with the ledger `uq(job_id)` for idempotent debit and refund. | 20 parallel requests at limit 5 → exactly 5 accepted |
| 15 | Lecture progress | Heartbeat storms, stale tabs | Throttled client (≥ 15 s), upsert `position=excluded`, `watched=GREATEST(…)`, guarded by `client_seq` | Concurrent heartbeats → monotonic progress |
| 16 | Outbox relay | Multiple relays | `SELECT … FOR UPDATE SKIP LOCKED LIMIT 100` | Two relays → each event dispatched once per attempt |
| 17 | Editing a test after attempts exist | Admin edits a live test | `tests.locked_at` set at first attempt start (conditional UPDATE) + DB trigger rejecting `test_questions` changes. Edits create a new test version. | Edit after lock → rejected |
| 18 | Overlapping prices | Admin error | `EXCLUDE USING gist` on `(product_id, tstzrange)` | Overlap insert → constraint error → 409 |

---

## 9. Authorization & exam isolation

**Principle:** the client never tells the server which exam it is allowed to see. The server derives the exam from the *resource* and checks the *user's entitlements* against it (§83–§85).

```
request → authenticate (JWT: sub, sid, role, exp)  → load resource by id (404 if absent)
        → resolve resource.exam_id (and series/course/owner) server-side
        → policy(user, resource):  owner?  free_preview?  active entitlement for (exam_id, type[, scope])?  admin?
        → allow | 404 (hide existence for others' private objects) | 403 (needs purchase: include product hint)
```

- **Policy module** `app/modules/access/policies.py` holds pure functions (`can_view_test`, `can_start_test`, `can_view_attempt`, `can_play_lecture`, `can_browse_pyq(exam)`, `can_generate_ai(exam)`, …). Routers call them through FastAPI dependencies. No inline ad-hoc checks.
- **Entitlement check** is one indexed query per request, memoized per request. It is **not cached in Redis**, because stale authorization is worse than a 0.2 ms query.
- **Owner-scoped resources** (attempts, AI tests, notes, bookmarks, mistakes) are always queried `WHERE id=:id AND user_id=:current_user`. Another user's resource returns **404**, not 403.
- **Retrieval-layer isolation:** every retrieval/RAG function takes a **required `exam_id` argument** (type-enforced). There is no public raw vector-search endpoint. Retrieval runs *after* authorization.
- **Admin & content_editor** routes live under `/api/v1/admin/*`, guarded by role, and every write goes to `admin_audit_log`.
- **Route-coverage guard test:** a test enumerates every registered route and fails if a route lacks an explicit policy marker (`public`, `authenticated`, `entitled(...)`, `owner`, `admin`, `signature`). This means a forgotten check fails CI instead of shipping.
- **Authorization matrix test:** for each protected endpoint × {anonymous, other user, no entitlement, entitlement for *another* exam, expired entitlement, revoked/refunded entitlement, free-preview item, correct entitlement}, assert the expected status.

---

## 10. API plan

Base path `/api/v1`. JSON only. Explicit Pydantic DTOs (never ORM models). Errors use one envelope:
`{"error": {"code": "entitlement_required", "message": "...", "details": {...}, "request_id": "..."}}`. FastAPI 422 validation errors are normalized into the same envelope. The frontend's error parser needs a small update (§20).
Pagination: `?limit=` (max 100) and `?cursor=` (opaque, versioned, validated), returning `{items, next_cursor, has_more}`. Keyset ordering on `(id DESC)` works because UUIDv7 is time-ordered, and domain sorts (e.g. `year DESC, id`) are supported too.

Legend: **P** public · **A** authenticated · **E(x)** requires an active entitlement for the resource's exam with type x (or a free preview) · **O** owner only · **Adm** admin/content_editor · **Sig** provider signature.

| Domain | Endpoint | Auth | Notes |
|---|---|---|---|
| **auth** | `POST /auth/register` `{full_name, email, accept_terms, role?}` | P | Always 202 (no enumeration). `role` is ignored. Sends activation link. |
| | `POST /auth/resend-verification` | P | Rate-limited per email + IP |
| | `POST /auth/set-password` `{token, password}` | P | Activates the account and returns tokens + user (same shape as login) |
| | `POST /auth/login` `{email, password}` | P | → `{access_token, refresh_token, token_type, expires_in, user}` |
| | `POST /auth/google` `{id_token}` | P | Verifies signature, `aud` ∈ Shikshag client IDs, `iss`, `exp`, `email_verified`. Links or creates the user. |
| | `POST /auth/refresh` `{refresh_token}` | P | Rotation + reuse detection |
| | `POST /auth/logout` · `POST /auth/logout-all` | A | Revoke session / all sessions |
| | `POST /auth/forgot-password` · `POST /auth/reset-password` | P | 202 always · token single-use, revokes all sessions |
| | `GET /auth/me` | A | Compatibility alias of `GET /users/me` |
| **users** | `GET /users/me` · `PATCH /users/me` | A | Profile (`full_name`, `bio`, `avatar`, language, timezone, study minutes) |
| | `PUT /users/me/onboarding` · `GET/PUT/DELETE /users/me/exam-goals[/{exam}]` | A | Target exam(s), year, stage, level, goal |
| | `POST /users/me/change-password` · `POST /users/me/deletion-request` | A | |
| **exams / syllabus** | `GET /exam-categories` · `GET /exams` · `GET /exams/{slug}` · `GET /exams/{slug}/stages` | P | Cached (versioned keys) |
| | `GET /exams/{slug}/syllabus` | P | Subject → topic → subtopic tree for the exam (+ weightage) |
| **products** | `GET /exams/{slug}/products` · `GET /products/{code}` | P | Current price, list price, components |
| **orders** | `POST /orders/quote` `{product_code}` | A | Price after upgrade credit, with explanation lines |
| | `POST /orders` `{product_code}` + `Idempotency-Key` | A | → order + `{razorpay_key_id, razorpay_order_id, amount_paise, currency}` |
| | `GET /orders` · `GET /orders/{id}` | O | |
| | `POST /orders/{id}/refund-request` | O | Creates a request for admin review (policy Q4) |
| **payments** | `POST /payments/razorpay/verify` `{razorpay_order_id, razorpay_payment_id, razorpay_signature}` | O | UX fast path, converges with the webhook |
| | `POST /payments/webhooks/razorpay` | Sig | Raw-body HMAC, dedupe, 2xx fast |
| **entitlements** | `GET /entitlements` · `GET /exams/{slug}/access` | A | What I own and what it unlocks |
| **courses** | `GET /exams/{slug}/courses` · `GET /courses/{id}` (outline, free-preview flags) | P | Titles only, no playback |
| | `GET /lectures/{id}/playback` | E(COURSE) | Short-lived CloudFront signed URL/cookie |
| | `GET /lectures/{id}/resources/{rid}/download` | E(COURSE) | Signed S3/CloudFront URL |
| | `PUT /lectures/{id}/progress` · `GET /courses/{id}/progress` | E(COURSE) | Throttled heartbeats |
| | `GET/POST/DELETE /users/me/bookmarks` · `GET/POST/PATCH/DELETE /lectures/{id}/notes` | O | |
| | `GET /lectures/{id}/related` | E(COURSE) | PYQs/tests/AI practice for the lecture's topics |
| **PYQ** | `GET /exams/{slug}/pyq/papers` | P | Paper list (year, stage, shift, free flag) |
| | `GET /exams/{slug}/pyq/questions?subject=&topic=&year=&cursor=` | E(TEST_SERIES) | **Study mode**: answers + explanations shown (PYQ-book style) |
| | `POST /exams/{slug}/pyq/practice` `{subject_id?, topic_id?, years?, count}` | E(TEST_SERIES) | Creates a user-owned `PYQ_SUBJECT`/`PYQ_TOPIC` test (deterministic SQL selection) |
| **test series / tests** | `GET /exams/{slug}/test-series` · `GET /test-series/{id}` | P | Metadata + test list with lock/free flags |
| | `GET /tests/{id}` | E(TEST_SERIES) / O | Metadata only (no questions) |
| | `POST /tests/{id}/attempts` | E(TEST_SERIES) / O | Start or resume. Returns questions **without answers** + `deadline_at` |
| **attempts** | `GET /attempts/{id}` | O | Resume state (saved answers, remaining time) |
| | `PUT /attempts/{id}/answers` `[{question_id, selected_options, time_spent_ms, marked_for_review, client_seq}]` | O | Bulk upsert (fewer requests under load) |
| | `POST /attempts/{id}/submit` | O | Idempotent |
| | `GET /attempts/{id}/result` | O | Only after submit: score, key, explanations, section and topic breakdown |
| | `GET /users/me/attempts?exam=&cursor=` | O | History |
| | `POST /questions/{id}/report` | A | Flag a wrong question (auto-retires after threshold, then review) |
| **ai** | `POST /ai/practice-tests` `{exam_slug, mode: TOPIC\|FULL_EXAM\|ADAPTIVE, config}` + `Idempotency-Key` | E(TEST_SERIES) or free quota | 202 → `{job_id}`. Config is enums/ids only (no free text into prompts). |
| | `GET /ai/jobs/{id}` · `POST /ai/jobs/{id}/cancel` | O | Status: pending/processing/completed/failed/cancelled (+ `test_id`) |
| | `POST /attempts/{id}/questions/{qid}/explanation` | O (submitted) | Cached by (question, language, chosen option). Otherwise async job. |
| | `GET /ai/quota` | A | Remaining free/entitled AI units |
| **performance** | `GET /performance/exams/{slug}/summary` · `/subjects` · `/topics` · `/trends` | A (own data, exam-scoped) | Backend-computed statistics |
| | `GET /attempts/{id}/analysis` | O | Accuracy, speed, time quadrants, difficulty, question type |
| | `GET /performance/exams/{slug}/insights` | A | Stored AI insights (facts-grounded) |
| **mistakes** | `GET /mistakes?exam=&status=&topic=&cursor=` · `PATCH /mistakes/{id}` | O | Mistake book |
| | `POST /mistakes/practice` `{exam_slug, count}` · `GET /revision/due?exam=` | E(TEST_SERIES) | Mistake test · spaced-revision queue |
| **recommendations** | `GET /recommendations?exam={slug}` | A | Rule-based, reason codes, only entitled or purchasable targets |
| **readiness / plan** (Ph 9) | `GET /readiness?exam=` · `GET/POST /study-plans` | A | Component breakdown. No selection-probability claims. |
| **admin** | `/admin/exams`, `/admin/syllabus`, `/admin/blueprints`, `/admin/papers`, `/admin/questions` (CRUD, review queue, publish/retire), `/admin/imports` (JSON/PDF jobs), `/admin/test-series`, `/admin/tests` (build, publish, version), `/admin/courses`, `/admin/lectures` (presigned upload), `/admin/products`, `/admin/prices`, `/admin/orders`, `/admin/refunds`, `/admin/entitlements` (grant/revoke with reason), `/admin/ai/policies`, `/admin/users` (limited) | Adm | Audited |
| **ops** | `GET /health/live` · `GET /health/ready` (DB + Redis) · `GET /metrics` (internal network only) | P / internal | |

**Rate limiting (§81)** uses Redis GCRA/sliding windows keyed by the right dimension:
- per-**user** for authenticated endpoints (default and per-endpoint class)
- per-**email + IP** for login, forgot-password and resend. IP limits are **high** enough that a campus or carrier NAT isn't blocked, with the email dimension doing the real work.
- per-**user + exam** for AI endpoints (plus quota counters and at most 2 in-flight jobs per user)
- per-IP for anonymous catalog reads (CDN-friendly `Cache-Control` for public catalog)

Responses include `Retry-After`.

---

## 11. Commerce plan

### 11.1 Model

`Product(exam, type, validity) → ProductComponents → (on payment) Entitlements(exam, type[, scope], expiry)`. A **Combo is only a bundle of components**. No content is duplicated (§8).

### 11.2 Purchase flow (Razorpay Standard Checkout, one-time orders)

```
1. POST /orders/quote        → server computes price: current product_price − upgrade credit (see 11.3)
2. POST /orders (Idem-Key)   → tx1: INSERT order(status=created) + order_items (price snapshot)          [commit]
                              → Razorpay Orders API (amount_paise, receipt=order.id, notes.shikshag_order_id)  [no tx held]
                              → tx2: UPDATE orders SET provider_order_id, status='pending_payment' WHERE id AND status='created'
                              (If Razorpay fails, the order stays 'created' and a retry with the same key retries only the provider call.
                               A lost-response duplicate Razorpay order is harmless: webhooks map via notes/receipt.)
3. Client opens checkout with razorpay_order_id → handler returns {payment_id, order_id, signature}
4. POST /payments/razorpay/verify → HMAC(order_id|payment_id, key_secret) → fetch payment from Razorpay (status, amount, currency) → fulfill_order()
5. Webhook payment.captured / order.paid (authoritative) → verify X-Razorpay-Signature over RAW body (constant-time)
   → INSERT payment_events ON CONFLICT (provider, event_id) DO NOTHING → fulfill_order()
fulfill_order(order, payment)  — ONE transaction:
   UPDATE orders SET status='paid', paid_at=now() WHERE id=:id AND status IN ('created','pending_payment','expired','cancelled') RETURNING
   ├─ 0 rows → already paid → no-op (idempotent)
   └─ row    → assert amount_paise == order.total and currency == 'INR' (mismatch → status 'needs_review', alert, no entitlements)
              upsert payment(captured) · re-validate upgrade credits still active (else 'needs_review')
              supersede credited entitlements · INSERT entitlements ON CONFLICT DO NOTHING
              INSERT outbox('order.paid') → receipt email, analytics
```

- **Late payment on an expired/cancelled order:** money was taken, so fulfill it (customer-friendly) if the amount matches. Otherwise flag for review/refund.
- **Reconciliation job** (beat, every 10 min): orders in `pending_payment` older than 15 min are checked against the Razorpay Orders/Payments API and fulfilled or expired. This recovers missed webhooks.
- Auto-capture must be enabled on the Razorpay account/order so that `payment.captured` is the success signal.
- Webhook handler returns 2xx quickly after durable insert. Heavy follow-ups go through the outbox.

### 11.3 Upgrade path (§11)

`upgrade_price = max(0, combo_price − Σ credit(owned active components of the same exam))`, where **credit = the amount actually paid** for the owned entitlement's order item (not list price, which prevents coupon/discount arbitrage). It is computed at quote/order time and snapshotted on `order_items.upgrade_credit` + `credited_entitlement_ids`. At fulfillment, credited entitlements are re-validated. On success they become `superseded` (with `superseded_by`) and the combo's entitlements carry the combo's validity. Example: Test Series ₹499 owned, Combo ₹1299 → pay ₹800.
Policy consequences: a product credited into an upgrade **cannot be refunded separately**. Refunding the combo revokes all its entitlements.

### 11.4 Refunds (§88)

Admin-initiated (student request → review). `refunds` row (lock the payment row, check the sum) → Razorpay Refund API (outside tx) → `refund.processed` webhook → one tx: refund processed, payment/order status updated (`refunded` / `partially_refunded`), **full refund ⇒ entitlements → `refunded`** (partial ⇒ no revocation by default). Nothing is deleted, and financial history is preserved.

### 11.5 Tax & invoices

Prices are stored **GST-inclusive** with `gst_rate` and a per-line `tax_amount` breakdown. Sequential, gapless invoice numbering per financial year (counter row with row lock) plus a PDF invoice is **Phase 3b, pending Q3** (GSTIN/CA confirmation).

### 11.6 Free tier (D3)

`is_free_preview` on tests, papers and lectures (policy returns allow without entitlement). AI quota keys: `free_monthly` for everyone, and `exam:<id>:daily` for users with TEST_SERIES_ACCESS on that exam. Limits live in `ai_policies`, not code.

---

## 12. AI / RAG plan

### 12.1 Split of responsibilities (§17–§18)

| Need | Mechanism |
|---|---|
| "Bihar Inspector 2025 paper", "History PYQs", "Mauryan Empire PYQs" | **PostgreSQL** exact queries (paper/subject/topic/year indexes). No vectors. |
| Grounding generation, similar questions, duplicate/PYQ-similarity detection, related concepts, semantic search, explanations | **pgvector** over `question_embeddings` (+ `content_chunks` in 6b), **always filtered by `exam_id`** (and language, stage, source_type, topic as needed) |

### 12.2 Models & clients

Models are fixed by D7 (the QuizerAI Bedrock set). Every route reads its model ID from env, so moving a route between Pro and Lite is a config change backed by the eval harness, not a code change.

| Route (env var) | Used for | Default model ID |
|---|---|---|
| `LLM_MODEL_GENERATE` | AI question generation, bank fill, repair of rejected drafts | `apac.amazon.nova-pro-v1:0` |
| `LLM_MODEL_EXTRACT` | PYQ PDF → structured questions (Phase 2b) | `apac.amazon.nova-pro-v1:0` |
| `LLM_MODEL_INSIGHT` | Performance insights, study-plan text | `apac.amazon.nova-pro-v1:0` |
| `LLM_MODEL_VALIDATE` | Quality checks: independent solve-check, topic classification, difficulty judge | `apac.amazon.nova-lite-v1:0` |
| `LLM_MODEL_EXPLAIN` | Wrong-answer explanations (and the AI tutor, if Q5 brings it into V1) | `apac.amazon.nova-lite-v1:0` |
| `LLM_MODEL_CLASSIFY` | Optional error classification | `apac.amazon.nova-lite-v1:0` |
| `EMBEDDING_MODEL_ID` / `EMBEDDING_DIMENSIONS` | Question and content embeddings | `apac.amazon.titan-embed-text-v1` / `1536` |

`LLM_MODEL_EXTRACT` is the one route QuizerAI didn't have. It defaults to Nova Pro because extraction mistakes become wrong answer keys.

- **LLM client:** boto3 `bedrock-runtime` **Converse** (and **ConverseStream** for streamed explanations), wrapped in one `LLMClient` adapter in `platform/llm` with timeouts, retries with backoff on throttling, and token/latency accounting written to `ai_generation_runs`.
  - **Structured output:** each task defines a Pydantic model, and its JSON schema is sent as a Converse tool definition (forced tool choice where the model supports it). The returned tool input is **always re-validated with Pydantic**. Invalid JSON or a schema miss counts as a failed run and is retried a bounded number of times.
  - **Prompt caching:** place a Converse cache point after the stable prefix (system prompt + exam style guide + few-shot PYQs), with the volatile request last. The Phase 0 spike confirms caching support for Nova on the `apac.` profiles. If it's unsupported, the prompts still work, just without the discount.
  - `stopReason` is checked on every call: `max_tokens` → retry with a smaller batch, `guardrail_intervened`/`content_filtered` → run marked failed with its reason (no blind retry).
  - Bulk bank-fill and bulk embedding fan out over Celery with a global Bedrock concurrency semaphore (Redis) and backoff on `ThrottlingException`.
  - **Phase 0 spike:** confirm model access and quotas for the three `apac.` profiles, structured output via tool use on Nova Lite and Pro, and caching support. Record the results in the Phase 0 report.
- **Solve-check caution:** a Nova Lite solve-check is a weaker verifier than the Nova Pro generator. It can reject correct questions or agree with a wrong key. The Phase 6 eval measures its agreement with human-reviewed keys, and `LLM_MODEL_VALIDATE` can move the solve-check to Nova Pro if agreement is too low.
- **Hindi generation format (Phase 0 spike finding):** Nova writes Devanagari inside JSON as `\uXXXX` escapes, which inflates output about 14× (≈3,800 vs ≈280 tokens for two questions). Both tool-use and plain-text JSON then fail: 0–1 of 3 per case. English tool-use JSON works on both models. So **English uses Converse tool use; Hindi uses tag-delimited text** (`<question>…</question><A>…</A>…`), parsed server-side and validated with the same Pydantic models, plus bounded repair retries. Tag mode passed 4/5 on Nova Pro and 0/3 on Nova Lite (Lite drops option tags), so Hindi generation stays on Nova Pro.
- **Embeddings: Titan Text Embeddings V2** (Q11). `amazon.titan-embed-text-v2:0`, InvokeModel on-demand in `ap-south-1` (no `apac.` profile, so vectors are computed in-region), 1024-d normalized, cosine distance (`vector_cosine_ops`), one text per request, so bulk imports fan out under the concurrency limit. Titan V1 (D7) is not offered in the region. In the spike Titan V2 separated related from unrelated questions well but aligned Hindi↔English only weakly (0.32 on the same question vs 0.78 for Cohere Embed Multilingual v3). So Phase 6 measures cross-lingual recall@10 before calibrating thresholds, and Cohere (an AWS Marketplace model; the account's Marketplace subscription currently fails on payment) remains the fallback. `question_embeddings` records `model` and `model_version` per row, so switching later is a re-embed job, not a schema redesign.

### 12.3 Embedding pipeline

Question published or edited → outbox `question.changed` → `default` worker builds `embedding_text` per translation (spec §20 format: exam, stage, year, subject, topic, subtopic, language, difficulty, type, pattern, question, options; **no answer**) → skip if `text_hash` unchanged → embed (batched) → upsert `question_embeddings` with the denormalized filter columns. A metadata-only change updates the filter columns without re-embedding. Retired questions get `is_active=false`.

### 12.4 Retrieval (exam-scoped by construction)

```python
async def retrieve_similar(exam_id: UUID, query_vec: Vector, *, language: str, k: int,
                           source_types: set[SourceType], topic_id: UUID | None = None, ...) -> list[Hit]
```
```sql
SET LOCAL hnsw.ef_search = 100;  SET LOCAL hnsw.iterative_scan = relaxed_order;
SELECT question_id, 1 - (embedding <=> :q) AS similarity
FROM question_embeddings
WHERE exam_id = :exam_id AND language = :lang AND source_type = ANY(:types) AND is_active
  [AND topic_id = :topic]
ORDER BY embedding <=> :q LIMIT :k;
```
For small filtered candidate sets (a topic within one exam), the planner can use the btree filter index and sort exactly, which gives perfect recall. Iterative scans cover larger sets. Recall is measured against exact search in Phase 6 (§21 correctness, not just speed).

### 12.5 AI question generation (bank-first, §22–§24)

```
Student: POST /ai/practice-tests  → authz (entitlement or free quota) → quota debit (atomic) → job(pending) + outbox → 202 {job_id}
Worker (lease) → re-check entitlement → resolve syllabus scope (exam → stage → subject → topic/subtopic, blueprint for FULL_EXAM)
  → SELECT from validated bank (published AI_GENERATED [+ PYQ mix if configured]) excluding questions the user saw recently
  → gap = requested − found
     gap > 0 → BANK_FILL generation for exactly the gap:
        context: syllabus node text + PYQs for (exam, topic) by SQL + semantic neighbours (exam-filtered) + trusted material (6b)
        LLM (structured output: stem, options A–D, correct, explanation, subtopic, difficulty, language)
        validation chain (each check recorded in question_validations; any hard fail → reject/regenerate, soft fail → in_review):
          1 schema (Pydantic)                    5 syllabus/topic classification matches requested topic
          2 content rules (4 distinct options,    6 difficulty judge vs requested (rubric anchored on exam PYQs)
            one correct, lengths, script=lang)    7 exact dup (content_hash)
          3 independent solve-check (model        8 semantic dup vs bank (cos ≥ dup_threshold)
            answers without the key → must match) 9 PYQ similarity (cos ≥ pyq_threshold → reject: no PYQ clones)
          4 explanation consistent with key       10 safety/sensitivity rules
        persist: question(status=published if auto-publish policy allows, else in_review) + translation + provenance run
  → assemble test in ONE tx (tests + sections + test_questions, status=ready) + conditional job completion → outbox
  → failure: job=failed with error_code; quota refunded via ledger; already-validated questions stay in the bank; no partial test visible
```
- **Modes:** `AI_TOPIC` (exam, subject, topic, count, difficulty, language, type), `AI_FULL_EXAM` (blueprint-driven: section counts, topic weights via largest-remainder allocation, difficulty mix, marks, negative marking, duration, with the seed stored for reproducibility), `AI_ADAPTIVE` (Phase 7: weak topics by mastery × exam weightage + due mistakes, difficulty one step above current level, rationale stored in `selection_config`).
- **Provenance (§23):** `ai_generation_runs` stores model, model version, prompt name and version, parameters, retrieved context IDs, tokens, latency and stop reason. Each question links to its run and validations. Review status is on the question.
- **Thresholds & policies** (`dup_threshold`, `pyq_similarity_threshold`, auto-publish rules, sampling-review rate, quotas) live in `ai_policies` (global default + per-exam override, versioned). They are calibrated on labelled pairs, not guessed, and there are no magic numbers in code.
- **Prompts** are versioned files `app/platform/llm/prompts/<name>/vN.md`, and the version is recorded on every run.
- **Eval harness (Phase 6):** a golden set per exam (PYQs + reviewed AI questions) with offline metrics (validity rate, solve-check agreement, duplicate rate, difficulty agreement, cost per accepted question). Every prompt or model change runs it. Live-model evals are manual/nightly, never in PR CI.

### 12.6 Explanations (§25) & insights (§37)

- **Explanation for a wrong answer:** the backend loads the exact question, key, the student's chosen option and verified topic context from PostgreSQL, plus retrieval (exam-scoped). The LLM explains *why D, not B*. Results are cached by `(question, language, chosen option, prompt_version)` and shared across users, which keeps cost bounded. The LLM never states the question, answer or score from memory. Those facts are injected.
- **Insights:** the backend computes a `facts` JSON (accuracy per subject, time per question, trend over the last N attempts, weakest topics with sample sizes). The LLM only verbalizes it. A post-check ensures every number in the output appears in the facts (within rounding), otherwise the text is regenerated once and then falls back to a **deterministic template**. Uncertain statements are phrased as signals ("may indicate"), and no selection-probability claims are made.

### 12.7 AI security & cost (§93)

- Authorization happens before retrieval, and retrieval is exam-bound by function signature.
- Generation inputs are **IDs/enums only** (no user free text). Free-text surfaces (future doubt chat) put user text only in the user turn, behind a fixed system prompt, with retrieval scoped server-side.
- Controls: per-user quotas, ≤ 2 in-flight jobs per user, global Bedrock concurrency semaphore, circuit breaker on error spikes, per-job token accounting (`ai_generation_runs`), and a daily cost metric + alarm.
- PDF extraction (2b) treats document text as **data**, and its output always goes to human review before publishing.

---

## 13. Performance intelligence & recommendations

- **Per-attempt analytics** (consumer of `attempt.submitted`): score, accuracy (correct / attempted), attempt rate, speed (time per question vs. `question_stats.p50_time_ms`), time efficiency, subject/topic/subtopic/difficulty/question-type breakdowns → `attempt_topic_stats` + attempt columns. All computed by backend SQL/Python (§31).
- **Time quadrants (§33):** fast/slow is relative to the question's population median (falling back to blueprint time per question until ≥ 30 attempts exist). Fast+correct = strength signal, fast+wrong = careless/knowledge signal, slow+correct = inefficiency, slow+wrong = priority weakness. Stored as *signals*.
- **Topic mastery (§34), `algorithm_version=1`:** Bayesian-smoothed accuracy with exponential recency decay (half-life configurable), difficulty-weighted (hard correct > easy correct), a confidence from effective sample size, and separate PYQ vs AI weighting. It is recomputed for the touched topics from the user's answer history (bounded, indexed), so it is idempotent. The algorithm is behind an interface, so v2 (e.g. IRT/Elo using `question_stats` difficulty) can replace it without schema change.
- **Error classification (§32):** V1 uses rules from time/answer-change/difficulty signals. Optional LLM classification stores `classification + confidence + classifier_version` and is never displayed as certain.
- **Mistake book (§35):** an upsert per wrong answer (`uq(user_id, question_id)`), with `wrong_count` and `last_attempt_id`. Correct answers on revision advance the step. After N consecutive correct answers it resolves.
- **Spaced revision (§36):** `next_review_at` from a configurable ladder `[1, 3, 7, 21]` days, computed in the user's timezone. The scheduler is a strategy interface (SM-2 later).
- **Question stats (nightly):** attempts, correctness, time percentiles, and empirical difficulty that feeds difficulty recalibration and flags suspicious questions (e.g. <10% correct with a high report count).
- **Recommendations (§38–§40), V1 = hybrid rule/content-based.** Candidates come from course progress, lecture completion, topic mastery, open mistakes, due revisions, target exam/stage, owned vs purchasable products, language and exam date. Scoring is a weighted sum with **reason codes** (e.g. `LOW_MASTERY`, `LECTURE_COMPLETED_PRACTICE_NEXT`, `REVISION_DUE`). Examples: lecture completed → topic PYQs → topic test → AI practice → next lecture. Weak Geometry → Geometry lectures (if COURSE_ACCESS) or the course product (if not owned). Served recommendations are logged in `recommendation_impressions` for later learning-to-rank. Results are computed on read with a short Redis cache per (user, exam), invalidated by events (attempt submitted, lecture completed, purchase).
- **Readiness (§42, Phase 9):** components are syllabus coverage, PYQ mastery, topic mastery (weighted by syllabus weightage), mock performance, accuracy, speed, revision consistency and weak-topic coverage. Every component is exposed with its inputs, with no selection or guarantee claims. **There is no overall score (owner decision 2026-10-02).**

---

## 14. Infrastructure, DevOps & observability

### 14.1 Local development

`docker compose up` starts `db` (pgvector/pg17, **host port 5442**), `redis` (host port **6390**), a one-off `migrate` job, `api` (host port **8020**), `worker` (all queues) and `beat`. These ports avoid the other local stacks already using 5432/5433/6379/6380/8000. Healthchecks use `pg_isready` and `redis-cli ping`, with `depends_on: condition: service_healthy` and no sleep hacks. Seed with `make seed` (exam categories/exams from the current frontend list, a sample syllabus, and sample PYQs).

### 14.2 Docker

Multi-stage build: builder (uv sync from `uv.lock`, `--no-dev`) → `python:3.13-slim` runtime, non-root user, no secrets, `HEALTHCHECK` hitting `/health/live`. The `runtime-ingest` target adds OCR/PDF system libraries only for the ingest worker. The same image serves api/worker/beat with different commands. Image scanned with Trivy in CI.

### 14.3 CI (GitHub Actions) — blocking gates (§105)

`ruff check` + `ruff format --check` → `mypy` → `lint-imports` (module boundaries) → unit tests → integration tests (service containers `pgvector/pgvector:pg17`, `redis:7`) → migrations (`upgrade head`, `alembic check`, downgrade/upgrade round-trip) → security (`pip-audit`, ruff `S` rules, gitleaks secret scan) → Docker build + Trivy → (main) push to ECR. Deploy is a separate workflow: staging auto, production manual approval, migrations task first.

### 14.4 AWS (staging in Phase 1, production before the first paid launch)

ECS Fargate services (api behind ALB, worker-critical, worker-default, worker-ai, worker-ingest, beat with exactly 1 task), RDS PostgreSQL 17 (Multi-AZ in prod, PITR backups, pgvector, `pg_stat_statements`), ElastiCache Redis, S3 (separate **shikshag** buckets for uploads and videos) + CloudFront with a key group for signed URLs, Secrets Manager for secrets (task IAM roles instead of static AWS keys), CloudWatch logs, and Terraform for all of it. Region `ap-south-1` for data residency.

### 14.5 Observability (§94–§95)

- **Logs:** structlog JSON with `request_id` (from/into `X-Request-ID`), `user_id` (hashed where appropriate), route, status, latency, `job_id`, `order_id`, `attempt_id`. A redaction processor blocks passwords, tokens, signatures, secrets and full webhook payloads in logs.
- **Metrics (Prometheus):** RED per route, DB pool (in-use, overflow, wait time), Celery queue depth & task latency/failures, outbox lag, payment webhook outcomes, fulfillment latency, AI job latency/success/cost/tokens/cache-hit, rate-limit rejections.
- **Traces:** OpenTelemetry across FastAPI → SQLAlchemy → Celery → Bedrock/Razorpay/S3 calls.
- **Database:** `pg_stat_statements`, `log_min_duration_statement=250ms`, lock waits, deadlocks, long transactions, dead tuples/autovacuum per table (hot tables: `attempt_answers`, `lecture_progress`, `outbox_events`, `ai_quota_counters`), index usage. Autovacuum is tuned per table only when metrics justify it (§74).
- **Alerts:** payment webhook failures, `needs_review` orders, outbox lag > 60 s, queue depth, AI error rate/cost spike, 5xx rate, DB connections > 80%, replication/backup failures.

---

## 15. Testing strategy

1. **Unit:** pure domain logic (scoring with Hypothesis property tests: bounds, negative marking, skipped handling, section totals; upgrade pricing; mastery algorithm; revision scheduler; validators; cursor codec; rate-limit math).
2. **Integration (real PostgreSQL, never mocked for constraints, transactions, locks or SQL):** repositories and services against a real DB. A per-test SAVEPOINT rollback keeps it fast. Concurrency tests use a dedicated database truncated per test, because concurrent connections can't share one transaction.
3. **API tests:** httpx `AsyncClient` + ASGI transport, full auth flows, and error envelope.
4. **Concurrency tests (§101):** 20 simultaneous payment webhooks, 20 verify+webhook races, 20 concurrent test submissions, 20 concurrent answer updates, 20 concurrent order creations with the same key, 20 concurrent AI requests against a quota, 20 concurrent registrations. Each asserts invariants afterwards.
5. **Security tests:** the route-coverage guard, the authorization matrix (§9), an **answer-leak test** (serialize every pre-submission response and assert no `correct_options`/`explanation`), JWT tampering/expiry/wrong-audience Google tokens, webhook signature forgery, IDOR probes with other users' IDs, and a check that cross-exam RAG returns nothing.
6. **Migration tests:** upgrade from empty, `alembic check`, downgrade round-trip, and (later) upgrade against a snapshot of production-like data.
7. **External services:** Razorpay, Bedrock, S3 and Resend sit behind adapters with **fakes** in tests. A small opt-in suite hits real sandboxes (Razorpay test mode, Bedrock) manually or nightly.
8. **Load tests (§96–§97):** Locust scenarios for the full student journey (login → browse → purchase (test mode) → start test → fetch → answer saves → submit → result → performance), plus burst scenarios (concurrent starts/submits at a mock-test start time, webhook bursts, AI job bursts). Report RPS, p50/p95/p99, error rate, DB CPU/connections, pool waits, Redis latency, worker throughput and AI latency. **No capacity claims without these numbers.**
9. **Regression rule (§102):** every production bug gets a failing test first, then the fix.

---

## 16. Implementation phases

Each phase closes with three things, all in `docs/phase-reports/`:
1. `PHASE_<n>_REPORT.md`: the §117 implementation report (architecture, DB, concurrency, security, performance with EXPLAIN, AI, commerce, tests, operations, **remaining risks / not verified**).
2. `PHASE_<n>_SUMMARY.md`: a plain-language summary of what was done, **the problems faced and how each was solved**, and what is not finished or not verified (requested by the owner, 2026-09-29).
3. A push of the phase branch `phase/<n>-<slug>` to GitHub (no PR).
Exit criteria are **verified**, not asserted.

| Phase | Scope | Key deliverables | Exit criteria |
|---|---|---|---|
| **0 — Foundation** ✅ *done 2026-09-29, see `docs/phase-reports/PHASE_0_REPORT.md`* | Repo & platform skeleton | `git init`, uv/pyproject, app factory, settings (fail-fast on missing/placeholder secrets outside `ENV=local`), structlog, error envelope, request-ID middleware, async DB session + UoW + retry helper, naming conventions, Alembic + migration 0001 (extensions, trigger fns), Redis client, rate-limit primitive, cursor pagination, UUIDv7 ids, Celery app + queues + async task runner, **outbox + relay + processed_messages**, docker-compose, Dockerfile, CI pipeline, test harness with real PG, import-linter contracts, health endpoints, **Bedrock access spike** (Nova Pro, Nova Lite and Titan V1 via `apac.` profiles: access, quotas, tool-use JSON, caching) | `docker compose up` all healthy. CI green on a PR. Empty-DB migrate + `alembic check` pass. A sample integration test against PG passes. Bedrock spike result documented. |
| **1 — Identity & Catalog** ✅ *done 2026-09-29, see `docs/phase-reports/PHASE_1_REPORT.md`; AWS staging deferred by the owner* | Auth, profile, onboarding, exams, syllabus | Register → activation → set-password; login; Google ID token (Shikshag `aud` only); refresh rotation + reuse detection; logout/all; forgot/reset; `/users/me`; onboarding + exam goals; consents; email via outbox (Resend); auth rate limits. Exam categories, exams, stages, taxonomy, syllabus mapping, blueprints; public catalog API with versioned cache; admin CRUD + audit log; `create-admin` CLI; seed data. **Staging environment (Terraform) stood up.** | Frontend login/Google/register/reset work against staging after only a path-prefix change. Concurrency tests #1–#3 pass. Security tests for tokens pass. |
| **2a — Question bank & PYQ (JSON)** ✅ *done 2026-09-29, see `docs/phase-reports/PHASE_2A_REPORT.md`* | Canonical questions | Questions + translations + media + papers; JSON import (spec §16 format; bilingual merge; idempotent, resumable, per-record report); review queue; publish/retire; question reports; PYQ retrieval by paper/subject/topic/year (keyset); student-safe DTOs; seed 200k synthetic questions for EXPLAIN | Import the same file twice → no duplicates. EXPLAIN plans recorded for all PYQ queries. Answer-leak test green. |
| **2b — PDF extraction** ✅ *done 2026-09-30, see `docs/phase-reports/PHASE_2B_REPORT.md`* | PDF → reviewed questions | Upload (presigned) → OCR/text extraction (ingest worker) → LLM structured extraction → admin review (edit/approve per page/question) → import | A sample paper goes end-to-end with human approval, and nothing auto-publishes. |
| **3 — Commerce & Entitlements** | Money & access | Products/components/prices (exclusion constraint), quote with upgrade credit, orders (Idempotency-Key), Razorpay order + verify + webhook (dedupe/signature/out-of-order), `fulfill_order`, entitlements, supersede on upgrade, refunds (admin-initiated, webhook-confirmed), reconciliation job, **access policy module + route-coverage guard + authorization matrix harness**, free-preview flags, AI quota counters/ledger (used from Phase 6). *(3b: GST invoices after Q3.)* | Concurrency tests #4–#8, #18 pass. End-to-end purchase in Razorpay **test mode** on staging. Matrix covers all routes so far. |
| **4 — Test Engine** *(swapped ahead of Courses, A17)* | Tests & attempts | Test series, tests, sections, test_questions (lock trigger); auto-build `PYQ_FULL_PAPER` tests from papers; user PYQ subject/topic practice; attempts (start/resume, bulk answer upsert with seq + deadline guard, submit, auto-submit sweeper); scoring engine (pure, Decimal, property-tested) with snapshots; results/solutions after submit; history; `attempt.submitted` event + `attempt_topic_stats` | Concurrency tests #9–#11, #17 pass. Scoring property tests pass. Locust "mock-test start burst" run with recorded numbers. **Cut line: sellable Test Series MVP (Phases 0–4).** |
| **5 — Courses** | Learning content | Courses/sections/chapters/lectures (deferrable ordering), lecture↔topic tagging, admin presigned uploads, video assets, CloudFront signed playback (spike: MP4 signed URL vs HLS signed cookies), resources, throttled progress, enrollments, bookmarks, notes, lecture → related PYQs/tests | Playback denied without entitlement or across exams (matrix). Progress concurrency test #15 passes. |
| **6 — AI / RAG** | Embeddings, retrieval, generation | Bedrock `LLMClient` (Converse tool-use JSON, caching, stop-reason handling, cost accounting), prompt registry, Titan V1 embedding pipeline (outbox-driven, versioned) with a Hindi + English recall check, exam-scoped retrieval (recall measured), validation chain + `question_validations` + `ai_policies`, bank-fill jobs, **AI_TOPIC** and **AI_FULL_EXAM** tests, job API with leases, quotas/in-flight limits/semaphore/circuit breaker, explanations (cached by chosen option), eval harness, *(6b: trusted learning-material chunks)* | Concurrency tests #13–#14 pass. Cross-exam retrieval test returns zero foreign rows. Eval report: validity rate, Nova Lite solve-check agreement, Hindi recall@10, duplicate rate, cost per accepted question. |
| **7 — Performance Intelligence** | Analytics loop | Per-attempt analytics, time quadrants, question_stats (nightly), topic mastery v1 (recomputable), error classification (rules + optional LLM with confidence), mistake book, "practice my mistakes", spaced revision, AI insights (facts + numeric check + template fallback), **AI_ADAPTIVE** | Replaying analytics events → identical state (#12). Insight numeric-grounding test passes. |
| **8 — Recommendations** | Next-best action | Rule/content engine with reason codes, course ↔ test links, weak-topic recs, revision recs, impressions logging, event-driven cache invalidation | Recommendations are entitlement-aware (never deep-link to locked content without a purchase CTA). Query-count tests show no N+1. |
| **9 — Advanced intelligence** | Planning | Exam readiness (component model), personalized study plan, adaptive selection refinement, topic prerequisite graph | Readiness components reproducible from stored inputs |
| **10 — Extensions (design only unless requested)** ✅ *designed 2026-10-02, see `docs/adr/` and `docs/phase-reports/PHASE_10_REPORT.md`; nothing built* | Future | Current affairs, exam notifications/events, push (FCM), more languages, community, ML ranking | ADRs written. Tables sketched, not built. |
| **Launch hardening** (before first paid launch, after Phase 4) | Production readiness | Production Terraform, Multi-AZ RDS + PITR restore drill, alarms, runbooks (payments, stuck jobs, refunds), full Locust journey at target load, security review (OWASP ASVS L2 checklist), DPDP items (consent, deletion/anonymization), key rotation | Recorded load-test numbers against target. Restore drill done. Security checklist signed off. |

---

## 17. Risk register

| # | Risk | Category | Mitigation |
|---|---|---|---|
| R1 | Cross-exam leakage via IDs, params or RAG | Security | Server-side exam resolution, policy module, route-coverage guard, authorization matrix, `exam_id`-required retrieval signatures, no raw vector endpoint |
| R2 | Answer key exposed before submission | Security / integrity | Separate student DTOs, answer-leak test, results endpoint gated on `submitted` status, no answers in cached test payloads |
| R3 | Double or missed payment fulfillment | Correctness / money | Single idempotent `fulfill_order`, unique constraints, atomic transitions, webhook dedupe, reconciliation job, `needs_review` path on mismatch |
| R4 | Monetary rounding errors | Correctness | `numeric(12,2)` + Decimal, paise conversion at the boundary only, tests |
| R5 | Timer abuse / late answers / multi-device conflicts | Integrity | Server deadline + grace, guarded upsert, `client_seq`, sweeper auto-submit |
| R6 | Wrong answer keys in AI questions | Content quality | Independent solve-check, validation chain, review queue, student reports → auto-retire, empirical difficulty and correctness monitoring |
| R7 | AI cost blowout or abuse | Cost | Bank-first serving, quotas (atomic), in-flight caps, semaphore, circuit breaker, token accounting, cost alarms |
| R8 | LLM inventing statistics | Trust | Facts-only inputs, numeric grounding post-check, template fallback |
| R9 | Filtered vector search returning too few or wrong results | Correctness | pgvector iterative scans, exact search for small candidate sets, recall measured vs exact |
| R10 | Embedding model/dimension change | Evolvability | Versioned `question_embeddings`, re-embed job, switch by version |
| R11 | Hot-table bloat (`attempt_answers`, `lecture_progress`, `outbox_events`) | Performance | HOT-friendly design (no indexes on hot columns, fillfactor), throttled writes, outbox purge, measured autovacuum tuning |
| R12 | Connection exhaustion under test-start bursts | Scalability | Pool budget formula, fail-fast pool timeout, short transactions, bulk answer saves, load tests before claims |
| R13 | Token theft from `localStorage` (XSS on web) | Security | 15-min access tokens, refresh rotation + reuse detection, session revocation, strict CSP on frontend. Plan an httpOnly-cookie refresh mode for web later. |
| R14 | Account takeover via Google email linking | Security | Link only when Google `email_verified=true`. Password accounts have no password until the email link is used. |
| R15 | Refund/upgrade interplay abuse | Money | Credit = amount paid, credited products not separately refundable, re-validation at fulfillment |
| R16 | Video/PYQ piracy and scraping | Business | Short-TTL signed URLs, per-user rate limits on content fetch, optional watermarking later. **Without DRM, screen recording can't be prevented (accepted with D2).** |
| R17 | Data residency / DPDP | Compliance | `ap-south-1` for DB and S3, consents table, anonymization flow. AI inference uses `apac.` profiles (D7), so prompts may be processed in other APAC regions. Prompts carry question content and aggregate stats, never names, emails or phone numbers. |
| R22 | Hindi AI quality on Nova; embedding model choice; Nova Lite as verifier | Content quality | Phase 0 spike: Hindi inside JSON fails on both Nova models, while tag-delimited output passed 4/5 on Nova Pro and 0/3 on Nova Lite. Hindi generation therefore uses tags + Pydantic validation + bounded repair retries on Nova Pro. Embeddings are Titan V2 (Q11), whose Hindi↔English similarity was weak in the spike (0.32 on the same question). Phase 6 measures Hindi pass rate, cross-lingual recall and solve-check agreement; switching to Cohere Multilingual v3 later is a re-embed job once AWS Marketplace billing works. |
| R18 | ORM ↔ migration drift | Integrity | `alembic check` in CI, hand-reviewed migrations |
| R19 | Timezone bugs (IST day boundaries) | Correctness | UTC storage, user-timezone day math, tests at midnight/expiry boundaries |
| R20 | Frontend still wired to QuizerAI billing/quiz flows | Delivery | §20 change list, early staging, contract (OpenAPI) shared with frontend |
| R21 | JWT secret reuse between QuizerAI and Shikshag | Security | New secret for Shikshag (tokens would otherwise be cross-valid) |

---

## 18. Open questions

None of these block Phases 0–2. Each lists the phase where it must be answered.

| # | Question | Needed by |
|---|---|---|
| ~~Q1~~ | ~~Which Google client ID is Shikshag's?~~ **Answered 2026-09-29:** accept **both** of the organisation's client IDs as `aud` (both OAuth clients belong to the same owner, so either proves a Google sign-in to our own apps). The Shikshag frontend is configured with the second one. Android/iOS client IDs get added to the same list when they exist. | — |
| Q2 | Product validity per product: fixed days (e.g. 365) or until a fixed date (exam cycle)? What happens on repurchase while active: block, or extend? | Phase 3 |
| Q3 | GST: are prices GST-inclusive? GSTIN, invoice format and numbering requirements (confirm with your CA)? | Phase 3b |
| Q4 | Refund policy (the design shows "14-day money-back"): window, consumption limits, partial refunds? | Phase 3 |
| Q5 | Are the frontend's **AI Tutor chat** and **"quiz from my uploaded PDF/notes"** in V1? They're not in the spec's V1 scope. | Phase 6 |
| ~~Q6~~ | ~~Which model per AI route?~~ **Answered 2026-09-29 (D7):** Nova Pro / Nova Lite / Titan V1, mapped in §12.2. | — |
| ~~Q7~~ | ~~Is cross-region inference acceptable?~~ **Answered by D7:** the `apac.` profiles are cross-region within APAC. Raise it if strict in-India processing ever becomes a requirement. | — |
| Q8 | Languages for V1: Hindi + English only? | Phase 2 |
| Q9 | Content operations: who reviews AI-generated and PDF-extracted questions, and what sampling rate is acceptable for auto-publish? | Phase 2b / 6 |
| Q10 | Target launch load (peak concurrent test-takers at a scheduled mock start) to size the load tests | Launch hardening |
| ~~Q11~~ | ~~Which embedding model replaces Titan V1 (unavailable in `ap-south-1`)?~~ **Answered 2026-09-29: Titan Text Embeddings V2** (`amazon.titan-embed-text-v2:0`, 1024-d, normalized, on-demand in-region). Cohere Embed Multilingual v3 aligned Hindi↔English better in the spike but needs AWS Marketplace billing fixed first; it stays the fallback if Phase 6 cross-lingual recall is too low. | — |

---

## 19. Configuration inventory

**Carry over from `QuizerAi_backend_org/.env` (values copied into the new `.env`, never committed):**
`GOOGLE_CLIENT_ID` (Shikshag's only, Q1), `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` (test mode; a new webhook endpoint must be registered for the new URL), `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` (local dev only; IAM task roles in AWS), `AWS_REGION`, `AWS_BEDROCK_REGION`, `RESEND_API_KEY`, `NOTIFICATION_FROM_EMAIL`, `NOTIFICATION_FROM_NAME`, `FRONTEND_URL`/`APP_BASE_URL`.

**New:**
`ENV` (`local|test|staging|prod`), `JWT_SECRET_KEY` (**freshly generated, not the QuizerAI `SECRET_KEY`**), `ACCESS_TOKEN_TTL_MINUTES=15`, `REFRESH_TOKEN_TTL_DAYS=30`, `DATABASE_URL` (new DB `shikshag`), `REDIS_URL` (new instance), `CORS_ORIGINS`, `S3_UPLOADS_BUCKET`, `S3_VIDEO_BUCKET` (new shikshag buckets), `CLOUDFRONT_DOMAIN`, `CLOUDFRONT_KEY_PAIR_ID`, `CLOUDFRONT_PRIVATE_KEY` (secret), `LLM_MODEL_GENERATE`/`_EXTRACT`/`_INSIGHT` (`apac.amazon.nova-pro-v1:0`), `LLM_MODEL_VALIDATE`/`_EXPLAIN`/`_CLASSIFY` (`apac.amazon.nova-lite-v1:0`), `EMBEDDING_MODEL_ID=apac.amazon.titan-embed-text-v1`, `EMBEDDING_DIMENSIONS=1536`, `BEDROCK_MAX_CONCURRENCY`, `EMAIL_PROVIDER=resend|smtp`, DB pool settings per process role, Celery limits, `OTEL_EXPORTER_OTLP_ENDPOINT`, `SENTRY_DSN` (optional).

**Dropped:** `RAZORPAY_PLAN_*` (no subscriptions), `AWS_IVS_*`/`AWS_CHIME_*` (no live classes), `FIREBASE_*` (until push notifications), `PLATFORM_ADMIN_SEED_*` (replaced by the `create-admin` CLI, so no passwords in env), `USE_SES` (ambiguous; replaced by `EMAIL_PROVIDER`), `SECRET_KEY`/`ALGORITHM` (replaced as above).

---

## 20. Frontend impact (for the frontend team)

1. Auth: change the prefix `/api/v1/g/auth/*` → `/api/v1/auth/*`. Payloads are unchanged, and the extra `role` in register is accepted and ignored. `googleComplete` is no longer needed (the response never has `needs_role_selection`). `GET/PATCH /auth/me` still work; `/users/me` is the canonical path.
2. **Required: store the new refresh token on every refresh.** `POST /auth/refresh` rotates the pair and returns `{access_token, refresh_token}`. The current `tryRefreshToken()` saves only `access_token`, so after the 30-second reuse grace the old refresh token counts as stolen and the user is signed out on their second refresh (~30 minutes in). Fix: call `setTokens(data)` instead of saving only the access token.
3. Add a terms checkbox (as in the design) and send `accept_terms: true` with `/auth/register` and `/auth/google`. Without it no consent is recorded (decision D9).
4. Error parsing: read `error.message` / `error.code` from the envelope. The current parser reads `detail`, so today it falls back to generic text such as "Invalid credentials".
5. Replace the hard-coded `EXAM_CATALOG` with `GET /api/v1/exam-categories` (categories with their exams), `GET /api/v1/exams/{slug}`, `/syllabus?stage=` and `/pattern?stage=`. Store the exam **slug**; the frontend's slugs already match the seeded ones.
6. Onboarding and "my exam" use `PUT /api/v1/users/me/onboarding` and `GET/PUT/DELETE /api/v1/users/me/exam-goals/{exam_slug}` instead of localStorage.
7. Replace subscription/credit billing with product → quote → order → Razorpay **order** checkout (`openRazorpayOrderCheckout` already exists) → verify (Phase 3).
8. Test runner: start/resume attempt, bulk answer saves with `client_seq`, submit, then fetch the result (answers only after submit). The timer uses the server's `deadline_at` (Phase 4).
9. Remove teacher/school-admin UI and pricing (C1). The AI tutor and "quiz from PDF" screens wait on Q5.
10. PYQs (Phase 2a):
    - Paper list: `GET /api/v1/exams/{slug}/pyq/papers?stage=&year=&cursor=` (public, newest first). Paper detail: `GET /api/v1/exams/{slug}/pyq/papers/{paper_code}`.
    - Questions need a signed-in user: `GET …/pyq/papers/{paper_code}/questions` (a whole paper in question order) and `GET /api/v1/exams/{slug}/pyq/questions?subject=&topic=&subtopic=&year=` (topic, subject or year-wise). Pass `topic` together with its `subject`.
    - `view=study` (default) includes `correct_options` and explanations. `view=practice` never does, so use it to let a student attempt first.
    - `lang=hi|en` returns one language and falls back to the other if a question lacks it. Omit `lang` to get every available translation (bilingual display).
    - `access: "free_preview"` in a response means only free-preview papers are included: show an "unlock all PYQs" prompt. A locked paper returns 403 `entitlement_required`.
    - Pagination is `{items, next_cursor, has_more}`: pass `cursor=next_cursor`.
    - "Report this question": `POST /api/v1/questions/{id}/report {reason, details?}`. Reasons: `wrong_answer`, `wrong_question`, `typo`, `translation_issue`, `missing_diagram`, `duplicate`, `other`. It is idempotent per student.
11. PYQs, continued (Phase 2b):
    - Every PYQ now carries `source`: `{exam_slug, exam_name, paper_code, paper_title, exam_date, is_partial}`. With a shared pool (D13) this can be a **different exam** than the one being browsed, e.g. a BPSC aspirant sees "BSSC अंकेक्षण (Auditor) परीक्षा, 07.10.2012". Always show it under the question.
    - `is_partial: true` means the paper is known only in part (from a compilation book): don't show "Question 7 of 100", don't offer "attempt the full paper", and expect `question_number: null`. Such lists page in import order; keep using `next_cursor`.
    - Questions may carry `media`: `[{placement, url, alt_text, width, height}]`. `placement` is `stem`, `option_A`…`option_H` or `explanation`; render an option's image next to that option. The `url` is short-lived (15 minutes by default) — fetch it, don't store it. The practice view never includes explanation images.
