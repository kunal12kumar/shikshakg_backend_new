"""The Celery tasks behind AI practice tests (event consumer, redelivery, sweep) and the bank-fill
runner, against real PostgreSQL."""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.ai.bank_fill import run_bank_fill
from app.modules.ai.models import AiGenerationRun
from app.modules.ai.pipeline import PipelineOptions
from app.modules.ai.policy import EffectivePolicy, PolicyService, PolicyValues
from app.modules.catalog.models import Topic
from app.modules.questions.models import Question
from app.platform.outbox.models import OutboxEvent
from app.workers import runner
from app.workers.tasks import ai as ai_tasks
from tests.ai_helpers import make_question
from tests.assessment_helpers import import_paper
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded")


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> Iterator[None]:
    monkeypatch.setattr(runner, "get_settings", lambda: app_settings)
    monkeypatch.setattr(runner, "_loop", None)
    monkeypatch.setattr(runner, "_resources", None)
    yield
    runner._dispose_on_shutdown()


async def _run(task: object, *args: str) -> object:
    return await asyncio.to_thread(lambda: task.apply(args=list(args)).get())  # type: ignore[attr-defined]


async def _request(client: AsyncClient, student: dict[str, Any], key: str = "k") -> dict[str, Any]:
    response = await client.post(
        "/api/v1/ai/practice-tests",
        headers=bearer(student) | {"Idempotency-Key": key},
        json={"exam_slug": "ssc-cgl", "topic_slug": "mauryan-empire", "count": 1},
    )
    assert response.status_code == 202, response.text
    job: dict[str, Any] = response.json()
    return job


@pytest.mark.usefixtures("worker")
async def test_event_consumer_builds_the_test_and_redelivery_is_harmless(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    async with session_factory() as session, session.begin():
        await make_question(session, translations={"hi": "गुप्त काल प्रश्न"})
    job = await _request(client, student)
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "ai.practice_requested")
        )
    assert event_id is not None
    assert await _run(ai_tasks.handle_practice_requested, str(event_id)) == "done"
    assert await _run(ai_tasks.handle_practice_requested, str(event_id)) == "skipped"
    done = (
        await client.get(f"/api/v1/ai/practice-tests/{job['job_id']}", headers=bearer(student))
    ).json()
    assert (done["status"], done["test_status"]) == ("succeeded", "ready")


@pytest.mark.usefixtures("worker")
async def test_event_for_a_missing_event_is_skipped() -> None:
    assert await _run(ai_tasks.handle_practice_requested, str(uuid.uuid4())) == "skipped"


@pytest.mark.usefixtures("worker")
async def test_sweep_redispatches_lost_jobs(
    client: AsyncClient,
    student: dict[str, Any],
    session_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = await _request(client, student)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(AiGenerationRun)
            .where(AiGenerationRun.id == uuid.UUID(job["job_id"]))
            .values(created_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 30))
        )
    dispatched: list[str] = []
    monkeypatch.setattr(
        ai_tasks.process_practice_job, "apply_async", lambda args: dispatched.append(args[0])
    )
    assert await _run(ai_tasks.sweep_practice_jobs) == 1
    assert dispatched == [job["job_id"]]


# ── bank fill ────────────────────────────────────────────────────────────────────────────────


class StubPipeline:
    def __init__(self) -> None:
        self.sources: list[Any] = []
        self.closed = False

    async def run(self, sources: list[Any], **kwargs: Any) -> Any:
        self.sources = list(sources)
        self.kwargs = kwargs
        return type("R", (), {"items": sources, "accepted": []})()

    async def aclose(self) -> None:
        self.closed = True


async def _topic_id(sessions: Sessions) -> uuid.UUID:
    async with sessions() as session:
        value = await session.scalar(select(Topic.id).where(Topic.slug == "mauryan-empire"))
    assert value is not None
    return value


async def _exam_id(sessions: Sessions) -> uuid.UUID:
    async with sessions() as session:
        from app.modules.catalog.models import Exam

        value = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
    assert value is not None
    return value


async def test_bank_fill_uses_published_pyqs_as_sources_and_closes_the_pipeline(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await import_paper(client, staff, session_factory, count=6)
    policies = PolicyService(session_factory)
    await policies.publish_version(None, exam_id=None, values=PolicyValues(bank_fill_enabled=True))
    stub = StubPipeline()

    async def build(_policy: EffectivePolicy) -> Any:
        return stub

    result = await run_bank_fill(
        session_factory,
        policies,
        build,
        exam_id=await _exam_id(session_factory),
        topic_id=await _topic_id(session_factory),
        count=2,
    )
    assert result is not None
    assert 1 <= len(stub.sources) <= 2
    assert all(s.source_type == "PYQ" and s.topic == "Mauryan Empire" for s in stub.sources)
    assert stub.closed
    assert stub.kwargs["mode"].value == "bank_fill"
    assert PipelineOptions().persist  # generation output is persisted, in review


async def test_bank_fill_does_nothing_when_disabled_or_without_sources(
    session_factory: Sessions,
) -> None:
    policies = PolicyService(session_factory)
    stub = StubPipeline()

    async def build(_policy: EffectivePolicy) -> Any:
        return stub

    exam, topic = await _exam_id(session_factory), await _topic_id(session_factory)
    off = await run_bank_fill(
        session_factory, policies, build, exam_id=exam, topic_id=topic, count=2
    )
    assert off is None
    await policies.publish_version(None, exam_id=None, values=PolicyValues(bank_fill_enabled=True))
    empty = await run_bank_fill(
        session_factory, policies, build, exam_id=exam, topic_id=topic, count=2
    )
    assert empty is None
    assert stub.sources == []
    async with session_factory() as session:  # nothing was created
        assert await session.scalar(select(func.count()).select_from(Question)) == 0
