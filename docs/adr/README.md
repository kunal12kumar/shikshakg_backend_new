# Phase 10 — extension decisions (design only)

2026-10-02 · plan §16 row 10: "ADRs written. Tables sketched, not built." Nothing here is implemented, migrated or scheduled. Each record is a **proposal for the owner to accept, change or reject**; none has been reviewed by a product owner, a teacher, a lawyer or an engineer other than me.

| ADR | Topic | My recommendation | Owner decides |
|---|---|---|---|
| [001](001-current-affairs.md) | Current affairs | Build, staff-written, exam-tagged, reviewed like questions | Who writes and reviews it |
| [002](002-exam-events.md) | Exam notifications and dates | Build first: smallest, highest value, feeds plans and reminders | Who enters dates and who checks them |
| [003](003-push-notifications.md) | Push (FCM) | Build after 002, behind explicit consent and caps | Is there a mobile app, or web only? |
| [004](004-more-languages.md) | More languages | Do not add one until it passes recorded quality checks | Which language, for which exam |
| [005](005-community.md) | Community | **Do not build yet**; the cost is moderation, not code | Whether to build at all, and who moderates |
| [006](006-ml-ranking.md) | ML ranking | Not yet: log what a model would need first | Whether to invest before there is data |

Suggested order if any are approved: 002 → 003 → 001 → 004 → 006; 005 only after a moderation plan exists.

Table sketches for all of them: [`phase-10-table-sketches.sql`](phase-10-table-sketches.sql). They are **not migrations**. `python -m uv run python -m scripts.check_phase10_sketches` runs them in a rolled-back transaction against the real schema, which proves they parse and reference real tables; it does not prove the designs are right.

## Rules every extension must follow (they are already how V1 works)

1. **Exam isolation.** Anything a student sees is scoped to an exam and read through an exam-filtered query; a test proves a student of one exam cannot read another's (plan §9).
2. **Events through the outbox.** A change that others react to publishes an outbox event in the same transaction (`app/platform/outbox.py`), as `commerce.entitlement_changed` does. Consumers are idempotent (`processed_messages`).
3. **Staff changes are audited** in `admin_audit_log`, and staff content has a draft → published → retired state; nothing auto-publishes.
4. **No hard-coded facts.** Dates, sources and importance are data, not code.
5. **Indicators, not promises.** No selection, rank or marks claims; wrong-fact risk is reduced by a visible source and "last checked" date.
6. **Personal data and consent (DPDP).** A new use of personal data needs a consent or a stated lawful basis, withdrawal that works, and deletion/anonymisation coverage. This needs legal review; I have not done one.
7. **Cost and abuse controls** (rate limit, caps, quotas) are designed before the feature, not after.

## What I could not verify

- No user research: I do not know that students want any of these. Prioritisation is reasoning, not evidence.
- Numbers (caps, thresholds, hours) are placeholders. External services (FCM, Bedrock model language support) were not called; statements about them are from general knowledge and must be checked before building.
- Legal points (intermediary duties for community content, consent for notifications, retention) are flagged for a lawyer, not answered.
