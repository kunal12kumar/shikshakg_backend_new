"""Staff view of the embedding index: per-exam counts and the pending backlog agree with what
the sweep (`find_stale`) will actually embed."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.ai.embedding_status import EmbeddingStatusService
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.indexing import EmbeddingIndexer
from app.modules.questions.models import Question
from tests.ai_helpers import FakeBedrock, make_question
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
MODEL = "amazon.titan-embed-text-v2:0"
pytestmark = pytest.mark.usefixtures("seeded")


def _indexer(sessions: Sessions) -> EmbeddingIndexer:
    embedder = EmbeddingService(FakeBedrock(), model_id=MODEL, dimensions=1024)  # type: ignore[arg-type]
    return EmbeddingIndexer(sessions, embedder, concurrency=2)


async def _new(sessions: Sessions, **kwargs: Any) -> uuid.UUID:
    async with sessions() as session, session.begin():
        return await make_question(session, **kwargs)


async def test_counts_ready_missing_outdated_and_skipped(session_factory: Sessions) -> None:
    ready = await _new(session_factory, translations={"en": "ready", "hi": "तैयार"})
    edited = await _new(session_factory)
    await _new(session_factory, status="in_review")  # never embedded
    await _new(session_factory, status="draft")  # not indexed by design
    await _indexer(session_factory).index_questions([ready, edited])
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Question).where(Question.id == edited).values(difficulty="hard")
        )

    status = await EmbeddingStatusService(session_factory, model_id=MODEL).status()

    t = status.totals
    assert (t.published, t.in_review) == (2, 1)
    assert (t.ready, t.missing, t.outdated) == (1, 1, 1)
    assert status.pending_total == 2
    assert status.not_indexed == {"draft": 1}
    assert {p.reason for p in status.pending} == {"missing", "outdated"}
    assert [e.exam_slug for e in status.exams] == ["ssc-cgl"]
    assert status.last_embedded_at is not None

    # The status page's backlog is exactly what the sweep will pick up.
    stale = await _indexer(session_factory).find_stale()
    assert set(stale) == {p.question_id for p in status.pending}


async def test_backlog_clears_after_a_sweep(session_factory: Sessions) -> None:
    await _new(session_factory)
    indexer = _indexer(session_factory)
    service = EmbeddingStatusService(session_factory, model_id=MODEL)
    assert (await service.status()).pending_total == 1
    await indexer.reindex()
    after = await service.status()
    assert (after.pending_total, after.totals.ready) == (0, 1)
    assert after.pending == []


async def test_status_api_is_admin_only(
    client: AsyncClient, student: dict[str, Any], staff: dict[str, Any]
) -> None:
    url = "/api/v1/admin/ai/embeddings/status"
    assert (await client.get(url)).status_code == 401
    assert (await client.get(url, headers=bearer(student))).status_code == 403
    response = await client.get(url, headers=bearer(staff))
    assert response.status_code == 200
    body = response.json()
    assert body["sweep_interval_seconds"] == 600
    assert body["totals"]["published"] == 0
    assert body["exams"] == []
    assert body["pending"] == []
