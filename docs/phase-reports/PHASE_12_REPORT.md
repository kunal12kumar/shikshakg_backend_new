# Phase 12 report — Push notifications (ADR 003 built for exam events)

Branch `phase/12-push-notifications` · 2026-10-02 · decision record: [`docs/adr/003-push-notifications.md`](../adr/003-push-notifications.md).

## Architecture
- `app/platform/push/`: `PushSender` protocol; `ConsolePushSender` (dev/test; logs title/body, never the token); `FcmPushSender` (HTTP v1: RS256 service-account JWT -> access token cached until 60 s before expiry -> `messages:send`; one forced refresh on 401). Error mapping: 404 or `UNREGISTERED` -> `InvalidTokenError` (disable the device); 401/403/429/5xx, network errors and a failing token endpoint -> `TransientPushError`; other 4xx -> `PermanentPushError`. **Never run against real FCM.**
- `app/modules/notifications/`: `models.py` (`push_devices`, `notification_preferences`, `notification_deliveries`), `service.py` (devices, preferences), `router.py`, `policy.py` (pure: quiet hours, local day, backoff), `content.py` (pure wording, en/hi), `dispatch.py` (producers and sender).
- Workers: `app/workers/tasks/notifications.py` (`handle_exam_event_published`, `schedule_reminders` daily 02:30 UTC = 08:00 IST, `send_due` every 60 s), `default` queue. `WorkerResources` gained `push_sender`.
- Exam events (Phase 11) now publish outbox event `examevents.published` in the publishing transaction (first publish and published corrections; a repeat publish emits nothing). Route registered in `app/platform/outbox/registry.py`.
- Settings: `PUSH_PROVIDER` (console/fcm), `PUSH_ENABLED` (**off by default**; also the kill switch), `FCM_SERVICE_ACCOUNT_JSON` or `FCM_SERVICE_ACCOUNT_FILE`, `PUSH_DAILY_CAP`=3, `PUSH_QUIET_START_HOUR`=21, `PUSH_QUIET_END_HOUR`=7, `PUSH_MAX_ATTEMPTS`=5, `PUSH_SEND_BATCH`=200, `PUSH_MAX_DEVICES_PER_USER`=10. Deployed environments start fine with push off; they refuse `console` when push is enabled, and refuse `fcm` without credentials.

## Database (migration `6b58c7161fa1`, round-tripped, `alembic check` clean)
- `push_devices`: unique token, platform check, `disabled_at`/`disabled_reason` paired; partial index on active devices by `(user_id, last_seen_at)`.
- `notification_preferences`: PK `(user_id, category)`; no row means off.
- `notification_deliveries`: unique `(dedupe_key, user_id)`; status, variant and category checks; `(status = 'sent') = (sent_at IS NOT NULL)`; partial index on due rows `(not_before) WHERE status='pending'`; partial index `(user_id, sent_at) WHERE status='sent'` for the cap.
All three cascade from `users`.

## Endpoints (signed in, rate limited, `Cache-Control: private, no-store`)
`GET /notifications/preferences`, `PUT /notifications/preferences/{category}`, `GET /notifications/devices`, `POST /notifications/devices` (upsert by token; a token moves to the account that registers it; format check -> 400 `invalid_push_token`), `DELETE /notifications/devices/{id}` (own only, else 404).

## Flow and rules
1. **Queue:** one `INSERT ... SELECT ... ON CONFLICT DO NOTHING` for students who follow the event's exam, opted in, have an active device and an active, non-anonymised account. Dedupe key: the outbox event id (publish) or a UUID5 of `(event id, variant)` (reminders).
2. **Claim:** a batch of due rows with `FOR UPDATE SKIP LOCKED`, a 5-minute lease in `locked_until` and `attempts + 1`.
3. **Decide at send time:** event still published; for reminders the date still matches (`7` or `6` days, `1` or `0`); still opted in; has an active device; daily cap (local day); quiet hours (defer to the window end, attempts not counted).
4. **Send** to each device outside any transaction; **record** each student's result immediately. Any device delivered -> `sent`. All tokens invalid -> `skipped_no_device`, devices disabled. Transient only -> back to `pending` with 2/4/8... minute backoff (max 1 h), `failed` at `PUSH_MAX_ATTEMPTS`. Permanent only -> `failed`.

## Tests (63 new)
- Unit (33): quiet-hour edges (wrap past midnight, same-day window, no window, other time zone, daylight-saving change, bad zone name), local-day boundary, backoff; wording per variant and language, tentative/cancelled, clipping, nothing personal; the FCM sender against a mock transport (request body and bearer header, signed assertion verified with the public key, token caching and expiry, 401 refresh, error classification table, network failure); settings rules for console/fcm in deployed environments.
- Integration (30 in `test_push_notifications.py`, real PostgreSQL, scripted sender): opt-in defaults and auth; device register/refresh/move/limit/remove and refusals; the eligibility matrix (seven kinds of ineligible student); idempotent queueing; delivery content and no personal data; Hindi; daily cap and the next day; quiet-hours deferral; invalid tokens; retry, backoff, give-up and recovery; permanent failure; re-checks at send time; kill switch; four concurrent senders (each message once); lease expiry; reminder schedule (7 and 1 days, kinds, cancelled, over, idempotent) and moved-date drop; outbox emission and replay; database constraints; task and beat registration.
- Mutation checks: removing `SKIP LOCKED` and the lease makes the concurrency and lease tests fail.

## Gates
ruff, format, mypy (206 files), import-linter (4 kept), `alembic check`, sketch checker (9 remaining sketches). Full suite: see the closing line.

## Security and privacy
Device tokens are bearer-like identifiers: never logged, never returned to other students, token format restricted, cascade-deleted with the account. Message text and payload hold only exam name, event title, date, exam slug, event id and variant; a tap must open an authenticated screen. Opt-in is per category and off by default. The Firebase key is a `SecretStr` and only read at startup.

## Not verified / remaining risks
- **FCM, partly verified:** on 2026-10-02 `scripts/check_fcm.py` signed in to Google with the real service account (project `shikshakg-404ab` as configured by the owner) and FCM answered a fake device token with `400 INVALID_ARGUMENT`, which proves the sign-in, the scopes and the API being enabled. **Real delivery was then confirmed on 2026-10-03:** with a token from `tools/push-test` (a Chrome browser), `scripts/check_fcm.py` sent two messages through our `FcmPushSender`; FCM accepted both and the open test page received them (shown in its log). **Full flow verified the same day** against the local Docker stack (rebuilt API, worker and beat with this code, real FCM): a student followed SSC CGL, registered the browser token and opted in; an admin published an exam date; the outbox relay, the queue step and the sender delivered it in 46 seconds (`notification_deliveries`: `sent`, `new`, `devices=1`; worker log `push.sent provider=fcm`). The test date was retired afterwards. Not yet verified: whether the operating-system pop-up shows with the browser in the background, and phones. Note FCM answers a malformed token with INVALID_ARGUMENT, which we treat as a permanent failure (not as an invalid device), so a client that registers garbage keeps failing rather than being disabled; registration refuses most malformed tokens by format.
- No mobile app or web client exists to register tokens or ask for permission; web push may need a service worker and extra configuration.
- Hindi text unreviewed. Limits are placeholders. Legal adequacy of the opt-in is unchecked.
- Load: the queue step is one SQL statement and the sender handles 200 per round at one send per device; I did not measure fan-out to a large audience or provider throughput, and there is no EXPLAIN for the claim query.
- No retention job for old `notification_deliveries` or long-unused devices; no staff view of failed deliveries; an operator has to query the table.
- `process_due` sends sequentially within a batch, so a slow provider slows the tick; the 5-minute lease assumes a batch finishes in that time.
- The reminder job runs once a day (08:00 IST). If it is down all of a reminder day, that reminder is lost; a late run the same day still queues it.

## Open owner decisions
See `PHASE_12_SUMMARY.md`.

Full suite: 1113 passed, 1 skipped (tesseract not installed), run in two halves (831 + 1 skipped, then 282, the last one after the migration fix was re-run on its own) with nothing else touching the database. An earlier run reported failures: one was a real regression from this phase (production settings refused to start unless push was configured; push is now off by default), one was a real omission (`notification_preferences` has `updated_at` but no trigger; the migration test caught it and the migration now adds it), and the rest (errors and a flaky concurrent-registration test) appeared only when I ran other pytest processes against the same database at the same time and did not recur on a clean run.
