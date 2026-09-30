"""PDF extraction tasks (ingest queue). The document's own lease (not Celery) guarantees one
runner at a time, so duplicate deliveries and sweeper re-queues are harmless."""

import uuid

from app.core.config import Settings
from app.core.logging import get_logger
from app.modules.pdf_extraction.assist import BedrockAssistant
from app.modules.pdf_extraction.ocr import TesseractOcr
from app.modules.pdf_extraction.pipeline import (
    PipelineDeps,
    PipelineSettings,
    run_document,
    stale_document_ids,
)
from app.platform.llm.bedrock import BedrockClient
from app.platform.outbox import load_event
from app.platform.storage import LocalObjectStorage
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


def build_deps(resources: WorkerResources) -> PipelineDeps:
    settings: Settings = resources.settings
    assistant = None
    if settings.PDF_ASSIST_ENABLED:
        assistant = BedrockAssistant(
            BedrockClient(settings),
            fusion_model=settings.LLM_MODEL_EXTRACT,
            review_model=settings.LLM_MODEL_VALIDATE,
        )
    return PipelineDeps(
        session_factory=resources.session_factory,
        storage=LocalObjectStorage(settings.STORAGE_LOCAL_ROOT),
        ocr=TesseractOcr(languages=settings.PDF_OCR_LANGUAGES),
        assistant=assistant,
        settings=PipelineSettings(time_budget_seconds=settings.PDF_TIME_BUDGET_SECONDS),
    )


def _process(document_id: uuid.UUID) -> str:
    async def job(resources: WorkerResources) -> str:
        return await run_document(build_deps(resources), document_id)

    outcome = run_async(job)
    if outcome == "partial":  # time budget used up: continue in a fresh task
        process_document.apply_async(args=[str(document_id)])
    return outcome


@celery_app.task(name="pdf.handle_document_uploaded", **_RETRY)
def handle_document_uploaded(event_id: str) -> str:
    async def document_id_of(resources: WorkerResources) -> uuid.UUID | None:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        return uuid.UUID(str(event.payload["document_id"])) if event is not None else None

    document_id = run_async(document_id_of)
    if document_id is None:
        log.warning("pdf.upload_event_missing", event_id=event_id)
        return "skipped"
    return _process(document_id)


@celery_app.task(name="pdf.process_document", **_RETRY)
def process_document(document_id: str) -> str:
    return _process(uuid.UUID(document_id))


@celery_app.task(name="pdf.sweep_documents", ignore_result=True)
def sweep_documents() -> int:
    """Re-queue documents whose message was lost or whose worker died mid-run."""

    async def job(resources: WorkerResources) -> list[uuid.UUID]:
        return await stale_document_ids(resources.session_factory)

    stale = run_async(job)
    for document_id in stale:
        process_document.apply_async(args=[str(document_id)])
    if stale:
        log.info("pdf.documents_requeued", count=len(stale))
    return len(stale)
