"""Question import tasks. A job's own lease (not Celery) guarantees one runner at a time, so
duplicate deliveries and sweeper re-queues are harmless."""

import uuid

from app.core.logging import get_logger
from app.modules.questions.imports import RunSettings, run_import_job, stale_job_ids
from app.platform.outbox import load_event
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async

log = get_logger(__name__)

_RETRY = {
    "ignore_result": True,
    "autoretry_for": (Exception,),
    "retry_backoff": True,
    "retry_backoff_max": 300,
    "max_retries": 5,
}


def _run_settings(resources: WorkerResources) -> RunSettings:
    settings = resources.settings
    return RunSettings(
        batch_size=settings.QUESTION_IMPORT_BATCH_SIZE,
        lease_seconds=settings.QUESTION_IMPORT_LEASE_SECONDS,
        time_budget_seconds=settings.QUESTION_IMPORT_TIME_BUDGET_SECONDS,
    )


def _process(job_id: uuid.UUID) -> str:
    async def job(resources: WorkerResources) -> str:
        return await run_import_job(resources.session_factory, job_id, _run_settings(resources))

    outcome = run_async(job)
    if outcome == "partial":  # time budget used up: continue in a fresh task
        process_import.apply_async(args=[str(job_id)])
    return outcome


@celery_app.task(name="questions.handle_import_requested", **_RETRY)
def handle_import_requested(event_id: str) -> str:
    async def job_id_of(resources: WorkerResources) -> uuid.UUID | None:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        return uuid.UUID(str(event.payload["job_id"])) if event is not None else None

    job_id = run_async(job_id_of)
    if job_id is None:
        log.warning("questions.import_event_missing", event_id=event_id)
        return "skipped"
    return _process(job_id)


@celery_app.task(name="questions.process_import", **_RETRY)
def process_import(job_id: str) -> str:
    return _process(uuid.UUID(job_id))


@celery_app.task(name="questions.sweep_imports", ignore_result=True)
def sweep_imports() -> int:
    """Re-queue imports whose message was lost or whose worker died mid-run."""

    async def job(resources: WorkerResources) -> list[uuid.UUID]:
        return await stale_job_ids(resources.session_factory)

    stale = run_async(job)
    for job_id in stale:
        process_import.apply_async(args=[str(job_id)])
    if stale:
        log.info("questions.imports_requeued", count=len(stale))
    return len(stale)
