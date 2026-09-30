"""AI worker tasks: keep `question_embeddings` in step with the question bank.

`ai.handle_questions_changed` reacts to outbox events; `ai.sweep_embeddings` (beat) is the safety
net for changes that emitted no event. Both call the same idempotent indexer, so duplicates and
races only cost a hash comparison.
"""

import uuid

from app.core.logging import get_logger
from app.core.redis import create_redis
from app.modules.ai.runtime import AiRuntime, build_ai_runtime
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
