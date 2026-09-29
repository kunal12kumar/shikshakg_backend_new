import uuid

from app.modules.identity.emails import deliver_account_email
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async

_RETRY = {
    "ignore_result": True,
    # TransientEmailError (provider throttling / 5xx / network) and DB hiccups retry with backoff.
    "autoretry_for": (Exception,),
    "retry_backoff": True,
    "retry_backoff_max": 600,
    "max_retries": 8,
}


@celery_app.task(name="identity.send_verification_email", **_RETRY)
def send_verification_email(event_id: str) -> str:
    async def job(resources: WorkerResources) -> str:
        return await deliver_account_email(
            resources.session_factory,
            resources.email_sender,
            resources.settings,
            uuid.UUID(event_id),
            "verification",
        )

    return run_async(job)


@celery_app.task(name="identity.send_password_reset_email", **_RETRY)
def send_password_reset_email(event_id: str) -> str:
    async def job(resources: WorkerResources) -> str:
        return await deliver_account_email(
            resources.session_factory,
            resources.email_sender,
            resources.settings,
            uuid.UUID(event_id),
            "password_reset",
        )

    return run_async(job)
