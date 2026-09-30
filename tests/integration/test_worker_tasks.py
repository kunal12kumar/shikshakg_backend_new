"""The real Celery task functions, run eagerly through the per-process async runner (the thin
wiring that Phase 0 only verified in Docker). Tasks run in a thread because the runner owns its
own event loop, exactly as it does inside a worker process."""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.modules.identity.models import AuthToken
from app.modules.questions.imports import stale_job_ids
from app.modules.questions.models import QuestionImportJob
from app.platform.outbox import publish_event
from app.platform.outbox.models import OutboxEvent
from app.workers import runner
from app.workers.tasks import outbox as outbox_tasks
from app.workers.tasks.identity import send_verification_email
from app.workers.tasks.questions import handle_import_requested
from app.workers.tasks.system import handle_ping_task
from tests.helpers import unique_email
from tests.question_helpers import bilingual, pyq_record, upload

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def worker_runtime(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> Iterator[None]:
    monkeypatch.setattr(runner, "get_settings", lambda: app_settings)
    monkeypatch.setattr(runner, "_loop", None)
    monkeypatch.setattr(runner, "_resources", None)
    yield
    runner._dispose_on_shutdown()


async def _run(task: object, *args: str) -> object:
    return await asyncio.to_thread(lambda: task.apply(args=list(args)).get())  # type: ignore[attr-defined]


@pytest.mark.usefixtures("worker_runtime")
async def test_verification_email_task_runs_once_per_event(
    client: AsyncClient, session_factory: Sessions
) -> None:
    await client.post(
        "/api/v1/auth/register", json={"email": unique_email(), "full_name": "Worker Test"}
    )
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.event_type == "identity.verification_email_requested"
            )
        )
    assert event_id is not None

    assert await _run(send_verification_email, str(event_id)) == "sent"
    assert await _run(send_verification_email, str(event_id)) == "duplicate"  # redelivery
    async with session_factory() as session:
        tokens = await session.scalar(select(func.count()).select_from(AuthToken))
    assert tokens == 1


@pytest.mark.usefixtures("worker_runtime")
async def test_ping_task(session_factory: Sessions) -> None:
    async with session_factory() as session, session.begin():
        event_id = await publish_event(
            session, event_type="system.ping", aggregate_type="system", aggregate_id="t"
        )
    assert await _run(handle_ping_task, str(event_id)) is True
    assert await _run(handle_ping_task, str(event_id)) is False


@pytest.mark.usefixtures("worker_runtime")
async def test_relay_and_purge_tasks(
    monkeypatch: pytest.MonkeyPatch, session_factory: Sessions
) -> None:
    dispatched: list[str] = []
    # Record instead of publishing, so the test never touches the dev stack's broker.
    monkeypatch.setattr(
        outbox_tasks, "_dispatch_to_celery", lambda route, event_id: dispatched.append(route.task)
    )
    async with session_factory() as session, session.begin():
        await publish_event(
            session, event_type="system.ping", aggregate_type="system", aggregate_id="r"
        )
    stats = await _run(outbox_tasks.relay_outbox)
    assert stats == {"claimed": 1, "dispatched": 1, "retried": 0, "failed": 0}
    assert dispatched == ["system.handle_ping"]
    assert await _run(outbox_tasks.purge_outbox) == {"events": 0, "receipts": 0}


@pytest.mark.usefixtures("worker_runtime", "seeded")
async def test_import_event_is_processed_by_the_ingest_task(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    created = await upload(client, staff, bilingual(range(1, 3)))
    assert created.status_code == 202
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "questions.import_requested")
        )
    assert event_id is not None
    assert await _run(handle_import_requested, str(event_id)) == "completed"
    assert await _run(handle_import_requested, str(event_id)) == "skipped"  # redelivery
    async with session_factory() as session:
        job = await session.get_one(QuestionImportJob, uuid.UUID(created.json()["id"]))
    assert (job.status, job.created_count, job.updated_count) == ("completed", 2, 2)


@pytest.mark.usefixtures("seeded")
async def test_the_sweeper_finds_abandoned_imports_only(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    ids = [
        uuid.UUID((await upload(client, staff, [pyq_record(n)])).json()["id"]) for n in (1, 2, 3, 4)
    ]
    fresh, lost_message, dead_worker, finished = ids
    async with session_factory() as session, session.begin():
        await session.execute(
            update(QuestionImportJob)
            .where(QuestionImportJob.id == lost_message)
            .values(created_at=func.now() - text("interval '10 minutes'"))
        )
        await session.execute(
            update(QuestionImportJob)
            .where(QuestionImportJob.id == dead_worker)
            .values(status="processing", locked_until=func.now() - text("interval '1 minute'"))
        )
        await session.execute(
            update(QuestionImportJob)
            .where(QuestionImportJob.id.in_([finished, fresh]))
            .values(created_at=func.now() - text("interval '10 minutes'"))
        )
        await session.execute(
            update(QuestionImportJob)
            .where(QuestionImportJob.id == finished)
            .values(status="completed")
        )
    stale = await stale_job_ids(session_factory)
    assert set(stale) == {lost_message, dead_worker, fresh}


@pytest.mark.usefixtures("worker_runtime", "seeded")
async def test_pdf_upload_event_is_processed_by_the_ingest_task(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    staff: dict[str, Any],
    session_factory: Sessions,
    app_settings: Settings,
) -> None:
    from app.modules.pdf_extraction.models import PdfDocument
    from app.modules.pdf_extraction.pipeline import PipelineDeps
    from app.platform.storage import LocalObjectStorage
    from app.workers.tasks import pdf as pdf_tasks
    from tests.pdf_helpers import EmptyOcr, make_pdf, question_lines

    # Real task wiring, fake OCR (Tesseract isn't installed on every developer machine).
    monkeypatch.setattr(
        pdf_tasks,
        "build_deps",
        lambda resources: PipelineDeps(
            session_factory=resources.session_factory,
            storage=LocalObjectStorage(app_settings.STORAGE_LOCAL_ROOT),
            ocr=EmptyOcr(),
        ),
    )
    lines, _ = question_lines(
        1, 40, 80, "Who built Sanchi?", ["a", "b", "c", "d"], "(BSSC Auditor Exam, 07.10.2012)"
    )
    created = await client.post(
        "/api/v1/admin/pdf-documents",
        content=make_pdf([lines]),
        params={"subject": "history"},
        headers={
            "Authorization": f"Bearer {staff['access_token']}",
            "Content-Type": "application/pdf",
        },
    )
    assert created.status_code == 202, created.text
    async with session_factory() as session:
        event_id = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.event_type == "pdf.document_uploaded")
        )
    assert await _run(pdf_tasks.handle_document_uploaded, str(event_id)) == "completed"
    assert await _run(pdf_tasks.handle_document_uploaded, str(event_id)) == "skipped"  # redelivery
    async with session_factory() as session:
        doc = await session.get_one(PdfDocument, uuid.UUID(created.json()["id"]))
    assert doc.status == "extracted"
