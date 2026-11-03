# Phase 8 plan — Recommendations (next best action)

Branch `phase/8-recommendations` (from `phase/7-analytics`) · starts 2026-10-01 · scope: plan §13 (§38-§40) and the Phase 8 row of §16: rule/content engine with reason codes, course <-> test links, weak-topic and revision recommendations, impressions logging, event-driven cache invalidation. Exit criteria: recommendations are **entitlement-aware** (never deep-link to locked content without a purchase CTA) and **query-count tests show no N+1**.

## Principles

1. **Rules with reason codes, not a black box.** Every item carries a `reason_code` and the facts behind it (mastery, due count, lecture title), so "why am I seeing this?" has an answer and the list can be audited.
2. **Computed on read from state that already exists** (mistake book, mastery, enrollments, progress, entitlements, catalog). No new source of truth; nothing here can make analytics wrong.
3. **Entitlement-aware by construction.** A candidate for gated content is resolved to either an open target (free preview, staff, or an active entitlement) or a purchase call-to-action for a published, priced product. A locked item never carries a content id.
4. **Scores are ordering hints** (a documented base per reason plus a small signal term), diversified so no single reason floods the list. All weights are placeholders.
5. **Impressions are logged** (what was served, in what order, with what score) for a later learning-to-rank; feedback (clicked / dismissed) is recorded against them.
6. Each sub-phase ends green on ruff, format, mypy, import-linter, pytest, `alembic check`, with summary + report, a commit, and a push to `phase/8-recommendations` (never a PR).

## Sub-phases

| | Scope |
|---|---|
| 8.0 | `recommendations` module, reason-code framework, scoring and diversification, practice-type candidates (revision due, weak topics), `GET /recommendations`, impressions table and logging (de-duplicated) |
| 8.1 | Content candidates, entitlement-aware: lectures for a weak topic, continue a course, lecture completed -> practice, next unattempted test, first steps for a new student; purchase CTAs for locked content; query-count (N+1) tests |
| 8.2 | Redis cache per (user, exam) with event-driven invalidation (attempt analytics done, lecture completed - a new outbox event, order paid); impression feedback endpoint; Phase 8 hardening and `PHASE_8_SUMMARY/REPORT` |

## Starting parameters (placeholders)

| Setting | Start |
|---|---|
| list length | 8 items |
| max items per reason code | 3 (revision 1) |
| weak topic | mastery under 60 % with at least medium evidence (confidence 40 %+) |
| impression de-duplication | new batch only if the served list changed or the last batch is over 30 minutes old |
| cache TTL (8.2) | 5 minutes, plus event invalidation |

## Open questions for the owner

- Which products should a purchase CTA prefer when several would unlock the same content (cheapest, bundle first)?
- Should recommendations include "buy" prompts for free users at all, or only content they can open?
