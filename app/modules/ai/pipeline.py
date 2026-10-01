"""Question generation pipeline (plan §12.5).

    sources (given) -> grounding per topic -> for EACH source, in isolation:
        generate -> deterministic checks -> similarity checks -> solve-check
        (on a failed check: ONE targeted repair with the exact problem as feedback)
    -> accept / reject, always recorded per source question.

Structural guarantees, each covered by a test:
* The pipeline is handed its source questions. It never selects sources, and the generator it
  calls holds no database or retriever handle. One LLM call sees one source and one context.
* One source's failure (no context, LLM error, bad output, failed check) never affects another.
* Every source gets exactly one `ai_generation_items` row, with the reason it ended as it did.
* No grounding means no question: the model is never asked to invent facts.
* Work is sequential per run, so each accepted draft is visible to the duplicate checks of the
  next one. A run is bounded by repair limits, a token cap and a cost cap.
"""

import asyncio
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.ai.checks import (
    CheckResult,
    content_rules,
    evidence_in_context,
    lexical_overlap_with_source,
)
from app.modules.ai.drafts import DraftParseError, GeneratedDraft
from app.modules.ai.embedding_text import EmbeddingFields, build_embedding_text
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.generator import (
    DraftCritic,
    LLMCall,
    QuestionGenerator,
    ScopeChecker,
    SolveChecker,
    SourceQuestion,
)
from app.modules.ai.grounding import (
    GroundingContext,
    GroundingProvider,
    build_query,
    relevance_problem,
)
from app.modules.ai.indexing import EmbeddingIndexer
from app.modules.ai.models import (
    AiGenerationItem,
    AiGenerationRun,
    CheckVerdict,
    ItemStatus,
    QuestionValidation,
    RunMode,
    RunStatus,
)
from app.modules.ai.policy import EffectivePolicy
from app.modules.ai.retrieval import retrieve_similar
from app.modules.questions.models import Question, QuestionStatus, QuestionTranslation
from app.modules.questions.validation import content_hash
from app.platform.llm.bedrock import LLMError, LLMOutputError
from app.platform.llm.costs import estimate_cost_usd

log = get_logger(__name__)

_SOURCE_TYPE_PYQ = "PYQ"


@dataclass(frozen=True, slots=True)
class PipelineOptions:
    """Switches for the ablation ladder and for dry runs. Production uses the defaults."""

    use_grounding: bool = True
    deterministic_checks: bool = True
    similarity_checks: bool = True
    solve_check: bool = True
    max_repairs: int | None = None  # None: take it from the policy
    persist: bool = True
    # Evaluation only: confine the duplicate neighbourhood to these questions, so unrelated rows
    # in a dev database cannot distort the measurements. None (production) means the whole exam.
    bank_allow_ids: tuple[uuid.UUID, ...] | None = None


@dataclass(slots=True)
class ItemResult:
    position: int
    source: SourceQuestion
    status: ItemStatus = ItemStatus.PENDING
    reason: str | None = None
    draft: GeneratedDraft | None = None
    question_id: uuid.UUID | None = None
    attempts: int = 0
    repairs: int = 0
    grounding: dict[str, object] = field(default_factory=dict)
    checks: list[tuple[int, CheckResult]] = field(default_factory=list)  # (attempt, result)
    warnings: list[str] = field(default_factory=list)
    calls: list[LLMCall] = field(default_factory=list)
    solve_answer: str | None = None
    similarity: dict[str, float | None] = field(default_factory=dict)
    vector: list[float] | None = None  # embedding of the latest draft, for in-run duplicate checks
    neighbor_ids: list[uuid.UUID] = field(default_factory=list)  # nearest bank questions
    language: str = "en"
    latency_ms: int = 0

    @property
    def accepted(self) -> bool:
        return self.status in (ItemStatus.SUCCESS, ItemStatus.IN_REVIEW)

    @property
    def input_tokens(self) -> int:
        return sum(c.usage.input_tokens for c in self.calls)

    @property
    def output_tokens(self) -> int:
        return sum(c.usage.output_tokens for c in self.calls)

    @property
    def cache_read_tokens(self) -> int:
        return sum(c.usage.cache_read_tokens for c in self.calls)

    @property
    def cost_usd(self) -> Decimal | None:
        total = Decimal(0)
        for call in self.calls:
            cost = estimate_cost_usd(
                call.model_id,
                input_tokens=call.usage.input_tokens,
                output_tokens=call.usage.output_tokens,
                cache_read_tokens=call.usage.cache_read_tokens,
                cache_write_tokens=call.usage.cache_write_tokens,
            )
            if cost is None:
                return None
            total += cost
        return total


@dataclass(slots=True)
class RunResult:
    run_id: uuid.UUID | None
    status: RunStatus
    items: list[ItemResult]
    latency_ms: int

    @property
    def accepted(self) -> list[ItemResult]:
        return [i for i in self.items if i.accepted]

    @property
    def cost_usd(self) -> Decimal | None:
        total = Decimal(0)
        for i in self.items:
            cost = i.cost_usd
            if cost is None:
                return None
            total += cost
        return total

    @property
    def llm_calls(self) -> int:
        return sum(len(i.calls) for i in self.items)


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


class GenerationPipeline:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        settings: Settings,
        generator: QuestionGenerator,
        solver: SolveChecker,
        scope_checker: ScopeChecker,
        critic: DraftCritic,
        embedder: EmbeddingService,
        grounding: GroundingProvider,
        indexer: EmbeddingIndexer | None = None,
    ) -> None:
        self._sessions = session_factory
        self._settings = settings
        self._generator = generator
        self._solver = solver
        self._scope = scope_checker
        self._critic = critic
        self._embedder = embedder
        self._grounding = grounding
        self._indexer = indexer

    async def aclose(self) -> None:
        close = getattr(self._grounding, "aclose", None)
        if close is not None:
            await close()

    # ── public ───────────────────────────────────────────────────────────────────────────────

    async def run(
        self,
        sources: Sequence[SourceQuestion],
        *,
        policy: EffectivePolicy,
        user_id: uuid.UUID | None = None,
        mode: RunMode = RunMode.BANK_FILL,
        options: PipelineOptions | None = None,
        idempotency_key: str | None = None,
        language: str | None = None,
    ) -> RunResult:
        opts = options or PipelineOptions()
        started = time.perf_counter()
        if not sources:
            return RunResult(None, RunStatus.FAILED, [], 0)
        if len({s.exam_id for s in sources}) != 1:
            raise ValueError("one run covers one exam: a run never mixes exams")
        run_id = await self._create_run(sources, policy, opts, user_id, mode, idempotency_key)
        contexts = await self._ground(sources, opts, policy)
        items: list[ItemResult] = []
        accepted_vectors: list[list[float]] = []
        spent_tokens, spent_cost, unpriced = 0, Decimal(0), False

        for position, source in enumerate(sources, start=1):
            item = ItemResult(position, source)
            if (
                spent_tokens >= policy.values.max_job_output_tokens
                or spent_cost >= policy.values.max_job_cost_usd
            ):
                item.status = ItemStatus.OVER_BUDGET
                item.reason = "job token or cost cap reached before this item"
            else:
                try:
                    await self._process(
                        item,
                        contexts.get(self._key_of(source, policy)),
                        policy,
                        opts,
                        language or source.language,
                        accepted_vectors,
                    )
                except Exception as exc:  # isolation: nothing escapes to other items
                    log.exception("ai.item_crashed", position=position)
                    item.status = ItemStatus.LLM_FAILED
                    item.reason = f"unexpected {type(exc).__name__}"
            spent_tokens += item.output_tokens
            cost = item.cost_usd
            if cost is None:
                unpriced = True
            else:
                spent_cost += cost
            if run_id is not None:
                await self._persist_item(run_id, item, policy, opts)
            items.append(item)
            log.info(
                "ai.item",
                run_id=str(run_id),
                position=position,
                status=item.status.value,
                attempts=item.attempts,
                calls=len(item.calls),
                output_tokens=item.output_tokens,
                latency_ms=item.latency_ms,
            )

        accepted = sum(1 for i in items if i.accepted)
        status = (
            RunStatus.SUCCEEDED
            if accepted == len(items)
            else RunStatus.PARTIAL
            if accepted
            else RunStatus.FAILED
        )
        result = RunResult(run_id, status, items, int((time.perf_counter() - started) * 1000))
        if run_id is not None:
            await self._finish_run(run_id, result, unpriced)
        return result

    # ── one item ─────────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _key_of(source: SourceQuestion, policy: EffectivePolicy) -> tuple[str, str | None]:
        """(search query, curated page). One grounding fetch per distinct key, however many
        sources share it."""
        values = policy.values
        query = build_query(
            source.subject, source.topic, source.subtopic, values.grounding_query_suffix
        )
        page = values.grounding_pages.get(source.topic_slug) if source.topic_slug else None
        return query, page

    async def _ground(
        self, sources: Sequence[SourceQuestion], opts: PipelineOptions, policy: EffectivePolicy
    ) -> dict[tuple[str, str | None], GroundingContext]:
        if not opts.use_grounding:
            return {}
        values = policy.values
        keys = list(dict.fromkeys(self._key_of(s, policy) for s in sources))
        fetched = await asyncio.gather(
            *(self._grounding.get_context(query, page=page) for query, page in keys)
        )
        vetted: dict[tuple[str, str | None], GroundingContext] = {}
        for key, context in zip(keys, fetched, strict=True):
            # A curated page was chosen by staff; only searched pages need vetting.
            problem = (
                None
                if key[1]
                else relevance_problem(
                    context, values.grounding_required_term, values.grounding_min_term_hits
                )
            )
            if problem is not None:
                context = GroundingContext(
                    context.provider,
                    context.query,
                    "no_result",
                    title=context.title,
                    url=context.url,
                    error=problem,
                )
            vetted[key] = context
        return vetted

    async def _process(
        self,
        item: ItemResult,
        grounding: GroundingContext | None,
        policy: EffectivePolicy,
        opts: PipelineOptions,
        language: str,
        accepted_vectors: list[list[float]],
    ) -> None:
        started = time.perf_counter()
        source = item.source
        item.language = language
        if source.topic_id is None:
            item.status = ItemStatus.SKIPPED_NO_TOPIC
            item.reason = "the source question has no topic, so its scope is undefined"
            return
        if opts.use_grounding:
            assert grounding is not None  # noqa: S101 — built for every source in `_ground`
            item.grounding = grounding.provenance()
            if not grounding.ok:
                item.status = ItemStatus.SKIPPED_NO_CONTEXT
                item.reason = f"no grounding ({grounding.status}); not inventing facts"
                return
        values = policy.values
        max_repairs = values.max_repair_attempts if opts.max_repairs is None else opts.max_repairs
        feedback: str | None = None

        for attempt in range(1, max_repairs + 2):
            item.attempts = attempt
            item.repairs = attempt - 1
            try:
                generated = await self._generator.generate(
                    source,
                    grounding if opts.use_grounding else None,
                    language=language,
                    feedback=feedback,
                )
            except DraftParseError as exc:
                item.status = ItemStatus.INVALID_OUTPUT
                item.reason = f"output was not a valid question: {exc}"
                feedback = (
                    f"Your output could not be parsed ({exc}). Follow the output format exactly."
                )
                continue
            except LLMOutputError as exc:  # includes truncation: one retry with feedback
                item.status = ItemStatus.INVALID_OUTPUT
                item.reason = f"output was not a valid question: {exc}"[:500]
                feedback = "Your previous output was not usable. Keep it shorter and follow the output format exactly."
                continue
            except LLMError as exc:
                item.status = ItemStatus.LLM_FAILED
                item.reason = f"{type(exc).__name__}: {exc}"[:500]
                break
            item.calls.append(generated.call)
            item.draft = generated.draft

            failures = await self._check(
                item, generated.draft, grounding, policy, opts, language, attempt, accepted_vectors
            )
            if not failures:
                self._accept(item, policy)
                break
            item.status = failures[0][0]
            item.reason = "; ".join(message for _status, message in failures)[:500]
            feedback = item.reason
        item.latency_ms = int((time.perf_counter() - started) * 1000)
        if item.accepted and item.vector is not None:
            accepted_vectors.append(item.vector)

    async def _check(
        self,
        item: ItemResult,
        draft: GeneratedDraft,
        grounding: GroundingContext | None,
        policy: EffectivePolicy,
        opts: PipelineOptions,
        language: str,
        attempt: int,
        accepted_vectors: list[list[float]],
    ) -> list[tuple[ItemStatus, str]]:
        """Run the chain; return the hard failures (empty means the draft passed)."""
        values = policy.values
        source = item.source
        failures: list[tuple[ItemStatus, str]] = []

        def record(result: CheckResult, status: ItemStatus = ItemStatus.VALIDATION_FAILED) -> None:
            item.checks.append((attempt, result))
            if result.failed:
                failures.append((status, result.message))
            elif result.verdict == CheckVerdict.WARN:
                item.warnings.append(f"{result.name}: {result.message}")

        if opts.deterministic_checks:
            for result in content_rules(draft, language):
                record(result)
            if opts.use_grounding and grounding is not None:
                record(evidence_in_context(draft.evidence, grounding.text))
            record(
                lexical_overlap_with_source(draft.question, source.stem, values.stem_overlap_max)
            )
            async with self._sessions() as session:
                if await self._exact_duplicate(session, source, draft):
                    record(
                        CheckResult(
                            "exact_duplicate",
                            CheckVerdict.FAIL,
                            "an identical question already exists",
                        ),
                        ItemStatus.DUPLICATE,
                    )
                else:
                    record(CheckResult("exact_duplicate", CheckVerdict.PASS))
            if failures:
                return failures  # do not spend embeddings or a solve-check on a broken draft

        if opts.similarity_checks:
            await self._similarity(
                item, draft, policy, language, attempt, accepted_vectors, record, opts
            )
            if failures:
                return failures

        if opts.solve_check and values.scope_check_enabled:
            try:
                scope = await self._scope.check(draft, source)
            except LLMError as exc:
                record(
                    CheckResult(
                        "scope_check",
                        CheckVerdict.WARN,
                        f"scope checker unavailable: {type(exc).__name__}",
                    )
                )
            else:
                item.calls.append(scope.call)
                if scope.in_scope:
                    record(CheckResult("scope_check", CheckVerdict.PASS))
                else:
                    record(
                        CheckResult(
                            "scope_check",
                            CheckVerdict.FAIL,
                            "the question is not about the required subject/topic "
                            f"({source.subject} / {source.topic}): {scope.reason}".strip(),
                        )
                    )
                if failures:
                    return failures

        if (
            opts.solve_check
            and values.critic_enabled
            and opts.use_grounding
            and grounding is not None
        ):
            try:
                review = await self._critic.review(
                    draft, source, grounding, await self._neighbor_texts(item)
                )
            except LLMError as exc:
                record(
                    CheckResult(
                        "critic",
                        CheckVerdict.WARN,
                        f"critic unavailable: {type(exc).__name__}",
                    )
                )
            else:
                item.calls.append(review.call)
                if review.problems:
                    record(
                        CheckResult(
                            "critic",
                            CheckVerdict.FAIL,
                            "reviewer found: "
                            + "; ".join(review.problems)
                            + (f" ({review.issues})" if review.issues else ""),
                            {"issues": review.issues},
                        ),
                        ItemStatus.SOLVE_CHECK_FAILED,
                    )
                else:
                    record(CheckResult("critic", CheckVerdict.PASS))
                if failures:
                    return failures

        if opts.solve_check and values.solve_check_enabled:
            try:
                solved = await self._solver.solve(draft)
            except LLMError as exc:
                record(
                    CheckResult(
                        "solve_check",
                        CheckVerdict.WARN,
                        f"solver unavailable: {type(exc).__name__}",
                    )
                )
                return failures
            item.calls.append(solved.call)
            item.solve_answer = solved.answer
            if solved.answer == draft.answer:
                record(
                    CheckResult("solve_check", CheckVerdict.PASS, details={"answer": solved.answer})
                )
            else:
                record(
                    CheckResult(
                        "solve_check",
                        CheckVerdict.FAIL,
                        f"an independent solver chose {solved.answer} but the key says "
                        f"{draft.answer}: make sure exactly one option is correct and the key is right",
                        {"solver": solved.answer, "key": draft.answer},
                    ),
                    ItemStatus.SOLVE_CHECK_FAILED,
                )
        return failures

    async def _similarity(
        self,
        item: ItemResult,
        draft: GeneratedDraft,
        policy: EffectivePolicy,
        language: str,
        attempt: int,
        accepted_vectors: list[list[float]],
        record: Any,
        opts: PipelineOptions,
    ) -> None:
        values = policy.values
        source = item.source

        def text_for(stem: str, options: dict[str, str]) -> str:
            return build_embedding_text(
                EmbeddingFields(
                    stem=stem,
                    options=options,
                    language=language,
                    exam=source.exam,
                    subject=source.subject,
                    topic=source.topic,
                    subtopic=source.subtopic,
                    difficulty=source.difficulty,
                    question_type=source.question_type,
                    pattern=source.pattern,
                )
            )

        vector = await self._embedder.embed(text_for(draft.question, draft.options_dict()))
        source_vector = await self._embedder.embed(text_for(source.stem, source.options))
        to_source = _dot(vector, source_vector)
        async with self._sessions() as session, session.begin():
            hits = await retrieve_similar(
                session,
                exam_id=uuid.UUID(source.exam_id),
                query_vector=vector,
                model_id=self._embedder.model_id,
                k=8,
                language=language,
                published_only=False,
                exclude_ids=[uuid.UUID(source.question_id)],
                allow_ids=opts.bank_allow_ids,
            )
        item.neighbor_ids = [h.question_id for h in hits[:3]]
        nearest = max((h.similarity for h in hits), default=None)
        nearest_pyq = max(
            (h.similarity for h in hits if h.source_type == _SOURCE_TYPE_PYQ), default=None
        )
        in_run = max((_dot(vector, v) for v in accepted_vectors), default=None)
        if in_run is not None:
            nearest = in_run if nearest is None else max(nearest, in_run)
        item.similarity = {
            "to_source": round(to_source, 4),
            "nearest_bank": None if nearest is None else round(nearest, 4),
            "nearest_pyq": None if nearest_pyq is None else round(nearest_pyq, 4),
        }
        item.vector = vector
        scores = {"to_source": to_source, "nearest_bank": nearest, "nearest_pyq": nearest_pyq}

        def gate(
            name: str,
            score: float | None,
            threshold: float | None,
            status: ItemStatus,
            message: str,
        ) -> None:
            if threshold is None:
                record(
                    CheckResult(
                        name, CheckVerdict.SKIPPED, "threshold not calibrated", {"score": score}
                    )
                )
                note = f"{name}: threshold not calibrated"
                if note not in item.warnings:
                    item.warnings.append(note)
            elif score is not None and score >= threshold:
                record(
                    CheckResult(
                        name,
                        CheckVerdict.FAIL,
                        message,
                        {"score": round(score, 4), "threshold": threshold},
                    ),
                    status,
                )
            else:
                record(
                    CheckResult(
                        name,
                        CheckVerdict.PASS,
                        details={"score": None if score is None else round(score, 4)},
                    )
                )

        gate(
            "paraphrase",
            scores["to_source"],
            values.paraphrase_threshold,
            ItemStatus.VALIDATION_FAILED,
            "this is the source question reworded: ask about a different fact from the context",
        )
        gate(
            "semantic_duplicate",
            scores["nearest_bank"],
            values.dup_threshold,
            ItemStatus.DUPLICATE,
            "a nearly identical question already exists in the bank",
        )
        gate(
            "pyq_clone",
            scores["nearest_pyq"],
            values.pyq_similarity_threshold,
            ItemStatus.PYQ_CLONE,
            "this is too close to a real previous-year question",
        )

    async def _neighbor_texts(self, item: ItemResult) -> list[str]:
        """The nearest existing questions, as text, for the critic's repeat check."""
        if not item.neighbor_ids:
            return []
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(QuestionTranslation.stem, QuestionTranslation.options).where(
                        QuestionTranslation.question_id.in_(item.neighbor_ids),
                        QuestionTranslation.language == item.language,
                    )
                )
            ).all()
        return [
            stem + "\n" + "\n".join(f"{k}. {v}" for k, v in sorted(options.items()))
            for stem, options in rows
        ]

    @staticmethod
    async def _exact_duplicate(
        session: AsyncSession, source: SourceQuestion, draft: GeneratedDraft
    ) -> bool:
        digest = content_hash(draft.question, draft.options_dict())
        found = await session.scalar(
            select(QuestionTranslation.question_id)
            .join(Question, Question.id == QuestionTranslation.question_id)
            .where(
                Question.exam_id == uuid.UUID(source.exam_id),
                QuestionTranslation.content_hash == digest,
            )
            .limit(1)
        )
        return found is not None

    def _accept(self, item: ItemResult, policy: EffectivePolicy) -> None:
        values = policy.values
        uncalibrated = any(r.verdict == CheckVerdict.SKIPPED for _a, r in item.checks)
        solver_ran = any(
            r.name == "solve_check" and r.verdict == CheckVerdict.PASS for _a, r in item.checks
        )
        auto = (
            values.auto_publish
            and values.thresholds_calibrated
            and not uncalibrated
            and solver_ran
            and not item.warnings
        )
        item.status = ItemStatus.SUCCESS if auto else ItemStatus.IN_REVIEW
        item.reason = None

    # ── persistence ──────────────────────────────────────────────────────────────────────────

    async def _create_run(
        self,
        sources: Sequence[SourceQuestion],
        policy: EffectivePolicy,
        opts: PipelineOptions,
        user_id: uuid.UUID | None,
        mode: RunMode,
        idempotency_key: str | None,
    ) -> uuid.UUID | None:
        if not opts.persist:
            return None
        async with self._sessions() as session, session.begin():
            run = AiGenerationRun(
                user_id=user_id,
                exam_id=uuid.UUID(sources[0].exam_id),
                mode=mode.value,
                status=RunStatus.RUNNING.value,
                idempotency_key=idempotency_key,
                scope={"topics": sorted({s.topic for s in sources}), "sources": len(sources)},
                requested_count=len(sources),
                policy_id=policy.policy_id,
                policy_version=policy.version,
                policy_snapshot=policy.snapshot(),
                models={
                    "generate": self._settings.LLM_MODEL_GENERATE,
                    "validate": self._settings.LLM_MODEL_VALIDATE,
                    "critic": self._settings.LLM_MODEL_CRITIC,
                },
                prompt_versions={
                    self._generator.prompt.name: self._generator.prompt.label,
                    f"{self._generator.prompt.name}_sha": self._generator.prompt.sha256[:12],
                    self._solver.prompt.name: self._solver.prompt.label,
                    self._scope.prompt.name: self._scope.prompt.label,
                    self._critic.prompt.name: self._critic.prompt.label,
                },
                embedding_model=self._embedder.model_id,
                started_at=utcnow(),
            )
            session.add(run)
            await session.flush()
            return run.id

    async def _persist_item(
        self, run_id: uuid.UUID, item: ItemResult, policy: EffectivePolicy, opts: PipelineOptions
    ) -> None:
        source = item.source
        async with self._sessions() as session, session.begin():
            generated_id: uuid.UUID | None = None
            if item.accepted and item.draft is not None:
                generated_id = await self._create_question(session, item, policy, run_id)
                item.question_id = generated_id
            row = AiGenerationItem(
                run_id=run_id,
                position=item.position,
                source_question_id=uuid.UUID(source.question_id),
                topic_id=uuid.UUID(source.topic_id) if source.topic_id else None,
                generated_question_id=generated_id,
                status=item.status.value,
                reason=item.reason,
                attempts=item.attempts,
                repair_count=item.repairs,
                grounding=item.grounding,
                warnings={"items": item.warnings},
                llm_calls=len(item.calls),
                input_tokens=item.input_tokens,
                output_tokens=item.output_tokens,
                cache_read_tokens=item.cache_read_tokens,
                estimated_cost_usd=item.cost_usd,
                latency_ms=item.latency_ms,
                stop_reason=item.calls[-1].stop_reason if item.calls else None,
            )
            session.add(row)
            await session.flush()
            session.add_all(
                QuestionValidation(
                    item_id=row.id,
                    question_id=generated_id,
                    attempt=attempt,
                    check_name=result.name,
                    verdict=result.verdict.value,
                    details={"message": result.message, **result.details},
                )
                for attempt, result in item.checks
            )
        if generated_id is not None and self._indexer is not None:
            await self._indexer.index_questions([generated_id])

    @staticmethod
    async def _create_question(
        session: AsyncSession, item: ItemResult, policy: EffectivePolicy, run_id: uuid.UUID
    ) -> uuid.UUID:
        source, draft = item.source, item.draft
        assert draft is not None  # noqa: S101
        published = item.status == ItemStatus.SUCCESS
        question = Question(
            exam_id=uuid.UUID(source.exam_id),
            subject_id=uuid.UUID(source.subject_id),
            topic_id=uuid.UUID(source.topic_id) if source.topic_id else None,
            subtopic_id=uuid.UUID(source.subtopic_id) if source.subtopic_id else None,
            source_type="AI_GENERATED",
            difficulty=source.difficulty,
            question_type=source.question_type,
            pattern=source.pattern,
            correct_options=[draft.answer],
            status=(QuestionStatus.PUBLISHED if published else QuestionStatus.IN_REVIEW).value,
            published_at=utcnow() if published else None,
            review_note=f"AI-generated (run {run_id}, policy v{policy.version})"[:500],
        )
        session.add(question)
        await session.flush()
        options = draft.options_dict()
        session.add(
            QuestionTranslation(
                question_id=question.id,
                language=item.language,
                stem=draft.question,
                options=options,
                explanation=draft.explanation,
                content_hash=content_hash(draft.question, options),
            )
        )
        await session.flush()
        return question.id

    async def _finish_run(self, run_id: uuid.UUID, result: RunResult, unpriced: bool) -> None:
        cost = None if unpriced else result.cost_usd
        statuses: dict[str, int] = {}
        for item in result.items:
            statuses[item.status.value] = statuses.get(item.status.value, 0) + 1
        # One line per run; prompts and generated text are deliberately not logged. The run row
        # holds exam, policy and prompt versions, so the id is the join key.
        log.info(
            "ai.run",
            run_id=str(run_id),
            status=result.status.value,
            items=len(result.items),
            accepted=len(result.accepted),
            item_statuses=statuses,
            llm_calls=result.llm_calls,
            input_tokens=sum(i.input_tokens for i in result.items),
            output_tokens=sum(i.output_tokens for i in result.items),
            cost_usd=None if cost is None else str(cost),
            latency_ms=result.latency_ms,
        )
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(AiGenerationRun)
                .where(AiGenerationRun.id == run_id)
                .values(
                    status=result.status.value,
                    produced_count=len(result.accepted),
                    llm_calls=result.llm_calls,
                    input_tokens=sum(i.input_tokens for i in result.items),
                    output_tokens=sum(i.output_tokens for i in result.items),
                    cache_read_tokens=sum(i.cache_read_tokens for i in result.items),
                    estimated_cost_usd=cost,
                    latency_ms=result.latency_ms,
                    finished_at=utcnow(),
                )
            )
