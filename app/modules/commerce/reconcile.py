"""The reconciliation sweep (plan §11.2, beat every 10 minutes): orders stuck in
`pending_payment` older than a few minutes are checked against Razorpay directly and fulfilled
or expired. This recovers a missed webhook and a client that never called `/verify` (a closed
tab, a crashed browser, a network drop right after paying)."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.commerce.fulfillment import PaymentFact, epoch_to_datetime, fulfill_order
from app.modules.commerce.models import Order, OrderStatus
from app.platform.payments import PaymentGateway, PaymentGatewayError

log = get_logger(__name__)

ReconcileOutcome = Literal["fulfilled", "expired", "still_pending", "gateway_error"]


async def reconcile_one(
    session_factory: async_sessionmaker[AsyncSession], gateway: PaymentGateway, order_id: uuid.UUID
) -> ReconcileOutcome:
    async with session_factory() as session:
        order = await session.get(Order, order_id)
    if order is None or order.status != OrderStatus.PENDING_PAYMENT or not order.provider_order_id:
        return "still_pending"
    try:
        payments = await gateway_fetch(gateway, order.provider_order_id)
    except PaymentGatewayError:
        log.warning("commerce.reconcile_gateway_error", order_id=str(order_id))
        return "gateway_error"
    captured = next((p for p in payments if p.get("status") == "captured"), None)
    if captured is not None:
        fact = PaymentFact(
            provider_payment_id=str(captured["id"]),
            provider_order_id=order.provider_order_id,
            amount_paise=int(captured["amount"]),
            currency=str(captured.get("currency", "INR")),
            method=captured.get("method"),
            captured_at=epoch_to_datetime(captured.get("created_at")),
            raw=captured,
        )
        await fulfill_order(session_factory, order_id, fact)
        return "fulfilled"
    # No captured payment after the pending-order grace period: give up on it.
    if order.expires_at is not None and utcnow() > order.expires_at:
        async with session_factory() as session, session.begin():
            await session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == OrderStatus.PENDING_PAYMENT)
                .values(status=OrderStatus.EXPIRED)
            )
        return "expired"
    return "still_pending"


async def gateway_fetch(gateway: PaymentGateway, provider_order_id: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = await asyncio.to_thread(
        gateway.fetch_order_payments, provider_order_id
    )
    return result


async def reconcile_pending_orders(
    session_factory: async_sessionmaker[AsyncSession],
    gateway: PaymentGateway,
    *,
    min_age_minutes: int,
    limit: int = 100,
) -> dict[str, int]:
    cutoff = utcnow() - timedelta(minutes=min_age_minutes)
    async with session_factory() as session:
        order_ids = list(
            await session.scalars(
                select(Order.id)
                .where(Order.status == OrderStatus.PENDING_PAYMENT, Order.created_at < cutoff)
                .order_by(Order.created_at)
                .limit(limit)
            )
        )
    counts: dict[str, int] = {}
    for order_id in order_ids:
        outcome = await reconcile_one(session_factory, gateway, order_id)
        counts[outcome] = counts.get(outcome, 0) + 1
    if order_ids:
        log.info("commerce.reconcile_swept", count=len(order_ids), **counts)
    return counts
