# Phase 0 summary — Foundation

**Dates:** 28–29 Sep 2026 · **Branch:** `phase/0-foundation` (pushed, no PR) · **Result:** done
Technical detail lives in [PHASE_0_REPORT.md](PHASE_0_REPORT.md); this file is the short story.

## What was done

- **Plan.** Audited the workspace (old QuizerAI backend, Next.js frontend, Expo app, designs) and wrote the V1 architecture plan, both as [a repo document](../SHIKSHAG_V1_BACKEND_PLAN.md) and as a shareable artifact.
- **Project skeleton.** Python 3.13 project managed by uv with a lockfile, and a FastAPI app factory with strict settings: deployed environments refuse to start with weak secrets.
- **Cross-cutting building blocks.** Structured logging that hides credentials. One error format for every endpoint. Request IDs and metrics. Health checks. Time-ordered IDs (UUIDv7). Page-by-cursor helpers. Redis rate limiting.
- **Database layer.** Async SQLAlchemy + psycopg 3, connection pools and timeouts per process type, and a retry for transient database errors. Alembic migration `0001` installs the PostgreSQL extensions, the `updated_at` trigger function and the outbox tables.
- **Reliable background work.** A transactional outbox: an event is saved in the same transaction as the change that caused it, a relay sends it to Celery, and consumers apply it exactly once even when it's delivered twice.
- **Workers.** Celery with separate queues (critical, default, ai, ingest), so AI jobs can never block payments.
- **Bedrock.** A small client for Nova (structured JSON via tool use) and Titan V2 embeddings, plus a spike script that checks the real AWS account.
- **Containers and CI.** A Docker image (non-root, 397 MB) and a Compose stack (db, redis, migrate, api, worker, beat). A GitHub Actions workflow runs lint, types, module boundaries, tests on real PostgreSQL/Redis, migration checks, dependency audit, secret scan and image scan.
- **Proof.** 91 tests pass. An event travelled API → database → relay → worker in about 0.1 s, exactly once. Four relays running together never sent an event twice.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **The C: drive was full** (8 MB free). Docker Desktop's image store threw I/O errors and the image build failed. | Stopped only our own containers and deleted only our own uv download cache (185 MB). Docker restarted and recovered with ~11 GB free, and the image was rebuilt as a single build instead of four parallel ones. Other projects' images and caches were left alone and flagged for you (~60 GB images, ~20 GB build cache, 1.6 GB pip cache reclaimable). |
| 2 | **Every usual local port was taken** (5432, 5433, 6379, 6380, 8000) by your other projects. | The Shikshag stack uses **5442** (Postgres), **6390** (Redis) and **8020** (API). |
| 3 | **`uv` wasn't installed**, and after installing it wasn't on PATH. | Installed from PyPI into the user site-packages and run as `python -m uv`. |
| 4 | **psycopg's async mode doesn't work on Windows' default event loop**, so tests and the dev server would crash on this machine. | Tests use a selector event loop through pytest-asyncio's new loop-factory hook (the old `event_loop_policy` fixture is deprecated in pytest-asyncio 1.4; confirmed by reading the plugin source). Alembic uses a synchronous connection, so it needs no event loop. The API runs in Docker, where the problem doesn't exist. |
| 5 | **Titan Text Embeddings V1, chosen in the plan, doesn't exist in `ap-south-1`.** The model ID copied from QuizerAI's config is rejected as invalid. | Listed what the region actually offers (Titan V2, Cohere Multilingual v3, Cohere v4) and measured the alternatives. **You chose Titan V2**, so config, client and tests were updated and a live call confirmed a 1024-dimension vector. |
| 6 | **Nova failed to generate Hindi questions as JSON.** Tool-use and plain JSON both failed on almost every attempt, while English worked. | Diagnosed with stop reasons and token counts: Nova escapes every Devanagari letter as `\uXXXX` inside JSON, making output ~14× longer (≈3,800 vs ≈280 tokens) and then malformed. A tag format (`<question>…</question><A>…</A>`) avoids JSON entirely and passed 4/5 on Nova Pro. The plan now says: English uses tool-use JSON, Hindi uses tags, validated with the same schema. |
| 7 | **Nova Lite couldn't follow the Hindi tag format** (it drops the `<B>` option). | Hindi generation stays on Nova Pro; Nova Lite keeps the checking and explanation work. |
| 8 | **Cohere Multilingual v3 was blocked by billing:** its AWS Marketplace subscription failed with `INVALID_PAYMENT_INSTRUMENT` after the first call. | Documented it (nothing was subscribed). Cohere stays the fallback if Titan V2's Hindi↔English matching proves too weak in Phase 6. |
| 9 | **Prompt caching missed some of the time** on Nova. | Traced to the `apac.` profile sending calls to different regions, each with its own cache. Documented: expect partial, not guaranteed, cache savings. |
| 10 | **A config bug the unit tests missed:** `EMBEDDING_DIMENSIONS=1024` from `.env` arrives as the string `"1024"`, which a `Literal[256, 512, 1024]` field rejects, so the app wouldn't start. | Caught by the live check against real settings. Changed to an integer with an allowed-values check, and added tests that load the value from the environment the way production does. |
| 11 | **Log noise:** Celery wrote two INFO lines every second for the outbox relay (~170,000 lines a day per worker). | Silenced Celery's per-task chatter. Our tasks log what matters themselves, and failures are still logged. |
| 12 | **Windows line endings:** your git setting would check files out with CRLF, which can break scripts and YAML inside Linux containers. | Added `.gitattributes` that pins LF for everyone. |
| 13 | **CI would never run:** it was set to run on `main` and on PRs, but phases are pushed to their own branches without PRs. | CI also runs on pushes to `phase/**` branches. |
| 14 | **Unknown which Google client ID is Shikshag's.** | Per your answer, both are accepted. A check of the frontend config shows it uses the second one. |
| 15 | **Smaller build-time issues:** two tests rolled back a transaction in a risky way, one test sent a header httpx refuses to send, and a handful of lint/type findings. | Rewrote the tests to simulate a real failed transaction, replaced the header case, and fixed every lint and mypy finding. All gates are green. |

## Not finished or not verified

- **CI result unknown.** The repository is private, and the `gh` CLI isn't installed, so I couldn't see the first run. Check <https://github.com/kunal12kumar/shikshakg_backend_new/actions>.
- The thin Celery wiring is verified by running the Docker stack, not by pytest (a Celery test is planned for Phase 1).
- No AWS staging environment yet. That's Phase 1.
- Titan V2's weak Hindi↔English matching (0.32 on the same question) needs a proper measurement in Phase 6.
