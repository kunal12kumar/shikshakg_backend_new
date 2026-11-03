# ADR 006 — Machine-learned ranking

Status: **proposed: prepare the data, do not train yet** · 2026-10-02 · sketch: `ranking_models`

## Context
Recommendations (Phase 8) are rule-based with reason codes and a weighted score. Each served list is logged in `recommendation_impressions` with position, score, reason code, algorithm version and, when the student taps or dismisses, the outcome. The plan intends this log for later learning-to-rank. Phase 9 added readiness, plans and measured question difficulty, but **nothing shows any of the rules helps students**, and I do not know how many students will use the product.

## Why a model cannot simply be trained on what exists
1. **No exploration.** The rule engine is deterministic: the same student sees the same top item, so the log only records what the rules chose. A model trained on it learns the rules' habits (position and selection bias), not what is good.
2. **Clicks are not the goal.** A tap shows interest, not learning. A useful label is downstream: did mastery of that topic improve after acting on it?
3. **Volume.** A model over a handful of reason codes and a few hundred students would not beat the rules.

## Decision (proposed)
1. **Now (cheap):** when the owner wants this path, add a small randomised exploration (for example a rare swap among the top few candidates) and record the **probability with which each item was shown** on the impression. Add a downstream outcome (mastery change within N days) computed by the existing analytics. This needs a migration and a change to the recommendations module, so it needs approval.
2. **Later, only above a volume threshold set once real traffic is known:** train an offline model (logistic regression or small gradient-boosted trees over features such as mastery, days since practice, reason code, entitlement status) as a **re-ranker over the rule candidates**. It reorders; it never adds candidates and never touches the locked-content rules, which run after ranking (the Phase 8 leak test must keep passing).
3. **Release path:** record in `ranking_models` (features, offline metrics) → run in **shadow** (log what it would rank, serve rules) → a user-hash A/B against the rules on the downstream outcome → promote. The rules remain the fallback and `algorithm_version` on each impression says what served it.
4. **Not in scope:** deep models, per-student embeddings, LLM ranking.

## Consequences
- Without step 1, waiting only wastes time: data collected without exploration stays biased.
- Even with it, the honest outcome may be "the rules are fine".

## Rejected
- Training on clicks now.
- Replacing the rules with a model (loses explainable reason codes, which students see).

## Open questions for the owner
1. Is it worth adding exploration to the live product for a future benefit? Some students will see slightly worse picks.
2. What volume makes this worthwhile, and who evaluates the experiment?

## Tests that would be required
Probability logging sums correctly; a re-ranker cannot surface a locked item or an item outside the candidate set; shadow mode does not change what is served; deterministic fallback when the model is missing or errors.
