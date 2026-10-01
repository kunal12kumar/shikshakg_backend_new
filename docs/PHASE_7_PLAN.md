# Phase 7 plan — Performance Intelligence

Branch `phase/7-analytics` · starts 2026-10-01 · scope from plan §13 and the Phase 7 row of §16. AI insights (§13 last item) already shipped in 6.5, so they are not repeated.

## Principles

1. **Everything is recomputed from the answer history**, not incremented. An event handler recalculates the state for the (user, question) or (user, topic) pairs the attempt touched, so a replayed or duplicated event gives identical state (concurrency test #12). Pure functions do the folding; SQL only fetches history.
2. **Signals, never verdicts.** Time quadrants and error classes are stored with a version and shown as hints.
3. **Parameters are policy, not code**: half-life, prior, ladder, resolve-after-N live in settings, are recorded with the algorithm version, and are placeholders until the owner or real data says otherwise.
4. Each sub-phase ends green on ruff, format, mypy, import-linter, pytest, `alembic check`, with summary + report, a commit, and a push to `phase/7-analytics` (never a PR).

## Sub-phases

| | Scope |
|---|---|
| 7.0 | Foundations: `analytics` module, tables, event consumer that sets `analytics_status`, **mistake book** (fold from history, idempotent) |
| 7.1 | Time quadrants per answer + nightly `question_stats` (attempts, correctness, p50/p90 time, empirical difficulty, suspicious flag) |
| 7.2 | Topic mastery v1 (smoothed, recency-decayed, difficulty-weighted, confidence) + read API |
| 7.3 | Error classification (rules) + spaced revision (ladder in the user's timezone) + "practice my mistakes" |
| 7.4 | `AI_ADAPTIVE` practice mode (weak topics by mastery x weightage + due mistakes) |
| 7.5 | Hardening, replay test over all analytics, live check, `PHASE_7_SUMMARY/REPORT` |

## Starting parameters (all placeholders)

| Setting | Start |
|---|---|
| mistake resolves after consecutive correct | 3 |
| revision ladder (days) | 1, 3, 7, 21 |
| mastery half-life | 30 days |
| mastery prior | 2 correct / 4 attempts (50 %) |
| time-quadrant fallback before 30 attempts | blueprint seconds per question |
| suspicious question | under 10 % correct with at least 20 attempts |

## Open questions for the owner

- Should mistake-book and revision be free, or an entitlement feature?
- Does the owner want an optional LLM error classifier (plan says optional, never shown as certain)?
