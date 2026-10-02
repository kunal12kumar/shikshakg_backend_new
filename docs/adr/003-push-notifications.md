# ADR 003 — Push notifications (FCM)

Status: **proposed** · 2026-10-02 · sketch: `push_devices`, `notification_preferences`, `notification_deliveries`

## Context
V1 sends email only, through the outbox and a Resend consumer (plan §6.2: "email consumers now; in-app/push later"; `FIREBASE_*` settings were dropped "until push notifications"). Useful pushes exist already as events: a due revision, an exam date (ADR 002), a study-plan day. The frontend is a Next.js web app; I do not know whether a mobile app is planned.

## Decision (proposed)
- **Devices:** `push_devices(user, platform, token UNIQUE, last_seen, disabled_at/reason)`. The client registers on sign-in and refreshes the token; a token FCM reports as unregistered is disabled, not retried. A token moving to another account on the same phone re-points (unique token).
- **Preferences and consent:** per category (exam_events, revision_due, study_plan, current_affairs, offers) and channel. Everything is **off until the student opts in**; offers need the existing `marketing` consent. `user_consents.consent_type` would need a `push` value (a migration), or push permission is treated as the opt-in plus the preference rows; legal to confirm.
- **Sending path:** outbox event → consumer decides recipients and category → `notification_deliveries (event_id, user, channel)` primary key makes it idempotent (a retry or a duplicate event cannot send twice) → a Celery `push` queue → FCM HTTP v1. Delivery status is recorded: sent, skipped (preference / quiet hours / cap) or failed.
- **Limits:** a daily cap per student (placeholder: 3, offers 1 a week), quiet hours 21:00-07:00 in the student's timezone (`users.timezone` exists), deduplication of the same event, a global send rate under FCM quota, and a kill switch setting.
- **Content:** short and non-sensitive. No scores, no mistakes text, no payment details on a lock screen; a tap deep-links to an authenticated screen, which applies entitlements as usual (never a pre-signed content link in a payload).

## Consequences
- Reuses the outbox and idempotency patterns; new moving parts are the FCM credential, the queue and token hygiene.
- Reminders only help if the underlying data is right (ADR 002 staleness).
- Notification fatigue is the main product risk; caps and opt-in are the mitigation, not a guarantee.

## Rejected
- Sending from the request path (blocks, loses on failure).
- Opt-out defaults for non-essential categories.
- A third-party engagement platform now: cost and data sharing for a feature not yet proven.

## Open questions for the owner
1. Native mobile app, installed web app (web push), or neither? iOS adds Apple's push service. This decides the whole scope.
2. Which categories launch, and are "offers" wanted at all?
3. Legal view on consent wording and the `consent_type` change.

## Tests that would be required
Idempotent delivery under duplicate events; caps and quiet hours at timezone edges; disabled token handling with a fake FCM; preference and consent respected; exam isolation of exam-event recipients (goal exams only); no sensitive payload fields.
