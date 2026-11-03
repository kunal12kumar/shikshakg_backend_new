"""The real Celery tasks for embedding upkeep, run eagerly through the worker's async runner with
a fake Bedrock: the outbox-event consumer and the beat sweep."""

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from celery.exceptions import Retry
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.ai.embeddings import EmbeddingService
from app.modules.ai.events import request_reindex
from app.modules.ai.indexing import EmbeddingIndexer
from app.modules.ai.models import QuestionEmbedding
from app.modules.ai.runtime import AiRuntime
from app.platform.outbox.models import OutboxEvent
from app.workers import runner
from app.workers.tasks import ai as ai_tasks
from tests.ai_helpers import FakeBedrock, make_question

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture
def fake_runtime(
    monkeypatch: pytest.MonkeyPatch, app_settings: Settings, session_factory: Sessions
) -> Iterator[FakeBedrock]:
    monkeypatch.setattr(runner, "get_settings", lambda: app_settings)
    monkeypatch.setattr(runner, "_loop", None)
    monkeypatch.setattr(runner, "_resources", None)
    fake = FakeBedrock()

    def build(_resources: object) -> AiRuntime:
        embedder = EmbeddingService(fake, model_id="amazon.titan-embed-text-v2:0", dimensions=1024)  # type: ignore[arg-type]
        return AiRuntime(
            embedder, EmbeddingIndexer(runner._get_resources().session_factory, embedder)
        )

    monkeypatch.setattr(ai_tasks, "_ai", build)
    yield fake
    runner._dispose_on_shutdown()


async def _run(task: object, *args: str) -> object:
    return await asyncio.to_thread(lambda: task.apply(args=list(args)).get())  # type: ignore[attr-defined]


async def _count(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(QuestionEmbedding)) or 0


@pytest.mark.usefixtures("fake_runtime")
async def test_event_consumer_indexes_the_changed_questions(session_factory: Sessions) -> None:
    async with session_factory() as session, session.begin():
        qid = await make_question(session)
        await request_reindex(session, [qid])
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "ai.questions_changed")
        )
    assert event_id is not None
    result = await _run(ai_tasks.handle_questions_changed, str(event_id))
    assert result == {"seen": 1, "embedded": 1, "failed": 0}
    assert await _count(session_factory) == 1
    # Redelivery of the same event is harmless.
    again = await _run(ai_tasks.handle_questions_changed, str(event_id))
    assert again == {"seen": 1, "embedded": 0, "failed": 0}
    assert await _count(session_factory) == 1


@pytest.mark.usefixtures("fake_runtime")
async def test_consumer_ignores_an_event_that_no_longer_exists() -> None:
    result = await _run(ai_tasks.handle_questions_changed, str(uuid.uuid4()))
    assert result == {"seen": 0, "embedded": 0, "failed": 0}


async def test_a_failed_embedding_makes_the_task_retry(
    session_factory: Sessions, fake_runtime: FakeBedrock
) -> None:
    async with session_factory() as session, session.begin():
        qid = await make_question(session, translations={"en": "EXPLODE always"})
        await request_reindex(session, [qid])
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "ai.questions_changed")
        )
    with pytest.raises(Retry, match="failed to embed"):
        await asyncio.to_thread(
            lambda: ai_tasks.handle_questions_changed.apply(args=[str(event_id)], throw=True).get()
        )


@pytest.mark.usefixtures("fake_runtime")
async def test_sweep_indexes_questions_that_emitted_no_event(session_factory: Sessions) -> None:
    async with session_factory() as session, session.begin():
        await make_question(session, translations={"en": "swept question one"})
        await make_question(session, translations={"en": "swept question two"})
    result = await _run(ai_tasks.sweep_embeddings)
    assert result == {"stale": 2, "embedded": 2, "failed": 0}
    assert await _count(session_factory) == 2
    assert await _run(ai_tasks.sweep_embeddings) == {"stale": 0, "embedded": 0, "failed": 0}
