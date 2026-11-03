# Launch checklist

Last updated 2026-10-04 (backend phase 21). Each row says who has to act, where it stands, and how anyone can check it for themselves. "Done" means verified in this repository or on this machine; it does not mean verified on AWS, because no AWS staging environment exists yet.

States: **Done** (built and tested here) · **Owner** (needs you: a key, an account, a person) · **Blocked** (waiting on another row) · **Open** (nobody has started).

## 1. Money

| # | Item | Who | State | How to check |
|---|---|---|---|---|
| 1.1 | Valid Razorpay **test** keys, then one real test purchase and one test refund end to end (website buy, admin refund screen) | Owner | Owner. The `rzp_test_` key in use was rejected by Razorpay with 401, so no purchase or refund has ever run against the real gateway; only a faked one | Run a purchase on staging; the order becomes `paid`, an entitlement appears, the webhook shows `processed`; refund it from the console and see Razorpay's dashboard agree |
| 1.2 | Live keys and the live **webhook secret**, webhook URL registered in Razorpay for `POST /api/v1/payments/webhooks/razorpay` | Owner | Owner. The server now **refuses to start in production** without all three, or with a `rzp_test_` key (`Settings._launch_gate_problems`) | `ENV=production` with a test key fails at start with "must be a live key" |
| 1.3 | Webhook reaches the API through the load balancer with the body untouched (the signature covers the raw body) | Owner | Blocked on 3.1 | Razorpay dashboard "send test webhook" returns 200 |

## 2. Keys and secrets

| # | Item | Who | State | How to check |
|---|---|---|---|---|
| 2.1 | **Rotate the Firebase service-account key** that was pasted into a chat during development, and delete the old key in Google Cloud | Owner | Owner (pending since 2026-10-02) | The old key id no longer appears under the service account's keys |
| 2.2 | Generate the **VAPID key** for web push and put it in the website's build settings | Owner | Owner. The code that uses it is on the website side; the backend sends through FCM only | A signed-in browser on staging receives a test push |
| 2.3 | Every secret in a secret store, none in the image or a file in git | Owner | Blocked on 3.1. The server already refuses a placeholder or short `JWT_SECRET_KEY`, console email and SQL echo when deployed | `git grep -nE "AKIA|-----BEGIN|rzp_(live|test)_"` is empty; `.env` is not tracked |
| 2.4 | The AWS keys that sit in the local `.env` are for development only; deployed services use an IAM role | Owner | Open | The staging task role, not static keys, has Bedrock access |

## 3. Environment

| # | Item | Who | State | How to check |
|---|---|---|---|---|
| 3.1 | An AWS staging environment that mirrors production: API, worker (all four queues), **one** beat, PostgreSQL with pgvector, Redis, object storage | Owner | Owner. The local `docker-compose.yml` is the reference | `GET /health/ready` is `ok` for database and redis; a worker `inspect ping` answers |
| 3.2 | **Startup refuses an unsafe deployment.** For staging and production: explicit https CORS origins, `TRUSTED_PROXY_HOPS` of at least 1, ClamAV configured and the scan required, `METRICS_TOKEN` (or metrics off), a strong JWT key, https `FRONTEND_URL`, real email, push either configured or off, Razorpay keys together (live in production) | Engineering | **Done**. 7 launch-gate tests in `tests/unit/test_config.py` | `python -m uv run pytest tests/unit/test_config.py` |
| 3.3 | `TRUSTED_PROXY_HOPS` equals the real number of proxies in front of the API (load balancer, CDN) | Owner | Blocked on 3.1 | Sign in from two networks; the rate limiter and logs see two different addresses |
| 3.4 | CORS origins are only the real website and console origins | Owner | Blocked on 3.1 | A request from another origin has no `Access-Control-Allow-Origin` |
| 3.5 | `/metrics` is scraped with the bearer token, and the load balancer does not expose it more widely than needed | Owner | **Done in code** (`METRICS_TOKEN`; without the token the route answers 404); the balancer rule is Owner | `curl /metrics` is 404, with the token is 200 |
| 3.6 | **Backups and a restore drill** | Owner for the managed database; Engineering for the script | Script **Done**: `scripts/backup_restore_drill.sh` dumped the local database (83 tables, 8,031 rows, 2.7 MB), restored it into a scratch database and found every table identical, the same migration version and extensions (including pgvector), in about 10 seconds in total. Managed backups with point-in-time recovery are Owner | Run the script monthly, and once on staging with the managed database's own dump |
| 3.7 | Migrations run once, before the new API and workers start (`migrate` job), and every migration after 2026-09 is additive first | Owner | Open for the pipeline. The compose file already orders it | Deploy pipeline step `alembic upgrade head` before the rolling restart; see `docs/RUNBOOK.md` |
| 3.8 | **ClamAV (`clamd`) next to the API**, `CLAMAV_HOST` set | Owner | Owner. The scan code is built and tested against a stand-in server; no real ClamAV has been run | Upload the EICAR test file as a PDF to quiz-from-PDF on staging: refused as `unsafe_file` |
| 3.9 | **Video at scale** (S3, direct upload, HLS, CDN) | Owner decision, then Engineering | Open. Design in `docs/adr/007-video-delivery.md`, with four questions for you; nothing built. Local disk cannot be the production store | The ADR's questions are answered |

## 4. Security pass

| # | Item | State | Evidence |
|---|---|---|---|
| 4.1 | Every non-public route refuses an anonymous caller with 401, every admin route refuses a student with 403, every administrator-only route refuses an editor with 403, tried with real requests (empty or wrong bodies, made-up ids) so a guard that runs after validation would show | **Done** | `tests/integration/test_authorization_matrix.py`, about 260 routes |
| 4.2 | A floor under every route: 240 requests a minute per bearer token and 1,200 per client address, on top of the stricter limits some routes set (sign-in, AI, tutor, quiz-from-PDF, and so on). The gateway webhook is exempt. An audit of the route handlers found 19 student write routes and 39 read routes with no limit of their own (a few, like sign-in, limit through a dependency instead) | **Done**. A test fails if a route is mounted outside the limited router | `app/core/rate_limit.py` (`baseline_limit`), `tests/integration/test_rate_limit.py` |
| 4.3 | Python dependencies audited | **Done**: no known vulnerabilities in the 278 pinned packages (`pip-audit`) | Run `uv export --no-hashes --no-emit-project > r.txt` then `uv tool run pip-audit -r r.txt --no-deps --disable-pip` |
| 4.4 | Website and console dependencies audited | **Done for the critical ones.** Next.js 16.3.1 had critical advisories (remote code execution in the Next server, the image optimiser and `next/og`). Both apps are static exports, so no Next server runs in a deployment, but both are now on 16.3.8. The console has 0 advisories. The website has 4 high ones left, all through `firebase` > `@firebase/firestore` > `@grpc/grpc-js`: the site only imports `firebase/app` and `firebase/messaging`, never Firestore, so it is not in the shipped bundle, and the only fix `npm audit` offers is a forced major change | `npm audit --omit=dev` in each repo |
| 4.5 | What routes log | **Done.** No request or response bodies, no tokens, no student text, no emails in any `log` call of the new routes. One leak found and fixed: a crash on `/files/{token}` logged the raw path, which contains the signed link; it now logs the route template. The console email and push senders print message bodies, but deployed settings refuse them | `tests/unit/test_errors_and_middleware.py` |
| 4.6 | Audit entries never hold a secret | **Done** (phase 18, `platform/audit/redact.py`) | `tests/unit/test_audit_redact.py` |
| 4.7 | Uploads: PDFs are screened (magic bytes, active content) and scanned before anything opens them; students' notes are deleted when the job ends | **Done** in code (phase 20b); the antivirus is row 3.8 | `tests/unit/test_source_quiz.py`, `tests/integration/test_quiz_from_source.py` |
| 4.8 | A penetration test by someone who did not write the code | Owner | Open. Not replaced by anything above |

## 5. Content

| # | Item | Who | State |
|---|---|---|---|
| 5.1 | Lawyer review of `/terms` and `/privacy` (they describe push, AI processing of notes and chats, payments, and retention, none of which a lawyer has read) | Owner | Owner |
| 5.2 | Native-speaker review of every Hindi string on the website and console | Owner | Owner |
| 5.3 | A real Hindi compilation PDF run through the admin extraction screen, with a person correcting the output | Owner | Owner. Only English test PDFs have been run |
| 5.4 | Retention: how long chats with the tutor, private notes quizzes, inbox rows, push delivery rows and old attempts are kept | Owner | Open. Nothing is deleted automatically today except what a student deletes |

## 6. Quality

| # | Item | State |
|---|---|---|
| 6.1 | Load test of the hot student routes | Script **Done** (`scripts/load_test.py`, public catalog and signed-in routes). Run once on a laptop against the local Docker API (public routes only): no errors, p95 159 to 202 ms at 20 concurrent users. That shows nothing pathological, not what AWS will do. Run it on staging with several accounts |
| 6.2 | Lighthouse budget on the website | **Run for the first time on 2026-10-04, and it misses.** Mobile, simulated slow network, production build served locally: performance 45 (home), 62 (about), 66 (exams), 47 (login); accessibility 98 to 100; best practices 92; SEO 100 (63 on login, which is meant to be hidden from search). Largest contentful paint 6.4 to 20.7 seconds. Causes found: the home page moves 3.5 MB, of which the Lottie player's WebAssembly is 1.2 MB, plus about 490 KB of avoidable image weight, about 380 KB of unused JavaScript and 4.3 s of script start-up. The login page has no `main` landmark. No budget number was ever agreed, so none is claimed as missed; these are the figures to improve. Engineering (frontend). Details in `PHASE_21_REPORT.md` |
| 6.3 | The website and console still on sample data for current affairs, daily quiz, announcements, inbox, streak, tutor, quiz-from-notes and the staff screens: each needs its mock switched off and its route path checked against `docs/FRONTEND_PUSH_INTEGRATION.md` (sections 10 to 14) and `shikshakg_admin_frontend/docs/BACKEND_NEEDS.md` | Engineering (frontend). Open. One mock flag covers the whole website; per-feature flags are needed first |
| 6.5 | One console e2e test fails (`imports.spec.ts` A3, the mixed JSON import's failed-records list is empty); it failed identically before the Next.js update | Engineering (frontend). Open |
| 6.4 | Two accessibility checks (contrast on a "confirmed" badge) fail on `/dates` and `/study-plan` in the website's e2e run, identically before and after the Next.js update | Engineering (frontend). Open |

## 7. Open owner decisions that change behaviour

From the earlier phases and not yet answered; each has a default that is built today.

- **Who writes current affairs every day** (editors write, administrators publish is built).
- **Tutor and quiz-from-notes quota** (5 tutor replies a day free and 30 paid; the quiz shares the practice quota of 3 a month free and 10 a day paid), whether the tutor is paid-only, and who may read students' tutor chats (administrators only, every read logged).
- **Streak rule, inbox retention, daily push cap**, and **whether staff receive announcements** (see the phase 16 and 17 summaries).
- **Email on suspension, resend activation, a read-only action-log role** (phase 18).
- **OCR for scanned notes** (phase 20b).
