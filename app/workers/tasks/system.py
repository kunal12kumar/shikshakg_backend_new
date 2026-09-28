import uuid

from app.workers.celery_app import celery_app
from app.workers.handlers.system import handle_ping
from app.workers.runner import WorkerResources, run_async


@celery_app.task(
    name="system.handle_ping",
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=5,
)
def handle_ping_task(event_id: str) -> bool:
    async def job(resources: WorkerResources) -> bool:
        return await handle_ping(resources.session_factory, uuid.UUID(event_id))

    return run_async(job)
