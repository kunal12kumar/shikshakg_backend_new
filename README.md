# Shikshag backend

Backend for Shikshag V1, a student-first platform for competitive and government exam
preparation. It is a modular monolith: FastAPI + PostgreSQL 17 (pgvector) + Redis + Celery.

- **Architecture and roadmap:** [docs/SHIKSHAG_V1_BACKEND_PLAN.md](docs/SHIKSHAG_V1_BACKEND_PLAN.md)
- **Phase summaries** (what was done, problems faced, how they were solved): [Phase 0](docs/phase-reports/PHASE_0_SUMMARY.md), [Phase 1](docs/phase-reports/PHASE_1_SUMMARY.md), [Phase 2a](docs/phase-reports/PHASE_2A_SUMMARY.md), [Phase 2b](docs/phase-reports/PHASE_2B_SUMMARY.md)
- **Phase reports** (technical detail): `docs/phase-reports/PHASE_<n>_REPORT.md`

## Quick start (Windows, macOS or Linux)

Prerequisites: Python 3.13, [uv](https://docs.astral.sh/uv/) (`python -m pip install --user uv`)
and Docker Desktop.

```bash
cp .env.example .env                      # then fill JWT_SECRET_KEY and any external credentials
python -m uv sync                         # install locked dependencies into .venv
docker compose up -d                      # db, redis, migrate, api, worker, beat
```

The API is at <http://localhost:8020> (OpenAPI docs at `/docs` outside production).

First run only, load the starter catalog and create a staff account (its activation link appears
in the worker log locally, because `EMAIL_PROVIDER=console`):

```bash
docker compose exec api python -m app.cli seed-catalog
docker compose exec api python -m app.cli create-admin --email you@example.com --full-name "Your Name"
docker compose logs worker | grep email.console
```

| Service | Host port | Notes |
|---|---|---|
| API | 8020 | `/health/live`, `/health/ready`, `/metrics` |
| PostgreSQL 17 + pgvector | 5442 | user/password/db `shikshag` (local only) |
| Redis 7 | 6390 | cache, rate limits, Celery broker |

These ports avoid the other local stacks that already use 5432/5433/6379/6380/8000.

## Everyday commands

```bash
python -m uv run pytest                        # all tests (integration tests need: docker compose up -d db redis)
python -m uv run pytest tests/unit             # unit tests only, nothing else needs to run
python -m uv run ruff check . && python -m uv run ruff format --check .
python -m uv run mypy                          # strict type check of app/
python -m uv run lint-imports                  # module boundary contracts
python -m uv run alembic upgrade head          # apply migrations to DATABASE_URL
python -m uv run alembic revision --autogenerate -m "short description"   # then review by hand
python -m uv run alembic check                 # fails if models and migrations drift
python -m uv run python scripts/bedrock_spike.py   # re-check Bedrock access (makes real, cheap calls)
python -m uv run python -m scripts.explain_pyq_queries   # 217k-question EXPLAIN report (throwaway DB)
```

### Importing questions (JSON, spec §16 format)

Upload the file as the raw request body with a staff token. The worker imports it in the
background: poll the job and read the per-record report. Uploading the same file again is safe.

```bash
curl -X POST "http://localhost:8020/api/v1/admin/question-imports?filename=pyq.json&publish=false"   -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" --data-binary @pyq.json
curl -H "Authorization: Bearer $TOKEN" http://localhost:8020/api/v1/admin/question-imports/$JOB_ID
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8020/api/v1/admin/question-imports/$JOB_ID/items?status=failed"
```

Exams must exist in the catalog; add `create_missing_taxonomy=true` to create unknown subjects
and topics from the file's names. Imported questions wait in review unless `publish=true`, and
a paper appears to students only after `POST /api/v1/admin/papers/{code}/publish`.

### Extracting questions from a PDF

Upload the PDF as the raw body. The ingest worker lays it out, reads it with Tesseract (Hindi
model, in the image) and prepares every question for review. Nothing is imported or published
until staff approve it.

```bash
curl -X POST "http://localhost:8020/api/v1/admin/pdf-documents?subject=history&filename=book.pdf"   -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/pdf" --data-binary @book.pdf
curl -H "Authorization: Bearer $TOKEN" http://localhost:8020/api/v1/admin/pdf-documents/$DOC_ID
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8020/api/v1/admin/pdf-documents/$DOC_ID/questions?status=pending"
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8020/api/v1/admin/pdf-documents/$DOC_ID/approve-all
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8020/api/v1/admin/pdf-documents/$DOC_ID/import
```

`mode=compilation` (the default) reads a topic-wise book where each question cites its own
source exam; `mode=paper` reads one real paper and takes the exam, stage, code and date from the
query. Unmapped sources are fixed by adding `POST /admin/exam-source-aliases` and then
`POST …/resolve-sources`, which needs no re-reading.

On Windows, run the API itself through Docker (`docker compose up -d api`): psycopg's async mode
cannot use Windows' default event loop. The test suite already handles this.

## Layout

```
app/
  core/        config, logging, errors, ids (UUIDv7), pagination, rate limiting, redis
  db/          declarative base + naming conventions, engine/session, transient-error retry
  platform/    infrastructure adapters: outbox, llm (Bedrock), storage (files + signed URLs),
               email, payments (Razorpay gateway)
  modules/     domain modules: identity (accounts, sessions, profile), catalog (exams, syllabus,
               blueprints), questions (PYQ papers, bank, import, review, reports, sharing pools),
               pdf_extraction (PDF → layout → OCR → review → import), commerce (products, one-time
               Razorpay orders, payments, refunds, exam-scoped entitlements); later courses,
               assessments, …
  api/         middleware, health, metrics, /api/v1 router
  workers/     Celery app, per-process async runner, tasks and handlers
migrations/    Alembic (one file per change, always reviewed)
tests/         unit/ (no infrastructure) and integration/ (real PostgreSQL + Redis)
scripts/       operational scripts (Bedrock spike, PYQ EXPLAIN report)
```

Module boundaries are enforced by import-linter (see `pyproject.toml`): `core` imports nothing
from `app`, `db` depends only on `core`, `platform` never imports domain modules, and domain
modules never import the HTTP app or worker wiring.

## Conventions that matter

- **PostgreSQL enforces invariants.** Use unique, check and foreign-key constraints, and
  conditional `UPDATE … WHERE status = :expected RETURNING` for state transitions. Don't rely on
  check-then-act in Python.
- **Transactions live in services** (`async with session.begin()`) and never span external calls.
- **Side effects go through the outbox:** `publish_event(session, …)` inside the business
  transaction. Consumers call `claim_message(...)` in their own transaction so a redelivered
  event is applied once.
- **Every timestamp is UTC** (`timestamptz`, `app.core.time.utcnow()`). Money is `numeric` +
  `Decimal`, never float.
- **Errors use one envelope:** raise an `AppError` subclass. Validation errors never echo input
  back, and unexpected errors never leak internals.
- **Secrets stay in `.env` / Secrets Manager.** Deployed environments refuse to start with a weak
  JWT secret, SQL echo or wildcard CORS.
