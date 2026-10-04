# Phase 21 report — launch readiness

Branch `phase/21-launch-readiness`, base `phase/20b-quiz-from-notes` · 2026-10-04 · plain-language version: [`PHASE_21_SUMMARY.md`](PHASE_21_SUMMARY.md). No migration, no new table. New: `app/core/config.py` launch gates, `baseline_limit` in `app/core/rate_limit.py`, `METRICS_TOKEN`, scripts `backup_restore_drill.sh` and `load_test.py`, docs `LAUNCH_CHECKLIST.md`, `RUNBOOK.md`, `adr/007-video-delivery.md`. Two other repos were touched: Next.js 16.3.8 in the website (`f12-security-update`) and the console (`a9-security-update`).

## Launch gates (`Settings._launch_gate_problems`)

Added to the existing deployed-config check (staging and production; every problem is reported at once): `CORS_ORIGINS` non-empty and all `https://`; `TRUSTED_PROXY_HOPS >= 1`; `CLAMAV_HOST` set and `UPLOAD_SCAN_REQUIRED=true`; `METRICS_TOKEN` set when `METRICS_ENABLED`; the three Razorpay values all set or all unset; in production all three set and `RAZORPAY_KEY_ID` starting `rzp_live_`. `tests/conftest.py` gained `SAFE_DEPLOYED`, a configuration that passes every gate, which `test_config.py` and `test_fcm_sender.py` now start from. 7 new tests.

## Rate-limit floor

`baseline_limit` is a dependency of the `/api/v1` router: per client address (`BASELINE_LIMIT_PER_IP`, default 1,200 a minute, using the trusted-proxy-aware address) and, for a request with a bearer token, per token (`BASELINE_LIMIT_PER_TOKEN`, 240). `0` turns either off. `POST /payments/webhooks/razorpay` is exempt. Fails open when Redis is down, like every other limit. Test settings default both to 0. Tests: token independence, the address limit with a forwarded header (the last entry the proxy wrote, so a client cannot choose its address), switch-off and the webhook exemption (3 integration tests), plus a static check that the router carries the dependency and nothing under `/api/` is mounted outside it. The audit that prompted it counted the route handlers lacking a call to `enforce_rate_limit`: 19 write and 39 read routes among the student and public ones (a handful, such as sign-in, use a `Depends(rate_limit(...))` and so were counted although limited).

## Authorization on every route (`tests/integration/test_authorization_matrix.py`)

Walks the real app's routes (259 under `/api/v1`, 143 of them admin), substitutes random UUIDs for path parameters and sends `{"unexpected": true}` bodies. No token: 401 on every non-public route (more than 200 checked). Student: 403 on all admin routes (more than 100). Content editor: 403 on the 30 administrator-only routes. A fourth test confirms an editor does reach `/admin/current-affairs` and `/admin/dashboard/stats`, so the guard is not "deny all". No route was found wrong.

## Other security changes

- `/metrics` answers 404 unless the request carries `Authorization: Bearer <METRICS_TOKEN>` (constant-time compare); open when no token is configured (local development).
- A crash logged `path=scope["path"]`, which for `/files/{token}` is the signed link; it logs the route template now. A test uses `capture_logs`.
- Reviewed every `log.*` call for emails, tokens, bodies and message text: none in the routes added since phase 15 (the tutor and quiz jobs log ids, counts, model and token counts). The console email and push senders print message bodies; deployed settings already refuse them.
- `pip-audit` over `uv export` (278 pinned lines): no known vulnerabilities.
- `npm audit --omit=dev`: Next.js 16.0.0 to 16.3.5 critical (RCE on Windows-hosted servers, in the image optimiser with AVIF, in `next/og`) and `sharp` high, in both frontends, fixed by 16.3.8 (sharp 0.35.5). The console then audits clean. The website keeps 4 high advisories: `firebase` > `@firebase/firestore(-compat)` > `@grpc/grpc-js`. The site imports only `firebase/app` and `firebase/messaging` (`src/lib/push/push.ts`), the offered fix is `npm audit fix --force`, and I did not apply it. Both apps are static exports, so a Next server is not part of a deployment.

## Frontend checks after the Next.js update

Website: type check and production build pass; `npm run e2e` has 4 failures, `/study-plan` and `/dates` at 360 and 1280 px, all `color-contrast` on `.bg-success/10` (the "confirmed" badge). I rebuilt on the old lockfile (Next.js 16.3.1) and the same four fail, so they are not caused by the update. Console: type check and build pass; its e2e run is recorded below.

Console e2e (`npm run e2e`, 6.7 minutes, mock mode): **112 passed, 2 skipped, 1 failed**. The failure is `imports.spec.ts` "A3: JSON imports, a bad file is explained before upload; a mixed file imports what it can and explains the rest": after the mixed import the list of failed records is empty where one row was expected. It fails the same way when I rebuild the console on its previous lockfile (Next.js 16.3.1), so it is not caused by the update. The cause was not investigated; it looks like a mock-data or date problem in the console.

## Backup and restore drill

`scripts/backup_restore_drill.sh [container] [user] [database]`: `pg_dump -Fc` inside the container, `CREATE DATABASE` for a scratch copy, `pg_restore --exit-on-error`, then compares the row count of every user table, `alembic_version` and `pg_extension`, and drops the scratch database on exit. Run on 2026-10-04 against the local `shikshag` database: 2,730,591 bytes dumped in 3 s, restored in 3 s, 83 tables and 8,031 rows identical, migration `03324b4538f9` on both, extensions `btree_gist pg_stat_statements pg_trgm plpgsql vector`. (That local database is on an old migration because the local stack has not been rebuilt since phase 14; the drill does not care.) Row counts are exact counts, not statistics.

## Load test (`scripts/load_test.py`)

GET-only, httpx, per-route p50/p95/p99, request rate and status counts, exit 1 on any 5xx, more than 1 % unexpected statuses or a p95 above the limit; optional sign-in for the profile, inbox count, streak, daily goal, attempts and quota routes. Run on 2026-10-04 on a quiet machine against the local Docker API on port 8020 (an old image: it predates the baseline limit and everything after phase 14), public catalog routes only (no account was given, so the signed-in routes were not exercised), 20 concurrent workers for 30 s, about 9,100 requests: **no server errors**, p50 41 to 77 ms, p95 159 to 202 ms, p99 296 to 343 ms, about 44 requests a second per route (about 305 in total; an earlier 30 s run on the same machine gave 55 per route and p95 105 to 147 ms, so expect 25 % run-to-run noise). `/exams/{slug}/pattern` answers 404 because the first exam's first stage has no pattern entered yet; the script treats that as acceptable. The slowest route is the PYQ paper list. This is one laptop running the API, worker, database and Redis in Docker, so it shows the code is not doing anything pathological on these routes (no 5xx, no growth in latency), not what staging will do. Run it on staging with `--email` and `--password` of a test student for the signed-in routes, and with a higher `BASELINE_LIMIT_PER_TOKEN` or several accounts so the limiter does not answer 429.

## Lighthouse (first successful run)

Lighthouse 12 against the production build served by `scripts/serve-out.mjs`, mobile emulation with simulated throttling, driving Playwright's headless Chromium shell through a debugging port (the full Chrome binary fails to start here with a side-by-side configuration error, which is why earlier phases could not run Lighthouse). Results from `evals`-style JSON kept in the temp folder, not committed:

| Page | Performance | Accessibility | Best practices | SEO | FCP | LCP | TBT | CLS |
|---|---|---|---|---|---|---|---|---|
| `/` | 45 | 100 | 92 | 100 | 2.7 s | 20.7 s | 920 ms | 0 |
| `/about` | 62 | 100 | 92 | 100 | 1.8 s | 6.7 s | 550 ms | 0 |
| `/exams` | 66 | 100 | 92 | 100 | 2.0 s | 6.4 s | 400 ms | 0 |
| `/login` | 47 | 98 | 92 | 63 | 3.8 s | 6.6 s | 900 ms | 0.011 |

The home page transfers 3.5 MB: `dotlottie-player.wasm` 1,195 KB, about 490 KB of savings from better image delivery (for example `exams/state-psc.png`, 192 KB), about 380 KB of unused JavaScript, render-blocking resources worth about 800 ms, and 4.3 s of script start-up (7.7 s of main-thread work). The login page has no `main` landmark (an accessibility failure) and is blocked from indexing (intended). Every page logs browser console errors: the failed requests are Next.js prefetch files with `!` in their names (`__next.!KG1h....__PAGE__.txt`) that the local static server answers 404 for, which is probably an artefact of that server and has to be checked on the real host, and on `/login` Google's sign-in button iframe answering 403 for the placeholder client id. These numbers come from one laptop and a local server, so treat them as direction, not as a measurement of production; the largest items (the 1.2 MB player, the images, the script weight) are real regardless.

## Not done in phase 21

AWS staging and everything that waits on it; real Razorpay keys, purchase and refund; key rotation; VAPID; a ClamAV server; the video build (ADR 007 is a design); legal and Hindi review; a penetration test; per-feature switches to take the websites off sample data; fixing the website's performance and its two contrast failures.

## Full suite

1334 passed, 1 skipped (Tesseract is not installed here), 46 minutes 53 seconds (slow because other work shared the machine).
