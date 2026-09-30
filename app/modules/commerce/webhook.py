"""The Razorpay webhook handler (plan §11.2, §8 #5): verify the signature over the **raw**
body, durably log the event (dedupe on `(provider, provider_event_id)`) in its own small
transaction, then handle it idempotently. `payment.captured` and `order.paid` both converge on
the same `fulfill_order` used by the client-verify fast path — whichever arrives first wins,
the other is a no-op.

Razorpay does not put a stable event id in the webhook body itself; recent API versions send
one in the `X-Razorpay-Event-Id` header, which the router passes through. When that header is
absent (older accounts, or a provider that redelivers without it), a deterministic id is
derived from the event type, the underlying payment id and its Razorpay timestamp — Razorpay
resends the *identical* payload on retry, so this still dedupes correctly.
"""

import hashlib
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.commerce.fulfillment import PaymentFact, epoch_to_datetime, fulfill_order
from app.modules.commerce.models import Order, PaymentEvent, PaymentEventProcessingStatus
from app.platform.payments import verify_webhook_signature

log = get_logger(__name__)

_FULFILLING_EVENTS = frozenset({"payment.captured", "order.paid"})
_KNOWN_EVENTS = _FULFILLING_EVENTS | {"refund.processed", "payment.failed"}


class WebhookSignatureError(Exception):
    pass


class UnknownWebhookEventError(Exception):
    def __init__(self, event_type: str) -> None:
        super().__init__(event_type)
        self.event_type = event_type


def _fallback_event_id(event_type: str, payload: dict[str, Any]) -> str:
    entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    fingerprint = (
        f"{event_type}:{entity.get('id')}:{entity.get('status')}:{payload.get('created_at')}"
    )
    return "sha256:" + hashlib.sha256(fingerprint.encode()).hexdigest()


async def _set_status(
    session_factory: async_sessionmaker[AsyncSession],
    payment_event_id: uuid.UUID,
    *,
    status: PaymentEventProcessingStatus,
    error: str | None = None,
) -> None:
    async with session_factory() as session, session.begin():
        event = await session.get_one(PaymentEvent, payment_event_id)
        event.processing_status = status
        event.error = error
        event.processed_at = utcnow()


async def handle_razorpay_webhook(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    raw_body: bytes,
    signature: str,
    secret: str,
    payload: dict[str, Any],
    event_id_header: str | None = None,
) -> None:
    if not secret or not verify_webhook_signature(
        raw_body=raw_body, signature=signature, secret=secret
    ):
        raise WebhookSignatureError
    event_type = str(payload.get("event", ""))
    provider_event_id = event_id_header or _fallback_event_id(event_type, payload)
    payment_event_id = uuid7()

    async with session_factory() as session, session.begin():
        claimed = await session.scalar(
            insert(PaymentEvent)
            .values(
                id=payment_event_id,
                provider="razorpay",
                provider_event_id=provider_event_id,
                event_type=event_type or "unknown",
                signature_valid=True,
                payload=payload,
            )
            .on_conflict_do_nothing(
                index_elements=[PaymentEvent.provider, PaymentEvent.provider_event_id]
            )
            .returning(PaymentEvent.id)
        )
        if claimed is None:
            log.info(
                "commerce.webhook_duplicate",
                event_type=event_type,
                provider_event_id=provider_event_id,
            )
            return
        payment_event_id = claimed

    if event_type not in _KNOWN_EVENTS:
        await _set_status(
            session_factory, payment_event_id, status=PaymentEventProcessingStatus.IGNORED
        )
        raise UnknownWebhookEventError(event_type)

    if event_type not in _FULFILLING_EVENTS:
        # refund.processed / payment.failed: informational for now — our own admin-initiated
        # refund flow (plan §11.4) drives refund state directly; nothing further to do here.
        await _set_status(
            session_factory, payment_event_id, status=PaymentEventProcessingStatus.IGNORED
        )
        return

    entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    if not entity or "id" not in entity:
        await _set_status(
            session_factory,
            payment_event_id,
            status=PaymentEventProcessingStatus.FAILED,
            error="no payment entity in webhook payload",
        )
        return
    order_provider_id = str(entity.get("order_id", ""))
    async with session_factory() as session:
        order_id = await session.scalar(
            select(Order.id).where(Order.provider_order_id == order_provider_id)
        )
    if order_id is None:
        await _set_status(
            session_factory,
            payment_event_id,
            status=PaymentEventProcessingStatus.FAILED,
            error=f"no order for provider_order_id={order_provider_id}",
        )
        return
    fact = PaymentFact(
        provider_payment_id=str(entity["id"]),
        provider_order_id=order_provider_id,
        amount_paise=int(entity["amount"]),
        currency=str(entity.get("currency", "INR")),
        method=entity.get("method"),
        captured_at=epoch_to_datetime(entity.get("created_at")),
        raw=entity,
    )
    outcome = await fulfill_order(session_factory, order_id, fact)
    log.info("commerce.webhook_fulfilled", order_id=str(order_id), outcome=outcome)
    await _set_status(
        session_factory, payment_event_id, status=PaymentEventProcessingStatus.PROCESSED
    )
