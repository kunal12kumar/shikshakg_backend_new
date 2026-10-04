"""AI worker tasks: keep `question_embeddings` in step with the question bank.

`ai.handle_questions_changed` reacts to outbox events; `ai.sweep_embeddings` (beat) is the safety
net for changes that emitted no event. Both call the same idempotent indexer, so duplicates and
races only cost a hash comparison.
"""

import uuid
from decimal import Decimal

from redis.asyncio import Redis

from app.core.logging import get_logger
from app.core.redis import create_redis
from app.modules.ai.bank_fill import run_bank_fill
from app.modules.ai.pipeline import GenerationPipeline
from app.modules.ai.policy import EffectivePolicy, PolicyService
from app.modules.ai.fromsource import SourceLimits, run_source_job, stale_source_job_ids
from app.modules.ai.practice import run_practice_job, stale_practice_job_ids
from app.modules.ai.sourcequiz import SourceQuizGenerator
from app.platform.llm.bedrock import BedrockClient
from app.platform.llm.semaphore import DistributedSemaphore
from app.platform.storage import LocalObjectStorage
from app.modules.ai.quota import QuotaService
from app.modules.ai.runtime import AiRuntime, build_ai_runtime, build_generation_pipeline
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

_runtime: tuple[WorkerResources, AiRuntime] | None = None


def _ai(resources: WorkerResources) -> AiRuntime:
    """One runtime per worker process (and per resources object, which tests replace)."""
    global _runtime
    if _runtime is None or _runtime[0] is not resources:
        redis = create_redis(resources.settings.REDIS_URL.get_secret_value())
        _runtime = (
            resources,
            build_ai_runtime(resources.settings, resources.session_factory, redis),
        )
    return _runtime[1]


@celery_app.task(name="ai.handle_questions_changed", **_RETRY)
def handle_questions_changed(event_id: str) -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        if event is None:
            log.warning("ai.questions_changed_event_missing", event_id=event_id)
            return {"seen": 0, "embedded": 0, "failed": 0}
        ids = [uuid.UUID(str(i)) for i in event.payload.get("question_ids", [])]
        report = await _ai(resources).indexer.index_questions(ids)
        if report.failed:  # raise so Celery retries with backoff; unchanged rows are free
            raise RuntimeError(f"{len(report.failed)} translations failed to embed")
        return {"seen": report.questions_seen, "embedded": report.embedded, "failed": 0}

    return run_async(job)


@celery_app.task(name="ai.sweep_embeddings", ignore_result=True)
def sweep_embeddings() -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        indexer = _ai(resources).indexer
        ids = await indexer.find_stale(limit=resources.settings.EMBEDDING_SWEEP_BATCH)
        report = await indexer.index_questions(ids)
        return {"stale": len(ids), "embedded": report.embedded, "failed": len(report.failed)}

    result = run_async(job)
    if result["stale"]:
        log.info("ai.embedding_sweep", **result)
    return result


def _practice(run_id: uuid.UUID) -> str:
    async def job(res: WorkerResources) -> str:
        settings = res.settings
        return await run_practice_job(
            res.session_factory,
            run_id,
            policies=PolicyService(res.session_factory),
            quota=QuotaService(),
            seconds_per_question=settings.PRACTICE_SECONDS_PER_QUESTION,
            correct_marks=Decimal(str(settings.PRACTICE_CORRECT_MARKS)),
            negative_marks=Decimal(str(settings.PRACTICE_NEGATIVE_MARKS)),
        )

    return run_async(job)


def _source(run_id: uuid.UUID) -> str:
    async def job(res: WorkerResources) -> str:
        settings = res.settings
        runtime = _ai(res)
        generator = SourceQuizGenerator(
            BedrockClient(settings),
            model_id=settings.LLM_MODEL_GENERATE,
            semaphore=(
                DistributedSemaphore(
                    runtime.redis, name="bedrock", limit=settings.BEDROCK_MAX_CONCURRENCY
                )
                if runtime.redis is not None
                else None
            ),
        )
        return await run_source_job(
            res.session_factory,
            run_id,
            policies=PolicyService(res.session_factory),
            quota=QuotaService(),
            storage=LocalObjectStorage(settings.STORAGE_LOCAL_ROOT),
            generator=generator,
            limits=SourceLimits(
                pdf_max_bytes=settings.SOURCE_PDF_MAX_BYTES,
                pdf_max_pages=settings.SOURCE_PDF_MAX_PAGES,
                text_min_chars=settings.SOURCE_TEXT_MIN_CHARS,
                text_max_chars=settings.SOURCE_TEXT_MAX_CHARS,
            ),
            seconds_per_question=settings.PRACTICE_SECONDS_PER_QUESTION,
            correct_marks=Decimal(str(settings.PRACTICE_CORRECT_MARKS)),
            negative_marks=Decimal(str(settings.PRACTICE_NEGATIVE_MARKS)),
        )

    return run_async(job)


@celery_app.task(name="ai.handle_source_requested", **_RETRY)
def handle_source_requested(event_id: str) -> str:
    async def run_id_of(resources: WorkerResources) -> uuid.UUID | None:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        return uuid.UUID(str(event.payload["run_id"])) if event is not None else None

    run_id = run_async(run_id_of)
    if run_id is None:
        log.warning("ai.source_event_missing", event_id=event_id)
        return "skipped"
    return _source(run_id)


@celery_app.task(name="ai.process_source_job", **_RETRY)
def process_source_job(run_id: str) -> str:
    return _source(uuid.UUID(run_id))


@celery_app.task(name="ai.handle_practice_requested", **_RETRY)
def handle_practice_requested(event_id: str) -> str:
    async def run_id_of(resources: WorkerResources) -> uuid.UUID | None:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        return uuid.UUID(str(event.payload["run_id"])) if event is not None else None

    run_id = run_async(run_id_of)
    if run_id is None:
        log.warning("ai.practice_event_missing", event_id=event_id)
        return "skipped"
    return _practice(run_id)


@celery_app.task(name="ai.process_practice_job", **_RETRY)
def process_practice_job(run_id: str) -> str:
    return _practice(uuid.UUID(run_id))


@celery_app.task(name="ai.sweep_practice_jobs", ignore_result=True)
def sweep_practice_jobs() -> int:
    """Re-dispatch practice jobs whose message was lost or whose worker died mid-run."""

    async def job(resources: WorkerResources) -> list[uuid.UUID]:
        return await stale_practice_job_ids(resources.session_factory)

    stale = run_async(job)
    for run_id in stale:
        process_practice_job.apply_async(args=[str(run_id)])
    if stale:
        log.info("ai.practice_jobs_requeued", count=len(stale))

    async def source_job(resources: WorkerResources) -> list[uuid.UUID]:
        return await stale_source_job_ids(resources.session_factory)

    stale_sources = run_async(source_job)
    for run_id in stale_sources:
        process_source_job.apply_async(args=[str(run_id)])
    if stale_sources:
        log.info("ai.source_jobs_requeued", count=len(stale_sources))
    return len(stale) + len(stale_sources)


@celery_app.task(name="ai.handle_bank_fill_requested", **_RETRY)
def handle_bank_fill_requested(event_id: str) -> dict[str, int]:
    """Generate into the review queue. Re-checks the policy switch: it may have been turned
    off between the request and now."""

    async def job(resources: WorkerResources) -> dict[str, int]:
        async with resources.session_factory() as session:
            event = await load_event(session, uuid.UUID(event_id))
        if event is None:
            return {"accepted": 0, "sources": 0}
        runtime = _ai(resources)

        def _redis_of(rt: AiRuntime) -> Redis:
            assert rt.redis is not None  # noqa: S101 - built by build_ai_runtime
            return rt.redis

        async def build(policy: EffectivePolicy) -> GenerationPipeline:
            return build_generation_pipeline(
                resources.settings,
                resources.session_factory,
                _redis_of(runtime),
                runtime,
                policy,
            )

        result = await run_bank_fill(
            resources.session_factory,
            PolicyService(resources.session_factory),
            build,
            exam_id=uuid.UUID(event.payload["exam_id"]),
            topic_id=uuid.UUID(event.payload["topic_id"]),
            count=int(event.payload["count"]),
        )
        if result is None:
            return {"accepted": 0, "sources": 0}
        return {"accepted": len(result.accepted), "sources": len(result.items)}

    return run_async(job)
