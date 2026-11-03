# Phase 3 — Commerce & entitlements: implementation report

Branch `phase/3-commerce` · 2026-09-30 · plan §11 (Commerce plan), phase row in plan §16.

## Exit criteria (plan §16)

| Criterion | Status |
|---|---|
| Concurrency tests #4–#8, #18 pass | ✅ `tests/integration/test_commerce_concurrency.py` (5 tests, each asserting the resulting invariant, not just "no exception") |
| End-to-end purchase in Razorpay test mode on staging | ⚠️ Not run — AWS staging is deferred (owner decision, Phase 2a). Verified end-to-end locally against a fake gateway (`FakeGateway` implementing the same `PaymentGateway` protocol as the real Razorpay adapter) and against the real Razorpay HMAC/webhook-signature code paths with real signing. |
| Matrix covers all routes so far | ✅ `tests/unit/test_route_policies.py`'s route-coverage guard walks every registered route generically — no changes needed; verified it enumerates all 23 new commerce routes |

## Data model (migration `0f421da877a7`, revises `0004`)

`Product(exam, type, validity) → ProductComponents → (on payment) Entitlements(exam, type[, scope], expiry)`, exactly as plan §11.1. New tables: `products`, `product_components`, `product_prices`, `orders`, `order_items`, `payments`, `payment_events`, `refunds`, `entitlements`.

Key constraints, all hand-reviewed after autogenerate:
- `excl_product_prices_no_overlap` — a GiST exclusion constraint on `(product_id, tstzrange(valid_from, coalesce(valid_to, 'infinity')))` so a product can never have two prices active at once (plan §11.5).
- `ix_entitlements_one_active_per_scope` — a partial unique index on `(user_id, exam_id, entitlement_type, course_id, test_series_id) WHERE status = 'active'`, `nulls_not_distinct=True`. This is the database-level guarantee behind "supersede on upgrade": the old row must leave `active` status before the new one can be inserted, or Postgres rejects it. Verified directly in `test_commerce_entitlements.py` with `pytest.raises(IntegrityError)`.
- `ck_orders_total_matches_lines`, `ck_order_items_line_total_matches` — arithmetic invariants enforced in SQL, not just in application code.
- `uq_payment_events_provider_provider_event_id` — the webhook dedupe key (plan §11.2's `ON CONFLICT (provider, event_id) DO NOTHING`).
- `uq_orders_user_id_idempotency_key` — the `POST /orders` idempotency key is scoped per user.
- `entitlements.superseded_by` is a self-referencing FK, made `DEFERRABLE INITIALLY DEFERRED` (see "Problems faced" below).

`alembic check` and a downgrade→upgrade round-trip both pass; the migration attaches the `set_updated_at` trigger to all five new tables that carry `updated_at`.

## Purchase flow (plan §11.2)

`POST /orders/quote` (price − upgrade credit) → `POST /orders` (Idempotency-Key; insert `created` in one tx, call Razorpay, then update to `pending_payment`) → client completes checkout → `POST /payments/razorpay/verify` (HMAC + Razorpay fetch) **and** `POST /commerce/webhooks/razorpay` (`payment.captured`/`order.paid`, signature verified over the raw body) both converge on `fulfill_order`, which is idempotent: a second call finds the order no longer in a fulfillable status and no-ops. Amount/currency mismatches set `needs_review` instead of granting entitlements.

## Upgrade path (plan §11.3)

`upgrade_price = max(0, combo_price − Σ credit(owned active components))`, credit = amount actually paid (not list price), snapshotted on `order_items.upgrade_credit` / `credited_entitlement_ids` at quote/order time and re-validated at fulfillment. On success the credited entitlement becomes `superseded` with `superseded_by` set; a product credited into an upgrade cannot be refunded separately (enforced in the refund service, tested in `test_commerce_refunds.py`).

## Refunds (plan §11.4)

Admin-initiated: `POST /admin/refunds/{id}/process` locks the payment row, calls the Razorpay Refund API outside the transaction, and a full refund revokes entitlements (partial does not, by default). Concurrency test #4 in `test_commerce_concurrency.py` fires 20 concurrent `process` calls at one refund and asserts exactly one succeeds, the rest get 409, and exactly one gateway call was made.

## Reconciliation (plan §11.2)

`reconcile_one` / the beat-scheduled sweep picks up orders stuck in `pending_payment` past a grace window and re-checks them against the (fake, in tests) Razorpay Orders/Payments API, fulfilling or expiring them. Concurrency test #5 runs 20 concurrent sweeps of the same stale order and asserts exactly one payment row results.

## Access policy integration (D10 closed)

`app/modules/questions/access.py::pyq_access` now calls `app.modules.commerce.access.has_active_entitlement` for a `TEST_SERIES_ACCESS` entitlement on the exam, replacing the Phase 2a interim rule. Staff keep unconditional full access, as before. No caller changes were needed — the function signature was designed for this in Phase 2a.

## Security

- Webhook signature verification is over the **raw request body** (not a re-serialized/parsed copy), constant-time compared, per plan §11.2 — tested directly with real HMAC signing in `test_razorpay_signatures.py` and `test_commerce_payments.py`.
- `payment_events` dedupe (`ON CONFLICT (provider, provider_event_id) DO NOTHING`) makes webhook replay a no-op even before fulfillment logic runs.
- Every commerce route is covered by the existing route-coverage guard and public/staff authorization matrix (`test_route_policies.py`); `test_commerce_api_auth.py` additionally checks 401/403/404 and that error responses use the project's standard envelope (`{"error": {"code", "message", "request_id"}}`).
- Money amounts are `Numeric`, never float, end to end; every amount column has a `>= 0` (or `> 0` for refunds) CHECK constraint, and order/order-item totals have arithmetic CHECK constraints so a bug can't silently persist an inconsistent total.
- No user-supplied free text reaches the payment provider or the database from an unauthenticated route — the webhook payload is only ever looked up by IDs already known to the system (`provider_order_id`/`provider_payment_id`), never used to construct queries or grant access directly.

## Operations

- Reconciliation runs on the existing Celery beat schedule (added to `app/workers/celery_app.py`), sweeping `pending_payment` orders past a configurable grace window — this is the recovery path for missed webhooks described in plan §11.2.
- New settings added to `.env.example`: order/refund timing (grace window, reconciliation interval) alongside the existing Razorpay test keys.
- `outbox('commerce.order_paid')` is emitted on fulfillment for downstream consumers (receipt email via `app/modules/commerce/emails.py`, analytics), following the same outbox pattern as every other domain event in the codebase — no new infrastructure was needed.

## Testing

56 new tests (all against a real Postgres/Redis via the existing SAVEPOINT-per-test harness; Razorpay is stubbed at the `PaymentGateway` protocol boundary, never the real network):

| File | Tests | Covers |
|---|---|---|
| `tests/unit/test_commerce_pricing.py` | 11 | Pure pricing/upgrade-credit math, Hypothesis property tests |
| `tests/unit/test_razorpay_signatures.py` | 5 | HMAC signature verification (checkout callback + webhook), constant-time comparison |
| `tests/integration/test_commerce_catalog.py` | 5 | Public product listing/detail, quote pricing incl. upgrade credit after a real paid purchase |
| `tests/integration/test_commerce_orders.py` | 6 | Order creation, Idempotency-Key reuse and per-user scoping, ownership scoping, already-owned rejection |
| `tests/integration/test_commerce_payments.py` | 6 | Webhook signature checks, fulfillment + entitlement grant, `payment_events` dedupe, verify/webhook convergence, amount-mismatch → `needs_review` |
| `tests/integration/test_commerce_refunds.py` | 5 | Refund preconditions, full refund revokes entitlement, duplicate-refund rejection, admin reject, staff-only enforcement |
| `tests/integration/test_commerce_reconcile.py` | 3 | Stale-order fulfillment, payment-less order expiry, grace-period boundary |
| `tests/integration/test_commerce_entitlements.py` | 2 | Combo-upgrade supersede, partial-unique-index invariant |
| `tests/integration/test_commerce_concurrency.py` | 5 | The required races — see below |
| `tests/integration/test_commerce_api_auth.py` | 8 | 401/403/404 and the standard error envelope on commerce routes |

**Concurrency tests** (plan §15 item 4, exit-criteria #4–#8/#18), each asserting the resulting invariant:
1. 20 concurrent `create_order` calls, same Idempotency-Key → exactly 1 order.
2. 20 concurrent identical webhook deliveries → exactly 1 `payment_events` row, 1 `payments` row.
3. 10 concurrent verify-path fulfillments racing 10 concurrent webhook deliveries for the same payment → exactly 1 payment row, 1 active entitlement.
4. 20 concurrent refund-process calls on one refund → exactly 1 succeeds, entitlement ends up revoked.
5. 20 concurrent reconciliation sweeps of one stale order → exactly 1 payment row.

Full suite: **416 passed, 1 skipped** (pre-existing: tesseract not installed, unrelated to commerce). `ruff check`, `ruff format --check`, `mypy` (CI scope: `app/`), and `lint-imports` all clean.

## Problems faced and how they were solved

1. **Docker Desktop wasn't running when this phase started**, blocking migration generation entirely. Restarted it, polled until the daemon responded, then proceeded — no other workaround was needed or attempted.
2. **The `set_updated_at` trigger was missing from all 5 new timestamped tables.** Autogenerate doesn't know about the project's shared trigger convention (`app/db/migration_helpers.py`), and this wasn't caught until `test_every_updated_at_column_has_its_trigger` failed. Fixed by hand-adding the `create_updated_at_trigger_sql` loop that every prior migration uses, and re-verified the upgrade/downgrade round-trip.
3. **A real concurrency bug in the upgrade-supersede path**: `fulfillment.py` set the old entitlement's `superseded_by` to the new entitlement's id *before* the new row existed, in the same transaction — this threw `ForeignKeyViolation` on every genuine upgrade purchase (buying a COMBO after owning a component), a path that had no test until this phase. Fixed by making `entitlements.superseded_by` `DEFERRABLE INITIALLY DEFERRED` (checked at commit, not immediately) in both the model and the already-applied migration. The partial unique index on active entitlements didn't need the same fix — a row leaves `active` before the replacement is inserted, so there's never a window with two active rows.
4. **The 20-way concurrency tests needed real DB contention, not connection-pool starvation.** The default pool (5 connections) would serialize the "concurrent" calls before they reached Postgres. A dedicated `commerce_settings` fixture raises the pool size to 30 for these tests only.
5. **Rate limits would have made HTTP-level 20-way bursts meaningless** (order creation is rate-limited 10/min). The concurrency tests call `CommerceService`/webhook handlers directly, which still exercises the real Postgres `ON CONFLICT`/unique-index paths end to end — the same pattern already used by `tests/integration/test_outbox.py`'s own concurrency tests.

## Deviations from the plan

- **3b (GST invoices, sequential invoice numbering) is explicitly deferred**, as the plan specifies (pending Q3 / GSTIN confirmation). `gst_rate` and `tax_amount` columns exist and are populated; invoice generation is not built.
- Staging verification of the real Razorpay test-mode flow was not run — AWS staging remains deferred by owner decision since Phase 2a. Local verification used a fake gateway implementing the same protocol.

## Remaining risks / not verified

- No real Razorpay sandbox call has been made (only HMAC/signature logic against real Razorpay-shaped test credentials, and a fake gateway for the order/payment lifecycle). Should be exercised against Razorpay's actual test mode before the first paid launch.
- Refund policy edge cases beyond "full refund revokes, partial doesn't" (e.g. multiple partial refunds summing to a full refund) are not tested.
- No load test (plan §96–§97) of the purchase flow has been run; only correctness-focused concurrency tests exist.
- **AI quota counters/ledger were not built.** The plan's Phase 3 row lists "AI quota counters/ledger (used from Phase 6)" as a Phase 3 deliverable, alongside products/orders/entitlements. This phase did not implement them — no `ai_quota_counters` table, no ledger, no free-tier quota logic (plan §11.6's `free_monthly` / `exam:<id>:daily` keys). This is a genuine omission against the plan, not a deferral like 3b; it should be picked up either before Phase 3 is called closed or explicitly rescheduled into Phase 6 with the owner's sign-off.
