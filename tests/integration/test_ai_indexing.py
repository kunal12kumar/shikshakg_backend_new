"""Embedding index against real PostgreSQL + pgvector and Redis, with a deterministic fake
Bedrock: idempotent indexing, change detection, lifecycle, failure isolation, exam-scoped
retrieval, the ANN index path, and the outbox event that triggers re-indexing."""

import asyncio
import uuid
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.ai.embedding_text import EMBEDDING_TEXT_VERSION
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.indexing import EmbeddingIndexer
from app.modules.ai.models import QuestionEmbedding
from app.modules.ai.retrieval import retrieve_similar
from app.modules.catalog.models import Exam, Topic
from app.modules.questions.models import Question, QuestionTranslation
from app.platform.llm.bedrock import BedrockClient
from app.platform.outbox.models import OutboxEvent
from tests.ai_helpers import FakeBedrock, make_question, word_vector

Sessions = async_sessionmaker[AsyncSession]
MODEL = "amazon.titan-embed-text-v2:0"
pytestmark = pytest.mark.usefixtures("seeded")


def _indexer(sessions: Sessions, fake: FakeBedrock, redis: Redis | None = None) -> EmbeddingIndexer:
    embedder = EmbeddingService(
        fake,  # type: ignore[arg-type]  # duck-typed BedrockClient
        model_id=MODEL,
        dimensions=1024,
        redis=redis,
    )
    return EmbeddingIndexer(sessions, embedder, concurrency=4)


async def _new(sessions: Sessions, **kwargs: Any) -> uuid.UUID:
    async with sessions() as session, session.begin():
        return await make_question(session, **kwargs)


async def _rows(sessions: Sessions, qid: uuid.UUID) -> list[QuestionEmbedding]:
    async with sessions() as session:
        return list(
            await session.scalars(
                select(QuestionEmbedding)
                .where(QuestionEmbedding.question_id == qid)
                .order_by(QuestionEmbedding.language)
            )
        )


async def _exam_id(sessions: Sessions, slug: str = "ssc-cgl") -> uuid.UUID:
    async with sessions() as session:
        value = await session.scalar(select(Exam.id).where(Exam.slug == slug))
    assert value is not None
    return value


# ── indexing ─────────────────────────────────────────────────────────────────────────────────


async def test_every_translation_gets_a_row_with_denormalised_filters(
    session_factory: Sessions,
) -> None:
    qid = await _new(
        session_factory, translations={"en": "capital of Maurya", "hi": "मौर्य राजधानी"}
    )
    report = await _indexer(session_factory, FakeBedrock()).index_questions([qid])
    assert (report.embedded, report.failed) == (2, [])
    rows = await _rows(session_factory, qid)
    assert [r.language for r in rows] == ["en", "hi"]
    assert all(r.is_active and r.is_published for r in rows)
    assert all(r.model == MODEL and r.model_version == EMBEDDING_TEXT_VERSION for r in rows)
    assert all(r.dimensions == 1024 and len(r.embedding) == 1024 for r in rows)
    assert len({r.exam_id for r in rows}) == 1


async def test_rerunning_costs_nothing(session_factory: Sessions) -> None:
    qid = await _new(session_factory)
    fake = FakeBedrock()
    indexer = _indexer(session_factory, fake)
    await indexer.index_questions([qid])
    assert len(fake.calls) == 1
    again = await indexer.index_questions([qid])
    assert (again.embedded, again.unchanged) == (0, 1)
    assert len(fake.calls) == 1  # no second Bedrock call


async def test_force_reembeds_even_when_unchanged(session_factory: Sessions) -> None:
    qid = await _new(session_factory)
    fake = FakeBedrock()
    indexer = _indexer(session_factory, fake)
    await indexer.index_questions([qid])
    await indexer.index_questions([qid], force=True)
    assert len(fake.calls) == 2
    assert len(await _rows(session_factory, qid)) == 1  # upsert, never a duplicate row


async def test_editing_the_text_reembeds(session_factory: Sessions) -> None:
    qid = await _new(session_factory, translations={"en": "old wording entirely"})
    fake = FakeBedrock()
    indexer = _indexer(session_factory, fake)
    await indexer.index_questions([qid])
    before = (await _rows(session_factory, qid))[0]
    async with session_factory() as session, session.begin():
        await session.execute(
            update(QuestionTranslation)
            .where(QuestionTranslation.question_id == qid)
            .values(stem="completely new wording")
        )
    await indexer.index_questions([qid])
    after = (await _rows(session_factory, qid))[0]
    assert len(fake.calls) == 2
    assert after.text_hash != before.text_hash


async def test_text_relevant_metadata_change_reembeds_and_refreshes_filters(
    session_factory: Sessions,
) -> None:
    qid = await _new(session_factory, topic_slug="mauryan-empire")
    fake = FakeBedrock()
    indexer = _indexer(session_factory, fake)
    await indexer.index_questions([qid])
    async with session_factory() as session, session.begin():
        await session.execute(update(Question).where(Question.id == qid).values(difficulty="hard"))
    report = await indexer.index_questions([qid])
    # Difficulty is part of the embedded text, so this re-embeds; a pure filter change
    # (source_type) does not, see the next test.
    assert report.embedded == 1
    assert (await _rows(session_factory, qid))[0].difficulty == "hard"


async def test_filter_only_change_does_not_call_bedrock(session_factory: Sessions) -> None:
    qid = await _new(session_factory)
    fake = FakeBedrock()
    indexer = _indexer(session_factory, fake)
    await indexer.index_questions([qid])
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Question).where(Question.id == qid).values(source_type="ADMIN_CREATED")
        )
    report = await indexer.index_questions([qid])
    assert (report.embedded, report.unchanged) == (0, 1)
    assert len(fake.calls) == 1
    assert (await _rows(session_factory, qid))[0].source_type == "ADMIN_CREATED"


async def test_in_review_is_active_but_not_published_and_drafts_are_not_indexed(
    session_factory: Sessions,
) -> None:
    review = await _new(session_factory, status="in_review")
    draft = await _new(session_factory, status="draft")
    await _indexer(session_factory, FakeBedrock()).index_questions([review, draft])
    [row] = await _rows(session_factory, review)
    assert (row.is_active, row.is_published) == (True, False)
    assert await _rows(session_factory, draft) == []


async def test_retiring_a_question_deactivates_its_rows(session_factory: Sessions) -> None:
    qid = await _new(session_factory)
    indexer = _indexer(session_factory, FakeBedrock())
    await indexer.index_questions([qid])
    async with session_factory() as session, session.begin():
        await session.execute(update(Question).where(Question.id == qid).values(status="retired"))
    report = await indexer.index_questions([qid])
    assert report.deactivated == 1
    [row] = await _rows(session_factory, qid)
    assert (row.is_active, row.is_published) == (False, False)


async def test_one_failing_translation_does_not_abort_the_batch(session_factory: Sessions) -> None:
    good = await _new(session_factory, translations={"en": "good question text"})
    bad = await _new(session_factory, translations={"en": "EXPLODE this one"})
    report = await _indexer(session_factory, FakeBedrock()).index_questions([good, bad])
    assert report.embedded == 1
    assert [(qid, lang) for qid, lang, _ in report.failed] == [(bad, "en")]
    assert len(await _rows(session_factory, good)) == 1
    assert await _rows(session_factory, bad) == []


async def test_stale_detection_and_reindex_backfill(session_factory: Sessions) -> None:
    first = await _new(session_factory, translations={"en": "alpha question"})
    second = await _new(session_factory, translations={"en": "beta question"})
    fake = FakeBedrock()
    indexer = _indexer(session_factory, fake)
    assert set(await indexer.find_stale()) == {first, second}
    report = await indexer.reindex()
    assert (report.embedded, report.failed) == (2, [])
    assert await indexer.find_stale() == []
    # An edit makes exactly that question stale again.
    async with session_factory() as session, session.begin():
        await session.execute(
            update(QuestionTranslation)
            .where(QuestionTranslation.question_id == first)
            .values(stem="alpha question reworded")
        )
    assert await indexer.find_stale() == [first]
    again = await indexer.reindex()
    assert again.embedded == 1
    assert len(fake.calls) == 3


async def test_reindex_does_not_loop_forever_on_a_permanent_failure(
    session_factory: Sessions,
) -> None:
    await _new(session_factory, translations={"en": "EXPLODE permanently"})
    report = await asyncio.wait_for(_indexer(session_factory, FakeBedrock()).reindex(), 10)
    assert len(report.failed) == 1


async def test_dimension_mismatch_is_refused_up_front(session_factory: Sessions) -> None:
    embedder = EmbeddingService(FakeBedrock(), model_id=MODEL, dimensions=512)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="vector\\(1024\\)"):
        EmbeddingIndexer(session_factory, embedder)


async def test_embedding_cache_avoids_repeat_calls(
    session_factory: Sessions, redis_client: Redis
) -> None:
    fake = FakeBedrock()
    embedder = EmbeddingService(fake, model_id=MODEL, dimensions=1024, redis=redis_client)  # type: ignore[arg-type]
    first = await embedder.embed("same text")
    second = await embedder.embed("same text")
    assert len(fake.calls) == 1
    assert first == pytest.approx(second, abs=1e-6)


# ── retrieval ────────────────────────────────────────────────────────────────────────────────


async def _search(sessions: Sessions, exam: uuid.UUID, query: str, **kwargs: Any) -> list[Any]:
    async with sessions() as session, session.begin():
        return await retrieve_similar(
            session,
            exam_id=exam,
            query_vector=word_vector(query),
            model_id=MODEL,
            **kwargs,
        )


async def test_retrieval_is_scoped_to_the_exam(session_factory: Sessions) -> None:
    mine = await _new(
        session_factory, exam_slug="ssc-cgl", translations={"en": "mauryan capital city"}
    )
    other = await _new(
        session_factory, exam_slug="upsc", translations={"en": "mauryan capital city"}
    )
    await _indexer(session_factory, FakeBedrock()).index_questions([mine, other])
    hits = await _search(
        session_factory, await _exam_id(session_factory, "ssc-cgl"), "mauryan capital city"
    )
    assert [h.question_id for h in hits] == [mine]


async def test_students_see_published_only_staff_can_include_review(
    session_factory: Sessions,
) -> None:
    live = await _new(session_factory, translations={"en": "river valley civilisation"})
    pending = await _new(
        session_factory,
        status="in_review",
        translations={"en": "river valley civilisation pending"},
    )
    await _indexer(session_factory, FakeBedrock()).index_questions([live, pending])
    exam = await _exam_id(session_factory)
    student_view = await _search(session_factory, exam, "river valley civilisation")
    staff_view = await _search(
        session_factory, exam, "river valley civilisation", published_only=False
    )
    assert [h.question_id for h in student_view] == [live]
    assert {h.question_id for h in staff_view} == {live, pending}


async def test_results_are_ranked_and_one_per_question_across_translations(
    session_factory: Sessions,
) -> None:
    both = await _new(
        session_factory,
        translations={"en": "gupta dynasty founder", "hi": "गुप्त वंश संस्थापक"},
    )
    far = await _new(session_factory, translations={"en": "indus valley great bath"})
    await _indexer(session_factory, FakeBedrock()).index_questions([both, far])
    hits = await _search(session_factory, await _exam_id(session_factory), "gupta dynasty founder")
    assert [h.question_id for h in hits] == [both, far]
    assert hits[0].similarity > hits[1].similarity
    only_hindi = await _search(
        session_factory, await _exam_id(session_factory), "गुप्त वंश संस्थापक", language="hi"
    )
    assert [h.question_id for h in only_hindi] == [both]


async def test_topic_subject_allow_and_exclude_filters(session_factory: Sessions) -> None:
    maurya = await _new(
        session_factory, topic_slug="mauryan-empire", translations={"en": "ashoka edicts"}
    )
    gupta = await _new(
        session_factory, topic_slug="gupta-empire", translations={"en": "ashoka edicts gupta"}
    )
    await _indexer(session_factory, FakeBedrock()).index_questions([maurya, gupta])
    exam = await _exam_id(session_factory)
    async with session_factory() as session:
        topic = await session.scalar(select(Topic).where(Topic.slug == "gupta-empire"))
    assert topic is not None
    by_topic = await _search(session_factory, exam, "ashoka edicts", topic_id=topic.id)
    assert [h.question_id for h in by_topic] == [gupta]
    assert [
        h.question_id
        for h in await _search(session_factory, exam, "ashoka edicts", exclude_ids=[maurya])
    ] == [gupta]
    assert [
        h.question_id
        for h in await _search(session_factory, exam, "ashoka edicts", allow_ids=[maurya])
    ] == [maurya]


async def test_k_must_be_positive(session_factory: Sessions) -> None:
    with pytest.raises(ValueError, match="k must"):
        await _search(session_factory, await _exam_id(session_factory), "x", k=0)


async def test_ann_index_path_matches_exact_search_under_a_strict_filter(
    session_factory: Sessions,
) -> None:
    """Forces the HNSW index (seq scan off) on a few hundred rows and checks the filtered ANN
    query still returns a full, correct top-k (iterative scans; plan R9)."""
    words = [f"w{i}" for i in range(40)]
    ids: list[uuid.UUID] = []
    async with session_factory() as session, session.begin():
        for i in range(150):
            stem = " ".join(words[(i * 3 + j) % 40] for j in range(6))
            topic = "mauryan-empire" if i % 10 == 0 else "gupta-empire"
            ids.append(await make_question(session, topic_slug=topic, translations={"en": stem}))
    await _indexer(session_factory, FakeBedrock()).index_questions(ids)
    exam = await _exam_id(session_factory)
    async with session_factory() as session:
        topic = await session.scalar(select(Topic).where(Topic.slug == "mauryan-empire"))
    assert topic is not None
    query = " ".join(words[:6])

    async def run(exact: bool) -> list[uuid.UUID]:
        async with session_factory() as session, session.begin():
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            hits = await retrieve_similar(
                session,
                exam_id=exam,
                query_vector=word_vector(query),
                model_id=MODEL,
                k=10,
                topic_id=topic.id,
                exact=exact,
            )
        return [h.question_id for h in hits]

    ann, exact = await run(False), await run(True)
    assert len(ann) == 10  # the strict filter (10% of rows) did not starve the ANN scan
    assert len(set(ann) & set(exact)) >= 9


async def test_hnsw_index_exists_with_cosine_ops(session_factory: Sessions) -> None:
    async with session_factory() as session:
        definition = await session.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_question_embeddings_hnsw'")
        )
    assert definition is not None
    assert "hnsw" in definition
    assert "vector_cosine_ops" in definition


# ── events ───────────────────────────────────────────────────────────────────────────────────


async def test_status_change_emits_a_reindex_event(
    client: Any, staff: dict[str, Any], session_factory: Sessions
) -> None:
    from tests.helpers import bearer

    qid = await _new(session_factory, status="in_review")
    response = await client.post(
        f"/api/v1/admin/questions/{qid}/status",
        headers=bearer(staff),
        json={"status": "published"},
    )
    assert response.status_code == 200, response.text
    async with session_factory() as session:
        events = list(
            await session.scalars(
                select(OutboxEvent).where(OutboxEvent.event_type == "ai.questions_changed")
            )
        )
    assert len(events) == 1
    assert events[0].payload == {"question_ids": [str(qid)]}


async def test_event_type_is_routed_to_the_ai_queue() -> None:
    from app.platform.outbox.registry import route_for

    route = route_for("ai.questions_changed")
    assert (route.task, route.queue) == ("ai.handle_questions_changed", "ai")


async def test_index_row_count_matches_translations(session_factory: Sessions) -> None:
    ids = [
        await _new(session_factory, translations={"en": f"q number {i}", "hi": f"प्रश्न {i}"})
        for i in range(3)
    ]
    await _indexer(session_factory, FakeBedrock()).index_questions(ids)
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(QuestionEmbedding)) == 6


async def test_bedrock_client_is_the_real_adapter_type() -> None:
    """Guards the duck-typing above: the fake must keep the real `embed` signature."""
    import inspect

    assert list(inspect.signature(BedrockClient.embed).parameters) == [
        "self",
        "text",
        "model_id",
        "expected_dimensions",
    ]
