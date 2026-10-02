# Phase 10 report — Extensions (design only)

Branch `phase/10-extensions` (from `phase/9-advanced-intelligence`) · 2026-10-02 · plan §16 row 10: "ADRs written. Tables sketched, not built."

**Exit criterion met as written:** six ADRs and a sketch file exist. No migration, model, endpoint, setting or dependency was added; the application code is unchanged.

## Deliverables
- `docs/adr/README.md` (index, ordering, the rules every extension must follow, what is unverified).
- `docs/adr/001-current-affairs.md` … `006-ml-ranking.md`.
- `docs/adr/phase-10-table-sketches.sql`: 13 tables (`current_affairs_items`, `_item_exams`, `_translations`; `exam_events`; `push_devices`, `notification_preferences`, `notification_deliveries`; `languages`, `language_quality_checks`, `exam_languages`; `community_posts`, `community_reports`; `ranking_models`). Not Alembic migrations.
- `scripts/check_phase10_sketches.py`: runs the sketch file in one transaction on the migrated database and rolls back. Verified: passes on the real file; fails (`UndefinedTable`) when a reference is broken; afterwards `to_regclass('exam_events')` is null (nothing persisted).
- Plan §13 corrected (no overall readiness score) and §16 row 10 marked designed.

## Design findings that shaped the ADRs
1. **Language is hard-wired** as `IN ('en','hi')` CHECKs in at least identity, courses, pdf_extraction and questions; a reference table is the prerequisite for any third language (ADR 004).
2. **Recommendation history cannot train a model as it stands**: serving is deterministic, so the log has selection bias and no show-probability; clicks are not learning outcomes (ADR 006).
3. **Dates are IST calendar dates**, not timestamps, with a required official source and a "last checked" date, because the cost of a wrong date is a missed application (ADR 002).
4. **Author foreign keys on community posts are RESTRICT** deliberately, so erasure must anonymise posts (ADR 005).
5. `user_consents.consent_type` allows only terms/privacy/marketing; push consent needs a decision and probably a migration (ADR 003).

## Verification
Gates run: ruff, format, mypy on the new script. No test suite change: there is no behaviour to test. The existing suite was not re-run for this phase because no application code changed (last full run: 1018 passed, 1 skipped, at commit 0eada79).

## Not verified / remaining risks
- Not reviewed by anyone; priorities are reasoning, not evidence; no user demand data.
- Thresholds, caps and quiet hours are placeholders. External-service facts (FCM, Titan/Nova language support) are from memory, unverified.
- The sketches parse; they have not been reviewed for index design, volumes or EXPLAIN plans, because nothing is built.
- Legal questions are open: notification consent wording, intermediary duties for user content, retention.

## Open owner decisions
See `PHASE_10_SUMMARY.md` (build which, if any; mobile vs web push; who enters and reviews dates and current affairs; language and exam; community yes/no and moderator; ML data prerequisite) plus the earlier open items.
