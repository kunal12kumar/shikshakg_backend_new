# Phase 6.2 report — generation engine (technical)

Branch `phase/6-ai-rag` · 2026-10-01. No schema change (tables from 6.0 are used).

## Modules (`app/modules/ai/`)

| Module | Role |
|---|---|
| `grounding.py` | `GroundingProvider` protocol; `WikipediaProvider` (search or curated page, full extract without `exintro`, truncation on word boundary, `Retry-After` honoured and capped at 20 s, bounded attempts, Redis cache, never raises); `relevance_problem` |
| `drafts.py` | `GeneratedDraft` (question, A–D, answer, evidence, explanation; no classification fields), strict tag parser for Hindi |
| `generator.py` | `QuestionGenerator` (one `SourceQuestion` + one `GroundingContext` per call; English by Converse tool use, Hindi by tag text), `SolveChecker`, `ScopeChecker`, `DraftCritic`; `SourceQuestion` carries no answer key |
| `checks.py` | deterministic checks: option distinctness/length, script vs language, evidence-in-context (NFKC, quote/dash normalisation), word-overlap |
| `pipeline.py` | `GenerationPipeline.run(sources, policy=…)`: ground once per (query, curated page), then per source sequentially; chain: content rules → evidence → word overlap → exact duplicate (content hash) → embedding checks (to source, nearest bank, nearest PYQ, in-run) → scope → critic (with 3 nearest bank questions) → solve-check; one repair per `max_repair_attempts`; token and cost caps; per-item persistence |
| `sources.py` | `load_sources` (Hindi preferred); selection is the caller's job |
| `runtime.py` | `build_generation_pipeline` from settings and policy |

Prompts (versioned files, label and hash recorded per run): `question_generation/v1`, `solve_check/v1`, `scope_check/v1`, `critic/v3` (v1, v2 retained).

## Structural properties (each tested)

- Generator and `generate()` signatures take no session, retriever, engine or Redis; singular source and context parameters.
- Isolation: LLM failure, parse failure, no grounding, over budget affect only their item; one `ai_generation_items` row per source.
- Grounding fetched once per distinct (query, page); a run never mixes exams (`ValueError`).
- Repair bounded: with `max_repair_attempts=1`, exactly 2 generator calls; with 0, exactly 1.
- No grounding or no topic means zero LLM calls for that source.
- Default `auto_publish=False`; auto-publish additionally requires calibrated thresholds, no skipped/warn checks and a passing solve-check.

## Policy additions (`PolicyValues`)

`generation_temperature` 0.4, `generation_max_tokens` 2048, `stem_overlap_max` 0.6, `dup_threshold` / `pyq_similarity_threshold` / `paraphrase_threshold` 0.80 (provisional), `scope_check_enabled`, `critic_enabled`, `grounding_pages` (topic slug → page), `grounding_query_suffix` "India", `grounding_required_term` "India", `grounding_min_term_hits` 3. Setting `LLM_MODEL_CRITIC` (default Nova Pro). CLI `publish-ai-policy --exam-slug --file`. `evals/policy_bssc_history.json` maps 14 topics; `ancient-places` is deliberately unmapped.

## Calibration data

Positives: 10 real PYQs vs a hand-reworded version with the same options (cosine 0.735, 0.744, 0.834, 0.849, 0.854, 0.857, 0.860, 0.911, 0.913, 0.972). Negatives: all 86 same-topic pairs of different PYQs (max 0.766, p95 0.682, median 0.426). 0.80 gives 0 false positives and 8/10 recall on this data. Provisional: n is small and the labels are mine.

## Live evaluation (real Nova Pro/Lite, Wikipedia, Titan V2; 15 sources, one per topic)

Labels: assigned by me reading each draft (not a subject expert). "Good" = valid, unambiguous, new fact, key plausible. Reports in `evals/reports/generation_final_{A,B,E}.json`, earlier runs and the persisted demo alongside.

| Config | Drafts | Good | Notes |
|---|---|---|---|
| A generator only | 14 | 4 | rewords, wrong/ambiguous keys |
| B + grounding | 13 | 6 | still rewords and two-correct-option items |
| E full + 1 repair | 12 accepted of 15 | 9 | 3 rejections all genuinely bad; 3 weak accepted (contested decline cause, overlapping region options, unverifiable count) |

E cost about $0.045 and 82 LLM calls for 15 sources (≈$0.005 per good question); wall time about 64 s sequentially. Observed solver behaviour: every disagreement across labelled runs coincided with a flawed draft (10/10), but the solver also agrees with many reworded drafts, so it is not a novelty check. Critic (Nova Pro): caught a two-correct-options item and a reworded one in the runs inspected; flagged one acceptable item as "same fact"; n too small for precision/recall figures. Nova Lite as critic: flagged nearly every draft in two prompt variants, hence the model change.

## Tests

30 unit (tag parser, checks, grounding via `httpx.MockTransport` incl. `Retry-After` and bounded retries, prompts, isolation signature) and 26 pipeline integration tests against real PostgreSQL/pgvector with fake LLMs, grounding and embeddings: happy path with full provenance rows, auto-publish gating, no-grounding, repair with exact feedback and bounds, reword, exact and semantic duplicate, in-run duplicate, each LLM validator, per-source isolation, one call per source, grounding dedupe, curated vs searched pages, token and cost caps, empty and mixed-exam input, dry run, no-topic source. Full suite: 638 passed, 1 skipped (Tesseract not installed); ruff, format, mypy (152 app files), import-linter and `alembic check` clean.

## Not verified / remaining risks

See the summary. Additionally: sequential generation latency (≈4 s per source); `LLMOutputError` and truncation get one retry like any other invalid output; prompt caching (`cachePoint`) left off after not being exercised live; Wikipedia contact address placeholder; `question_validations` details store messages and scores only, not model reasoning.
