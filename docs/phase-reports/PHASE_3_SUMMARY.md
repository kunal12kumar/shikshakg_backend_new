# Phase 3 summary — paying for the app

Branch `phase/3-commerce` · 2026-09-30 · technical details in [`PHASE_3_REPORT.md`](PHASE_3_REPORT.md).

## What was done

- **Students can now buy access.** Products (a Course, a Test Series, or a Combo of both) are priced per exam, and a purchase goes through Razorpay's standard checkout: quote → order → pay → verified twice (once when the browser returns, once by Razorpay's own webhook, so a closed tab or a flaky connection can't leave someone paid-but-locked-out).
- **Upgrading is cheaper than buying twice.** If you already own the Test Series for an exam and buy the Combo, the price you already paid is subtracted automatically, and your old entitlement is folded into the new one — nothing is double-charged, nothing is duplicated.
- **A missed webhook can't strand a payment.** Every 10 minutes, the app checks any order that's been sitting "waiting for payment" too long directly against Razorpay's own records, and fixes it up — pays it out if the money actually went through, expires it if it didn't.
- **Refunds are admin-approved, not self-serve**, and a full refund correctly takes away access; a partial one doesn't.
- **PYQ access now really checks what you own.** Since Phase 2a, everyone could see "free preview" questions and staff could see everything, as a placeholder. That placeholder is now replaced: a real Test Series purchase unlocks the full question bank for that exam, with no change needed anywhere else in the code that already called this check.
- **Money is handled carefully.** Every amount is stored as exact decimal (never a float that could round wrong), and the database itself refuses to save an order whose total doesn't match its line items, or a negative amount, or a user with two "active" purchases of the same thing at once — these aren't just checked in the application code, they're checked in the database, so a bug elsewhere can't slip past them.

## Problems faced and how they were solved

| # | Problem | How it was solved |
|---|---|---|
| 1 | **Docker Desktop wasn't running** when this phase started, so the database needed for the migration and every test was unreachable. | Restarted Docker Desktop and waited for it to come up rather than guessing at workarounds; once it responded, everything proceeded normally. |
| 2 | **A housekeeping trigger was missing on the five new money tables** (orders, payments, products, refunds, entitlements) — each of those tables is supposed to auto-stamp when it was last changed, and this one was forgotten. The project's own safety test caught it. | Added the missing piece and re-checked the migration both directions (apply, then undo, then apply again) to make sure it's solid. |
| 3 | **A real bug: buying a Combo after already owning the Test Series would have failed with a database error**, every time, because the app tried to mark the old entitlement as "replaced by" the new one before the new one existed yet. This had never been exercised by a test until this phase wrote one for the upgrade path specifically. | Fixed the database rule so it checks at the very end of the purchase, once both rows exist, instead of checking mid-way through. Confirmed the fix with a test that actually performs an upgrade purchase. |
| 4 | **Testing "20 people buy/pay/refund at the exact same time" needed real database traffic jams**, not just 20 requests that quietly queue up one-by-one because the app was only willing to open a handful of database connections at once. | Widened the connection pool for just these tests so the traffic jam is real, and the tests prove the app survives it correctly — exactly one order gets created, exactly one payment gets recorded, exactly one refund goes through, never zero and never two. |

## Not finished or not verified

- **No real Razorpay test-mode purchase has been run.** The payment logic (signature checking, the exact API calls) was tested against real signing rules and a stand-in that behaves like Razorpay, but never against Razorpay's actual sandbox — that still needs one manual run before real money is involved. AWS staging remains deferred, as it was in earlier phases.
- **GST invoices are intentionally not built yet** (this was always planned as a later step, pending your CA/GSTIN confirmation).
- **AI usage limits (the "how many free AI questions per day" quota system) were not built in this phase**, even though the plan listed them alongside the purchase system. Nothing depends on them yet — they're only needed once Phase 6 (the AI features) exists — but flagging it now so it isn't forgotten: either it gets added before this phase is considered fully closed, or we explicitly agree to push it into Phase 6.
- **No load test** (many simultaneous shoppers) has been run yet, only correctness tests.
- **Refund edge cases beyond "one full refund" or "one partial refund"** (e.g., several partial refunds that add up to the full amount) aren't tested.
