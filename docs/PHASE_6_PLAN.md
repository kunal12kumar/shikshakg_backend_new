# Phase 6 — AI / RAG: implementation plan

Status: DRAFT for owner review (2026-09-30). Extends §12 of `SHIKSHAG_V1_BACKEND_PLAN.md`; where they differ, this file wins once approved.

Inputs analysed: (1) the earlier Flask prototype's VS1 + question-generation spec (real Bedrock/Chroma/Wikipedia runs), (2) the production-GenAI engineering checklist. Below, "keep" = adopt, "adapt" = adopt in a different shape, "skip" = deliberately not built yet.

## 1. What we take from each input

### From the prototype (hard-won lessons, all three were real bugs)

| Lesson | Decision in V1 |
|---|---|
| One question = one embedding document; answer never embedded | **Keep** (already plan §12.3). |
| Mixed-topic prompts make the LLM blend topics | **Keep, structurally.** Generator takes ONE source question + ONE grounding context per call, ≤1 question out. No batching API exists. |
| Generation must not do its own retrieval (Search and Generate diverged) | **Adapt.** `GeneratorService.generate(source, grounding)` has no retriever/DB handle. The *job orchestrator* does retrieval once, then passes explicit objects. Enforced by a signature test + import-linter contract. |
| "Reworded duplicate" shipped silently | **Keep.** Prompt names the failure mode; paraphrase-to-source is a **hard reject** with one bounded retry carrying the error as feedback. |
| Intro-only Wikipedia extract = same fact as source | **Keep the lesson:** grounding must be the fuller article/section, ~3.5k chars, not the lead paragraph. |
| Per-unit failure, per-source `generation_map` record | **Keep** → a row in `ai_generation_items` per source question, always written. |
| Don't fabricate when grounding is missing | **Keep.** No grounding → skip + record `skipped_no_context`; never let the model invent. |
| Jaccard word-overlap as paraphrase check | **Adapt.** Jaccard is weak for Devanagari (no stemming, script variants). Primary check = embedding cosine (we already have vectors) + Jaccard as cheap pre-filter; thresholds **calibrated on labelled pairs** (plan §12.5), not the prototype's 0.5. |
| Hindi grounded in English Wikipedia → overlap heuristics under-fire | **Keep as known limitation**; grounding check stays a soft signal, real check is the solve-check. |
| SQLite cache needed a lock; `ttl=0` bug | Not applicable (Redis/Postgres), but **keep the tests**: TTL 0 means expire now. |
| Wikipedia rate-limits; honour `Retry-After` | **Keep** in the grounding fetcher; cache aggressively. |
| Golden retrieval set: 15 queries, R@1 0.87 / R@5 1.0 / MRR 0.91 on 291 Hindi History Qs | **Keep as sanity anchor** for our rebuild (same Titan V2 1024-d). Grow to ≥100 labelled cases. |
| Unit tests mock AWS; every architectural change also run once against real Bedrock | **Keep** (mock in CI, manual/nightly live eval). |

### From the production checklist (what is worth it at our scale)

Our bank is thousands of questions per exam, not millions, so most "scale" machinery is unjustified until measured.

| Item | Decision |
|---|---|
| Measure before optimising; ablations on a fixed golden set | **Keep — it gates everything below.** |
| Deterministic validation before any LLM critic | **Keep.** Chain order: schema → content rules → exact dup → semantic dup → PYQ clone → *then* solve-check. |
| Bounded Generate → validate → critic → targeted repair | **Keep.** `MAX_REPAIR_ATTEMPTS=1`, plus max tokens / max cost per job. Repair touches one failed question only. |
| Abstention is a feature | **Keep.** Insufficient grounding/evidence → "not enough material", not a guess. |
| Versioned everything (prompt, model, embedding, policy) | **Keep.** Recorded on every `ai_generation_runs` row. |
| Token budget manager | **Adapt, small.** One helper: `limit − system − output_reserve − safety margin = retrieval budget`; exact counts from Bedrock `usage` after the call, pre-call estimate by a conservative char/token ratio per script (Hindi ≈ far more tokens per char). No tokenizer dependency for Nova. |
| Task-specific temperature | **Keep**: extraction/solve-check/classify ≈0 (+topK=1), generation low-moderate, explanation low. Values are starting points tuned on the golden set. |
| Tenant/exam isolation before the LLM | **Keep.** `exam_id` is a required arg of retrieval; authz and quota happen before retrieval. |
| Idempotency keys on state-changing flows | **Keep.** Practice-test job create uses `Idempotency-Key`; quota debit and refund are ledger rows. |
| Cost per *accepted* question | **Keep** as the headline metric. |
| Hybrid BM25 + RRF | **Skip until eval says so.** Build only if exact-term queries (names, dates, acts) measurably miss with dense-only. Postgres FTS has no Hindi config; would need `simple` + trigram. Gate: dense Recall@5 < 0.95 on the exact-term slice. |
| Cross-encoder reranker | **Skip.** Filtered candidate sets are small (a topic inside one exam); add only if ablation shows MRR/precision gain worth the added model + latency. |
| Query rewriting / decomposition router | **Skip.** Our "queries" are questions and structured scope, not chat. Revisit only for the AI tutor (Q5). |
| Conversation-history summarisation, LangGraph, agents, tool-calling | **Skip.** No chat in V1 scope. |
| ANN tuning HNSW vs IVFFlat | **Adapt.** Start HNSW (m=16, ef_construction=64) per plan; **measure recall vs exact search** once per exam size; below ~10k rows per exam, exact scan on the filter index is fine and gives recall 1.0. |
| Streaming / TTFT / voice | **Skip** (explanations are short and cached; streaming optional later). |
| Fine-tuning | **Skip.** |

## 2. Architecture

```
Student request ──► authn ─► authz (entitlement | free quota) ─► atomic quota debit ─► job(pending)+outbox ─► 202

Worker (lease)
  ├─ resolve scope (exam → stage → subject → topic) .............. SQL, no vectors
  ├─ bank-first select: published AI questions not recently seen .. SQL
  └─ gap > 0 ─► BANK_FILL (per gap item, isolated, parallel under semaphore)
        1 pick source PYQ   (SQL by exam+topic; semantic neighbour only for variety; exam-filtered)
        2 grounding         (GroundingProvider: Wikipedia now, content_chunks in 6b; cached; may return NONE)
        3 generate          (ONE source + ONE grounding → ONE draft; Pydantic/tag-parsed)
        4 deterministic validation  (schema, 4 distinct options, key valid, script==lang, lengths,
                                     same subject/topic/subtopic as requested)
        5 dedup             (content_hash exact → embedding cosine vs bank → cosine vs PYQs)
        6 solve-check       (independent model answers WITHOUT the key; must match)   [LLM, only if 1-5 pass]
        7 verdict           auto-publish | in_review | reject   (per `ai_policies`)
        └─ on fail, ONE targeted repair with the exact error as feedback, then re-run 4-6; else reject
  └─ assemble test in ONE tx, conditional job completion, outbox; on failure refund quota via ledger
```

Isolation guarantees (structural, tested):
- `GeneratorService` has no DB/retriever parameter; the orchestrator passes plain dataclasses.
- Retrieval functions require `exam_id`; a test asserts no retrieval path compiles without it.
- Every source question produces exactly one `ai_generation_items` row, success or not.

## 3. Sub-phases and order

Each sub-phase ends green on ruff, mypy, import-linter, pytest, `alembic check`, and follows the per-phase git workflow (summary + report + pushed branch, no PR). Branch: `phase/6-ai-rag`.

### 6.0 Foundations (P0) — closes the open Phase 3 gap
- **AI quota counters + ledger** (`ai_quota_counters`, `ai_quota_ledger`): atomic debit `UPDATE … SET used=used+n WHERE used+n<=limit RETURNING`, refund as compensating ledger row, keys `free_monthly` and `exam:<id>:daily`. Needs owner sign-off on limits (Q-list below).
- `ai_policies` (global default + per-exam override, versioned): thresholds, auto-publish rules, sampling-review rate, max repair attempts, per-job token and cost caps.
- `ai_generation_runs` / `ai_generation_items` / `question_validations` tables; `question` provenance link.
- `platform/llm`: add retry classification (retry throttling/5xx/timeout; never retry validation/auth), Redis concurrency semaphore, cost table per model (estimated cost on every run), `stopReason` handling as in §12.2.
- Prompt registry `app/platform/llm/prompts/<name>/vN.md`, version recorded per run.

### 6.1 Embeddings + retrieval + eval harness (P0/P1)
- `question_embeddings` (+ HNSW, filter index), outbox `question.changed` consumer, `embedding_text` builder (answer excluded, missing fields omitted, deterministic), `text_hash` skip, metadata-only update without re-embed, `is_active` on retire.
- Backfill CLI `reindex-embeddings` (idempotent, resumable, concurrency-limited; cost printed before it runs).
- `retrieve_similar(exam_id, …)` with iterative scan settings; exact-search mode used as the recall oracle.
- **Eval harness v1** (`scripts/eval/`): golden retrieval set (≥100 cases: exact, same-topic-different-wording, cross-lingual Hindi↔English, pattern-structured, filtered, plus an irrelevant-query slice reported separately). Metrics: Recall@1/5/10, MRR, nDCG, ANN-vs-exact recall, p50/p95/p99 latency.
- **Decision gates**: Titan V2 cross-lingual Recall@10 (else Cohere fallback, pending Marketplace payment fix); dense-only exact-term slice (else add BM25+RRF); chunk/scope choices.

### 6.2 Generation engine (P1)
- Grounding: `GroundingProvider` protocol; `WikipediaProvider` (full extract ~3.5k chars on a word boundary, `Retry-After`, bounded retries, cache with TTL + source URL) as interim; returns explicit `NONE` rather than raising. Provenance stored per item.
- Generator: English via Converse tool use; Hindi via tag-delimited text on Nova Pro only (Phase 0 finding). Prompt rules carried over from the prototype (identify source fact → choose a *different* fact → reword forbidden → stay in subject/topic/subtopic → facts only from context → explanation references the new fact).
- Validation chain 4-7 above, each result persisted to `question_validations`.
- Bounded retry-with-feedback (1) for paraphrase/validation failures.
- **Eval harness v2**: validity rate, paraphrase-reject rate, solve-check agreement vs human-reviewed keys, duplicate rate, difficulty agreement, cost per accepted question, latency p50/p95.
- **Ablation ladder on the same golden scopes**: A generator only → B +grounding → C +deterministic validation → D +solve-check → E +targeted repair. Keep a component only if it moves quality enough to justify its cost.

### 6.3 Bank-first practice tests API (P1)
- `POST /api/v1/ai/practice-tests` (202 + `job_id`, `Idempotency-Key`), `GET` job status, modes `AI_TOPIC` first, `AI_FULL_EXAM` second (largest-remainder blueprint allocation, seed stored). `AI_ADAPTIVE` stays Phase 7.
- Lease-based worker, conditional completion, refund on failure, partial bank fills kept, no partial tests visible.
- Semantic "similar questions" and duplicate-check endpoints for staff (review tooling).

### 6.4 Explanations (P1)
- Wrong-answer explanation: facts (stem, key, chosen option, topic) injected from Postgres; model only explains *why chosen is wrong, key is right*; cached by `(question, language, chosen_option, prompt_version)` and shared across users; free-quota metered. Nova Lite, temp ≈0.2.

### 6.5 Insights (P2, may slip to Phase 7)
- Facts JSON computed in SQL from `attempt_topic_stats`; model only verbalises; every number post-checked against facts; regenerate once then deterministic template fallback.

### 6.6 Hardening + report (P0 for close)
- Live-model eval run recorded in the report (not in CI). Failure-taxonomy table in the report (retrieval / grounding / generation / validation / solve-check / repair / infra).
- Prompt-injection tests: retrieved/Wikipedia text and user text are data, never instructions; output never executes anything.
- Structured log per run: request_id, exam_id, stage, model, prompt/embedding/policy versions, tokens (in/out/cache), latency, retry and repair counts, validation verdicts, retrieved ids + scores, estimated cost, outcome. No raw prompts in logs by default.
- Fill `PHASE_6_SUMMARY.md` and `PHASE_6_REPORT.md`, push `phase/6-ai-rag`.

## 4. Starting-point configuration (all env/`ai_policies`, all tunable, none claimed optimal)

| Setting | Start | Tuned by |
|---|---|---|
| retrieval `k` for neighbours | 10 | eval R@k |
| `hnsw.ef_search` | 100 | ANN-vs-exact recall |
| grounding context chars | 3500 | paraphrase-reject rate vs novelty |
| generation temperature / max tokens | 0.4 / 2048 per question | validity + diversity |
| solve-check / classify | temp 0, topK 1 | agreement with reviewed keys |
| `dup_threshold`, `pyq_similarity_threshold` | calibrate on labelled pairs | 6.2 eval (no default assumed) |
| `MAX_REPAIR_ATTEMPTS` | 1 | repair success/regression rate |
| Bedrock concurrency semaphore | 8 (`BEDROCK_MAX_CONCURRENCY`) | throttling rate |
| Wikipedia cache TTL | 30 days | staleness |

## 5. Metrics and acceptance

- Retrieval: Recall@5 ≥ the prototype's 1.0 on the carried-over 15-case set; new ≥100-case set thresholds fixed after the first baseline run, then frozen as the regression bar.
- Generation: schema-valid ≥ 98% after one repair; solve-check agreement with reviewed keys reported with confusion matrix (TP/FP/TN/FN, precision/recall) — if weak, move `LLM_MODEL_VALIDATE` to Nova Pro; zero exact PYQ clones published; duplicate rate vs bank reported.
- Repair: success rate and **regression rate** (good output made worse) both reported.
- Business: cost per accepted question, bank-hit rate (% of requested questions served without generating), job p95 latency, quota refund rate.
- Rollback: every component behind an `ai_policies` flag (grounding provider, solve-check, auto-publish off ⇒ everything goes to `in_review`).

## 6. Risks carried forward

- Wikipedia rate-limits in cloud IPs; mitigated by cache + `Retry-After`, not eliminated. Hindi questions grounded in English text weaken heuristic checks.
- Titan V2 Hindi↔English alignment is weak (spike: 0.32); same-language retrieval is the supported path until Cohere billing is fixed.
- Nova Lite solve-check is a weaker verifier than Nova Pro generator; measured, not assumed.
- Only 50 of 291 real PYQs are in the local DB; golden sets need the rest imported and reviewed, and the book's answer key has known errors (never use unreviewed keys as eval ground truth).
- Local disk is nearly full: keep seeds small, reclaim Docker space before eval runs.
- No live Razorpay or AWS staging yet (owner-deferred); Phase 6 is verified locally against real Bedrock only.
