"""Commerce worker tasks: the order-receipt email (outbox-driven, critical queue — money
confirmations never wait behind AI jobs) and the pending-order reconciliation sweep (beat)."""

import uuid

from app.core.logging import get_logger
from app.modules.commerce.emails import deliver_order_receipt
from app.modules.commerce.reconcile import reconcile_pending_orders
from app.platform.payments import RazorpayGateway
from app.workers.celery_app import celery_app
from app.workers.runner import WorkerResources, run_async

log = get_logger(__name__)

_RETRY = {
    "ignore_result": True,
    "autoretry_for": (Exception,),
    "retry_backoff": True,
    "retry_backoff_max": 600,
    "max_retries": 8,
}


@celery_app.task(name="commerce.send_receipt_email", **_RETRY)
def send_receipt_email(event_id: str) -> str:
    async def job(resources: WorkerResources) -> str:
        return await deliver_order_receipt(
            resources.session_factory, resources.email_sender, uuid.UUID(event_id)
        )

    return run_async(job)


@celery_app.task(name="commerce.reconcile_orders", ignore_result=True)
def reconcile_orders() -> dict[str, int]:
    async def job(resources: WorkerResources) -> dict[str, int]:
        gateway = RazorpayGateway(resources.settings)
        return await reconcile_pending_orders(
            resources.session_factory,
            gateway,
            min_age_minutes=resources.settings.ORDER_RECONCILE_MIN_AGE_MINUTES,
        )

    result = run_async(job)
    if sum(result.values()):
        log.info("commerce.reconcile_tick", **result)
    return result
