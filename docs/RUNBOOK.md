# Runbook

For whoever is on call. Written 2026-10-04 from what the code and `docker-compose.yml` do; nothing here has been exercised on AWS yet, and a step that says "managed" will need its exact commands once staging exists. Update this file when you learn something.

## The parts

| Process | What it is | How many | Notes |
|---|---|---|---|
| `api` | `uvicorn app.main:create_app --factory` | As many as needed | Stateless. Port 8000. `GET /health/live` (is the process up) and `GET /health/ready` (database and Redis reachable; 503 when not) |
| `worker` | Celery, queues `critical,default,ai,ingest` | At least one that consumes **all four** | `critical` is email and payments, `default` is sweeps, notifications and announcements, `ai` is Bedrock-bound, `ingest` is PDF and import work. Give `ai` and `ingest` their own workers once load needs it, so slow jobs cannot delay email |
| `beat` | Celery beat, the scheduler | **Exactly one** | Two would run every schedule twice (sweeps are idempotent, but daily pushes and exam reminders would double-send until the delivery key stops them). Never scale it |
| `migrate` | `alembic upgrade head`, then exits | Once per release | Runs **before** the new api and workers |
| PostgreSQL | pgvector image, extensions `pg_trgm`, `btree_gist`, `vector`, `pg_stat_statements` | One primary | `vector` must be allowed on the managed instance |
| Redis | Rate limits, cooldowns, caches, Celery broker | One | Losing it fails the rate limiter open and delays background work; it does not lose data that matters |
| Storage | `STORAGE_LOCAL_ROOT` shared by api and worker (local disk today) | | Not production-grade: see `docs/adr/007-video-delivery.md` |

## Deploying

1. Build the image once; the same image runs `api`, `worker`, `beat` and `migrate` (`PROCESS_ROLE` decides).
2. Run `migrate` and wait for it to finish. Migrations are written to keep the **previous** release working (add columns and tables first, remove later), so a rolling restart after it is safe.
3. Roll `worker` and `beat` first, then `api`. The new API can write an outbox event that only the new code knows how to route; if the old relay meets it, it is retried with growing delays and marked `failed` after `OUTBOX_MAX_ATTEMPTS` (it is never dropped, but a failed event needs an operator; see "Useful commands"). Rolling workers first avoids that.
4. Check `GET /health/ready` on every API instance, `celery inspect ping` on workers, and the error rate for ten minutes.

### Rolling back

- **Code only:** redeploy the previous image. Safe, as long as step 2 only added things.
- **A migration:** `alembic downgrade -1` exists for each migration, but a few refuse by design when rows already use the new value (phase 20b refuses while any student quiz exists). Prefer a forward fix. If a downgrade is unavoidable, take a backup first.
- **Never** edit a migration that has run anywhere. Add a new one.

## Backups and restore

- **Managed database:** automated daily backups with point-in-time recovery on, retention at least 14 days, backups encrypted, copied to another region once the product has paying students. (Owner: 3.6 on the launch checklist.)
- **Prove it monthly:** `scripts/backup_restore_drill.sh <container> <user> <database>` dumps, restores into a scratch database, compares every table's row count, the migration version and the extensions, and drops the scratch database. It only reads the source. On 2026-10-04 it restored the local database (83 tables, 8,031 rows) in about 10 seconds with everything identical. For a managed database run the same four steps with the provider's snapshot-restore into a new instance, then `alembic current` and a row-count comparison against the source.
- **Files** (question images, PDFs, lectures): back up the storage volume or bucket separately; the database holds only their keys.
- **Restoring over production** is a decision for the owner, not a step in this file. A restore loses everything written after the backup (orders, attempts); payments can be reconciled from Razorpay's dashboard.

## Rotating secrets

| Secret | How | What users notice |
|---|---|---|
| `JWT_SECRET_KEY` | Set the new value on every api instance at once and restart | Access tokens signed with the old key are refused (401); refresh tokens are random values stored hashed in the database, not signed with this key, so signed-in clients refresh and carry on. Staff mid-action see one failed request |
| Razorpay key and secret | Create new keys in the dashboard, set `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET`, restart api and worker, then revoke the old key | None, unless an order was being paid at that moment |
| Razorpay webhook secret | Change it in the dashboard and in `RAZORPAY_WEBHOOK_SECRET` as close together as you can | Webhooks arriving between the two changes fail the signature and Razorpay retries them; reconcile any order stuck `pending` |
| FCM service account | New key in Google Cloud, set `FCM_SERVICE_ACCOUNT_JSON` (or the file path), restart api and worker, delete the old key | None; a failed send is retried |
| `RESEND_API_KEY` | Create, set, restart api and worker, revoke the old | None |
| `METRICS_TOKEN` | Change it here and in the scraper | A few missed scrapes |

## When something is wrong

| Symptom | Look at | Likely cause and first move |
|---|---|---|
| Students cannot sign in or load anything; `/health/ready` is 503 | Which check failed in the body | Database: connections exhausted or the instance is down; check the pool (`API_DB_POOL_SIZE`, max connections). Redis: the API keeps running and limits fail open |
| Emails or receipts not arriving | `outbox_events` rows with `dispatched_at` empty (pending) or `failed_at` set; the `critical` queue length | The `critical` worker is down, or `RESEND_API_KEY` is wrong (look for `identity.email_rejected` or `commerce.receipt_email_rejected` in the logs) |
| Paid order stuck `pending` | The webhook delivery list in Razorpay, `payments` and `order_payments` for the order | The webhook did not arrive or failed its signature (`RAZORPAY_WEBHOOK_SECRET`). Razorpay retries; the sweep also fetches the payment. Never mark an order paid by hand without looking at Razorpay |
| AI practice, tutor or quiz-from-notes failing | Logs `ai.tutor_failed`, `ai.source_job_crashed`, `ai.practice_job_crashed`; Bedrock throttling | Bedrock quota or access. Failed work refunds its quota unit by design; check `ai_quota_ledger` if a student says they were charged |
| Quiz-from-PDF refuses every PDF with `scan_unavailable` | ClamAV reachability from the API | `UPLOAD_SCAN_REQUIRED` is on and `clamd` is down. This is the safe failure; fix ClamAV rather than turning the setting off |
| Daily pushes or reminders sent twice | How many `beat` processes run | More than one beat |
| A rate-limit complaint behind a corporate or campus network | `baseline.ip` and `baseline.token` limits (1,200 and 240 a minute) | Shared address: raise `BASELINE_LIMIT_PER_IP` rather than turning it off; check `TRUSTED_PROXY_HOPS` is right, or every user looks like the load balancer |
| Disk filling | `STORAGE_LOCAL_ROOT/source-uploads` | Jobs that died before deleting a notes upload; the file is removed when its job ends, so old files there are safe to delete after a day |

## Useful commands

```bash
# Is the API ready, and which migration is the database on?
curl -s https://api.example/health/ready
docker compose run --rm migrate alembic current

# Operator commands (python -m app.cli --help lists them all)
docker compose exec api python -m app.cli create-admin --email ops@example.com --full-name "Ops Admin"
docker compose exec api python -m app.cli seed-catalog        # idempotent
docker compose exec api python -m app.cli reindex-embeddings   # after changing the embedding model

# A restore drill
bash scripts/backup_restore_drill.sh
```

Outbox events that ended `failed` (look first at `last_error` to see why; retrying without fixing the cause just fails again):

```sql
SELECT event_type, count(*), max(last_error) FROM outbox_events WHERE failed_at IS NOT NULL GROUP BY 1;
-- after the cause is fixed:
UPDATE outbox_events SET failed_at = NULL, attempts = 0, available_at = now()
 WHERE failed_at IS NOT NULL AND event_type = 'identity.verification_email_requested';
```
