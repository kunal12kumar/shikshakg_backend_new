"""The generation pipeline against real PostgreSQL + pgvector, with the LLMs, Wikipedia and Bedrock
embeddings replaced by deterministic fakes. The properties that matter: per-source isolation,
bounded repair, no invented facts, every source recorded, and nothing unvetted reaching students."""

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.ai.drafts import DraftParseError, GeneratedDraft
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.generator import (
    Generated,
    LLMCall,
    SourceQuestion,
)
from app.modules.ai.grounding import GroundingContext
from app.modules.ai.indexing import EmbeddingIndexer
from app.modules.ai.models import (
    AiGenerationItem,
    AiGenerationRun,
    ItemStatus,
    QuestionEmbedding,
    QuestionValidation,
    RunMode,
    RunStatus,
)
from app.modules.ai.pipeline import GenerationPipeline, PipelineOptions
from app.modules.ai.policy import EffectivePolicy, PolicyValues
from app.modules.ai.sources import load_sources
from app.modules.questions.models import Question, QuestionTranslation
from app.platform.llm.bedrock import LLMError, LLMUsage
from tests.ai_helpers import FakeBedrock, make_question

Sessions = async_sessionmaker[AsyncSession]
MODEL = "amazon.titan-embed-text-v2:0"
CONTEXT_TEXT = (
    "India's Gupta Empire existed from the mid 3rd century to mid 6th century CE in India. "
    "Sri Gupta founded the dynasty. Samudragupta expanded it across India. Chandragupta II "
    "patronised arts in India. The Chinese traveller Faxian visited during his reign."
)
EVIDENCE = "Samudragupta expanded it across India."
pytestmark = pytest.mark.usefixtures("seeded")


def policy(**overrides: Any) -> EffectivePolicy:
    return EffectivePolicy(None, 0, None, "default", PolicyValues(**overrides))


def draft(
    question: str, *, answer: str = "A", evidence: str = EVIDENCE, **options: str
) -> GeneratedDraft:
    opts = {"A": "समुद्रगुप्त", "B": "अशोक", "C": "हर्ष", "D": "कनिष्क"} | options
    return GeneratedDraft.model_validate(
        {
            "question": question,
            "options": opts,
            "answer": answer,
            "evidence": evidence,
            "explanation": "गुप्त साम्राज्य का विस्तार समुद्रगुप्त ने किया।",
        }
    )


def call() -> LLMCall:
    return LLMCall("apac.amazon.nova-pro-v1:0", LLMUsage(100, 50, 0, 0, 10), "end_turn")


class FakeGenerator:
    """Stands in for QuestionGenerator. `plan` is called with (source, attempt, feedback)."""

    def __init__(self, plan: Callable[[SourceQuestion, int, str | None], GeneratedDraft]) -> None:
        self.plan = plan
        self.calls: list[tuple[str, str | None]] = []
        self.prompt = type(
            "P",
            (),
            {"name": "question_generation", "label": "question_generation/v1", "sha256": "x" * 64},
        )()

    async def generate(
        self, source: SourceQuestion, grounding: Any, *, language: str, feedback: str | None = None
    ) -> Generated:
        attempt = sum(1 for sid, _ in self.calls if sid == source.question_id) + 1
        self.calls.append((source.question_id, feedback))
        return Generated(self.plan(source, attempt, feedback), call())


class Verdict:
    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


class FakeSolver:
    def __init__(self, answer: str | None = None) -> None:
        self.answer = answer
        self.prompt = type("P", (), {"name": "solve_check", "label": "solve_check/v1"})()

    async def solve(self, d: GeneratedDraft) -> Any:
        return Verdict(answer=self.answer or d.answer, call=call())


class FakeScope:
    def __init__(self, in_scope: bool = True) -> None:
        self.in_scope = in_scope
        self.prompt = type("P", (), {"name": "scope_check", "label": "scope_check/v1"})()

    async def check(self, d: GeneratedDraft, source: SourceQuestion) -> Any:
        return Verdict(in_scope=self.in_scope, reason="off topic", call=call())


class FakeCritic:
    def __init__(self, problems: list[str] | None = None) -> None:
        self.problems = problems or []
        self.seen_neighbors: list[list[str]] = []
        self.prompt = type("P", (), {"name": "critic", "label": "critic/v3"})()

    async def review(self, d: Any, source: Any, grounding: Any, neighbors: Any = None) -> Any:
        self.seen_neighbors.append(list(neighbors or []))
        return Verdict(problems=self.problems, issues="x", call=call())


class FakeGrounding:
    name = "fake"

    def __init__(self, text: str = CONTEXT_TEXT, status: str = "success") -> None:
        self.text = text
        self.status = status
        self.requests: list[tuple[str, str | None]] = []

    async def get_context(self, query: str, *, page: str | None = None) -> GroundingContext:
        self.requests.append((query, page))
        if self.status != "success":
            return GroundingContext("fake", query, self.status)  # type: ignore[arg-type]
        return GroundingContext(
            "fake", query, "success", title="Gupta Empire", url="u", text=self.text
        )


class Harness:
    def __init__(self, sessions: Sessions, settings: Any, **parts: Any) -> None:
        self.sessions = sessions
        self.bedrock = FakeBedrock()
        embedder = EmbeddingService(self.bedrock, model_id=MODEL, dimensions=1024)  # type: ignore[arg-type]
        self.generator = parts.get("generator") or FakeGenerator(
            lambda s, n, f: draft("गुप्त काल में किस शासक ने साम्राज्य का विस्तार पूरे भारत में किया?")
        )
        self.solver = parts.get("solver") or FakeSolver()
        self.scope = parts.get("scope") or FakeScope()
        self.critic = parts.get("critic") or FakeCritic()
        self.grounding = parts.get("grounding") or FakeGrounding()
        self.pipeline = GenerationPipeline(
            sessions,
            settings=settings,
            generator=self.generator,  # type: ignore[arg-type]
            solver=self.solver,  # type: ignore[arg-type]
            scope_checker=self.scope,  # type: ignore[arg-type]
            critic=self.critic,  # type: ignore[arg-type]
            embedder=embedder,
            grounding=self.grounding,
            indexer=EmbeddingIndexer(sessions, embedder),
        )

    async def sources(self, *stems: str, topic: str = "gupta-empire") -> list[SourceQuestion]:
        ids = []
        for stem in stems:
            async with self.sessions() as session, session.begin():
                ids.append(
                    await make_question(
                        session,
                        topic_slug=topic,
                        status="published",
                        translations={"hi": stem},
                    )
                )
        async with self.sessions() as session:
            return await load_sources(session, ids, language="hi")

    async def run(self, sources: list[SourceQuestion], **kwargs: Any) -> Any:
        kwargs.setdefault("policy", policy())
        return await self.pipeline.run(sources, **kwargs)


@pytest.fixture
def harness(session_factory: Sessions, app_settings: Any) -> Callable[..., Harness]:
    def make(**parts: Any) -> Harness:
        return Harness(session_factory, app_settings, **parts)

    return make


async def _count(sessions: Sessions, model: Any) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


# ── the happy path and what it records ───────────────────────────────────────────────────────


async def test_accepted_draft_is_stored_in_review_indexed_and_fully_traced(
    harness: Callable[..., Harness], session_factory: Sessions
) -> None:
    h = harness()
    [source] = await h.sources("गुप्त वंश के स्वर्ण युग का वर्णन कीजिए")
    result = await h.run([source], mode=RunMode.BANK_FILL)

    [item] = result.items
    assert item.status == ItemStatus.IN_REVIEW
    assert result.status == RunStatus.SUCCEEDED
    assert item.question_id is not None
    async with session_factory() as session:
        question = await session.get(Question, item.question_id)
        assert question is not None
        assert (question.status, question.source_type) == ("in_review", "AI_GENERATED")
        assert question.correct_options == ["A"]
        assert (question.topic_id, question.difficulty) == (
            uuid.UUID(source.topic_id or ""),
            source.difficulty,
        )  # inherited, never chosen by the model
        translation = await session.get(QuestionTranslation, (item.question_id, "hi"))
        assert translation is not None
        assert translation.explanation
        embeddings = await session.scalar(
            select(func.count())
            .select_from(QuestionEmbedding)
            .where(QuestionEmbedding.question_id == item.question_id)
        )
        assert embeddings == 1  # the new question is searchable immediately
        run = await session.get(AiGenerationRun, result.run_id)
        assert run is not None
        assert (run.status, run.produced_count, run.requested_count) == ("succeeded", 1, 1)
        assert run.llm_calls == 4  # generate + scope + critic + solve
        assert run.input_tokens == 400
        assert run.estimated_cost_usd is not None
        assert run.policy_snapshot["max_repair_attempts"] == 1
        assert "critic" in run.prompt_versions
        row = await session.scalar(
            select(AiGenerationItem).where(AiGenerationItem.run_id == run.id)
        )
        assert row is not None
        assert row.grounding["title"] == "Gupta Empire"
        assert "text" not in row.grounding  # provenance, not the copied text
        checks = {
            v.check_name
            for v in await session.scalars(
                select(QuestionValidation).where(QuestionValidation.item_id == row.id)
            )
        }
        assert {
            "evidence",
            "exact_duplicate",
            "paraphrase",
            "scope_check",
            "critic",
            "solve_check",
        } <= checks


async def test_unvetted_output_is_never_auto_published_by_default(
    harness: Callable[..., Harness], session_factory: Sessions
) -> None:
    h = harness()
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source])
    assert result.items[0].status == ItemStatus.IN_REVIEW  # auto_publish is off by default


async def test_auto_publish_needs_the_policy_calibrated_thresholds_and_a_passing_solve_check(
    harness: Callable[..., Harness], session_factory: Sessions
) -> None:
    h = harness()
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source], policy=policy(auto_publish=True))
    assert result.items[0].status == ItemStatus.SUCCESS
    async with session_factory() as session:
        question = await session.get(Question, result.items[0].question_id)
        assert question is not None
        assert question.status == "published"
        assert question.published_at is not None

    h2 = harness(
        generator=FakeGenerator(lambda s, n, f: draft("गुप्त काल की एक अलग घटना कौन सी थी?"))
    )
    [other] = await h2.sources("गुप्त वंश का दूसरा प्रश्न")
    uncalibrated = await h2.run(
        [other], policy=policy(auto_publish=True, dup_threshold=None, pyq_similarity_threshold=None)
    )
    assert uncalibrated.items[0].status == ItemStatus.IN_REVIEW
    assert any("not calibrated" in w for w in uncalibrated.items[0].warnings)


# ── no invented facts ────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", ["no_result", "error"])
async def test_no_grounding_means_no_question_and_no_llm_call(
    harness: Callable[..., Harness], status: str
) -> None:
    h = harness(grounding=FakeGrounding(status=status))
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source])
    assert result.items[0].status == ItemStatus.SKIPPED_NO_CONTEXT
    assert h.generator.calls == []
    assert result.status == RunStatus.FAILED


async def test_unsupported_evidence_is_rejected_and_repaired_with_the_exact_problem(
    harness: Callable[..., Harness],
) -> None:
    def plan(source: SourceQuestion, attempt: int, feedback: str | None) -> GeneratedDraft:
        if attempt == 1:
            return draft("गुप्त काल का प्रश्न क्या है?", evidence="Ashoka built ten thousand stupas.")
        assert feedback is not None
        assert "word for word" in feedback  # the repair prompt carries the specific failure
        return draft("गुप्त काल में किस शासक ने साम्राज्य का विस्तार किया?")

    h = harness(generator=FakeGenerator(plan))
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source])
    item = result.items[0]
    assert (item.status, item.attempts, item.repairs) == (ItemStatus.IN_REVIEW, 2, 1)
    assert len(h.generator.calls) == 2


async def test_repair_is_bounded_and_then_the_item_fails_with_a_reason(
    harness: Callable[..., Harness],
) -> None:
    h = harness(
        generator=FakeGenerator(
            lambda s, n, f: draft("गुप्त प्रश्न?", evidence="invented sentence here")
        )
    )
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source], policy=policy(max_repair_attempts=1))
    item = result.items[0]
    assert item.status == ItemStatus.VALIDATION_FAILED
    assert len(h.generator.calls) == 2  # one attempt plus exactly one repair, never a loop
    assert "word for word" in (item.reason or "")
    assert result.items[0].question_id is None
    assert await _count(h.sessions, Question) == 1  # only the source question exists


async def test_zero_repairs_means_a_single_attempt(harness: Callable[..., Harness]) -> None:
    h = harness(
        generator=FakeGenerator(
            lambda s, n, f: draft("गुप्त प्रश्न?", evidence="invented sentence here")
        )
    )
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    await h.run([source], policy=policy(max_repair_attempts=0))
    assert len(h.generator.calls) == 1


# ── rewording and duplicates ─────────────────────────────────────────────────────────────────


async def test_a_reworded_source_question_is_rejected(harness: Callable[..., Harness]) -> None:
    stem = "गुप्त काल में किस शासक ने साम्राज्य का विस्तार पूरे भारत में किया"
    h = harness(generator=FakeGenerator(lambda s, n, f: draft(stem + "?")))
    [source] = await h.sources(stem)
    result = await h.run([source], policy=policy(max_repair_attempts=0))
    assert result.items[0].status == ItemStatus.VALIDATION_FAILED
    assert "source question" in (result.items[0].reason or "")


async def test_identical_question_already_in_the_bank_is_a_duplicate(
    harness: Callable[..., Harness], session_factory: Sessions
) -> None:
    text = "गुप्त काल में किस शासक ने साम्राज्य का विस्तार पूरे भारत में किया?"
    h = harness(generator=FakeGenerator(lambda s, n, f: draft(text)))
    [source, other] = await h.sources("बिल्कुल अलग स्रोत प्रश्न शब्द", "एक और स्रोत सवाल")
    async with session_factory() as session, session.begin():
        await session.execute(
            QuestionTranslation.__table__.update()
            .where(QuestionTranslation.question_id == uuid.UUID(other.question_id))
            .values(stem=text)
        )
        from app.modules.questions.validation import content_hash

        await session.execute(
            QuestionTranslation.__table__.update()
            .where(QuestionTranslation.question_id == uuid.UUID(other.question_id))
            .values(
                options=draft(text).options_dict(),
                content_hash=content_hash(text, draft(text).options_dict()),
            )
        )
    result = await h.run([source], policy=policy(max_repair_attempts=0))
    assert result.items[0].status == ItemStatus.DUPLICATE


async def test_two_identical_drafts_in_one_run_keep_only_the_first(
    harness: Callable[..., Harness],
) -> None:
    same = draft("गुप्त काल में किस शासक ने साम्राज्य का विस्तार पूरे भारत में किया?")
    h = harness(generator=FakeGenerator(lambda s, n, f: same))
    sources = await h.sources("पहला स्रोत प्रश्न", "दूसरा स्रोत प्रश्न")
    result = await h.run(sources, policy=policy(max_repair_attempts=0))
    statuses = [i.status for i in result.items]
    assert statuses[0] == ItemStatus.IN_REVIEW
    assert statuses[1] in (ItemStatus.DUPLICATE, ItemStatus.VALIDATION_FAILED)
    assert result.status == RunStatus.PARTIAL


# ── LLM validators ───────────────────────────────────────────────────────────────────────────


async def test_solver_disagreement_rejects(harness: Callable[..., Harness]) -> None:
    h = harness(solver=FakeSolver(answer="B"))
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source], policy=policy(max_repair_attempts=0))
    assert result.items[0].status == ItemStatus.SOLVE_CHECK_FAILED
    assert result.items[0].solve_answer == "B"


async def test_out_of_scope_draft_is_rejected(harness: Callable[..., Harness]) -> None:
    h = harness(scope=FakeScope(in_scope=False))
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source], policy=policy(max_repair_attempts=0))
    assert result.items[0].status == ItemStatus.VALIDATION_FAILED
    assert "not about the required" in (result.items[0].reason or "")


async def test_critic_problems_reject_and_the_critic_sees_neighbouring_questions(
    harness: Callable[..., Harness],
) -> None:
    critic = FakeCritic(problems=["it tests the same fact as the source question"])
    h = harness(critic=critic)
    sources = await h.sources("पहला स्रोत सवाल शब्द", "कुछ और अलग सवाल यहाँ")
    result = await h.run(sources[:1], policy=policy(max_repair_attempts=0))
    assert result.items[0].status == ItemStatus.SOLVE_CHECK_FAILED
    assert critic.seen_neighbors  # the bank's nearest questions were passed for the repeat check


async def test_llm_validators_can_be_disabled_by_policy(harness: Callable[..., Harness]) -> None:
    h = harness(solver=FakeSolver("B"), scope=FakeScope(False), critic=FakeCritic(["x"]))
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run(
        [source],
        policy=policy(solve_check_enabled=False, scope_check_enabled=False, critic_enabled=False),
    )
    assert result.items[0].status == ItemStatus.IN_REVIEW


# ── isolation, budgets, edge cases ───────────────────────────────────────────────────────────


async def test_one_sources_failures_never_affect_the_others(
    harness: Callable[..., Harness],
) -> None:
    class Flaky(FakeGenerator):
        async def generate(
            self,
            source: SourceQuestion,
            grounding: Any,
            *,
            language: str,
            feedback: str | None = None,
        ) -> Generated:
            if "दूसरा" in source.stem:
                raise LLMError("provider down")
            if "तीसरा" in source.stem:
                raise DraftParseError("missing tags: C")
            return await super().generate(source, grounding, language=language, feedback=feedback)

    h = harness(
        generator=Flaky(lambda s, n, f: draft("गुप्त काल में किस शासक ने साम्राज्य का विस्तार किया?"))
    )
    sources = await h.sources("पहला स्रोत सवाल", "दूसरा स्रोत सवाल", "तीसरा स्रोत सवाल")
    result = await h.run(sources, policy=policy(max_repair_attempts=0))
    assert [i.status for i in result.items] == [
        ItemStatus.IN_REVIEW,
        ItemStatus.LLM_FAILED,
        ItemStatus.INVALID_OUTPUT,
    ]
    assert result.status == RunStatus.PARTIAL
    async with h.sessions() as session:  # every source has exactly one recorded item
        rows = await session.scalar(select(func.count()).select_from(AiGenerationItem))
    assert rows == 3


async def test_each_llm_call_sees_exactly_one_source(harness: Callable[..., Harness]) -> None:
    h = harness()
    sources = await h.sources("पहला स्रोत सवाल", "दूसरा स्रोत सवाल", "तीसरा स्रोत सवाल")
    await h.run(sources, policy=policy(max_repair_attempts=0))
    called = [sid for sid, _ in h.generator.calls]
    assert sorted(called) == sorted(s.question_id for s in sources)
    assert len(called) == len(set(called))  # one call per source, none shared


async def test_grounding_is_fetched_once_per_topic_not_once_per_source(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    sources = await h.sources("पहला स्रोत सवाल", "दूसरा स्रोत सवाल", "तीसरा स्रोत सवाल")
    await h.run(sources, policy=policy(max_repair_attempts=0))
    assert len(h.grounding.requests) == 1


async def test_curated_page_is_used_for_its_topic(harness: Callable[..., Harness]) -> None:
    h = harness()
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    await h.run([source], policy=policy(grounding_pages={"gupta-empire": "Gupta Empire"}))
    assert h.grounding.requests[0][1] == "Gupta Empire"


async def test_a_searched_page_that_never_mentions_the_country_is_not_used(
    harness: Callable[..., Harness],
) -> None:
    h = harness(
        grounding=FakeGrounding(
            text="Samudragupta expanded it across India. Little else is said here."
        )
    )
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    result = await h.run([source])
    assert result.items[0].status == ItemStatus.SKIPPED_NO_CONTEXT
    assert h.generator.calls == []
    # ...but a page staff curated for the topic is trusted.
    curated = await h.run([source], policy=policy(grounding_pages={"gupta-empire": "Some Page"}))
    assert curated.items[0].status == ItemStatus.IN_REVIEW


async def test_token_cap_marks_remaining_items_over_budget(harness: Callable[..., Harness]) -> None:
    h = harness()
    sources = await h.sources("पहला स्रोत सवाल", "दूसरा स्रोत सवाल", "तीसरा स्रोत सवाल")
    result = await h.run(sources, policy=policy(max_job_output_tokens=1, max_repair_attempts=0))
    statuses = [i.status for i in result.items]
    assert statuses[0] == ItemStatus.IN_REVIEW
    assert statuses[1:] == [ItemStatus.OVER_BUDGET, ItemStatus.OVER_BUDGET]
    assert len(h.generator.calls) == 1


async def test_cost_cap_stops_spending(harness: Callable[..., Harness]) -> None:
    h = harness()
    sources = await h.sources("पहला स्रोत सवाल", "दूसरा स्रोत सवाल")
    result = await h.run(sources, policy=policy(max_job_cost_usd="0", max_repair_attempts=0))
    assert [i.status for i in result.items] == [ItemStatus.OVER_BUDGET] * 2


async def test_empty_input_is_a_failed_run_without_side_effects(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    result = await h.run([])
    assert (result.run_id, result.status, result.items) == (None, RunStatus.FAILED, [])
    assert await _count(h.sessions, AiGenerationRun) == 0


async def test_a_run_never_mixes_exams(
    harness: Callable[..., Harness], session_factory: Sessions
) -> None:
    h = harness()
    [a] = await h.sources("पहला स्रोत सवाल")
    async with session_factory() as session, session.begin():
        other_id = await make_question(
            session, exam_slug="upsc", translations={"hi": "दूसरे परीक्षा का सवाल"}
        )
    async with session_factory() as session:
        [b] = await load_sources(session, [other_id], language="hi")
    with pytest.raises(ValueError, match="never mixes exams"):
        await h.run([a, b])


async def test_dry_run_persists_nothing(harness: Callable[..., Harness]) -> None:
    h = harness()
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    before = await _count(h.sessions, Question)
    result = await h.run([source], options=PipelineOptions(persist=False))
    assert result.items[0].accepted
    assert result.run_id is None
    assert await _count(h.sessions, Question) == before
    assert await _count(h.sessions, AiGenerationRun) == 0


async def test_source_without_a_topic_is_skipped(
    harness: Callable[..., Harness], session_factory: Sessions
) -> None:
    h = harness()
    [source] = await h.sources("गुप्त वंश का प्रश्न")
    from dataclasses import replace

    result = await h.run([replace(source, topic_id=None)])
    assert result.items[0].status == ItemStatus.SKIPPED_NO_TOPIC
    assert h.generator.calls == []
