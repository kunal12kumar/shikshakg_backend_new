"""Reconciliation sweep (plan §11.2, beat every 10 minutes): stale `pending_payment` orders are
checked directly against Razorpay and fulfilled or expired, recovering a missed webhook."""

import uuid
from datetime import timedelta

from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.commerce.models import Order, OrderStatus
from app.modules.commerce.reconcile import reconcile_one, reconcile_pending_orders
from tests.commerce_helpers import create_active_product
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]


async def _age_order(session_factory: Sessions, order_id: str, minutes: int) -> None:
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Order)
            .where(Order.id == uuid.UUID(order_id))
            .values(created_at=utcnow() - timedelta(minutes=minutes))
        )


async def test_reconcile_fulfils_an_order_missing_its_webhook(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    product = await create_active_product(commerce_client, staff, amount="299.00")
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "reconcile-1"},
        json={"product_code": product["code"]},
    )
    body = order.json()
    gateway.payment_captured(order_id=body["razorpay_order_id"], amount_paise=body["amount_paise"])
    await _age_order(session_factory, body["id"], minutes=30)

    outcome = await reconcile_one(session_factory, gateway, uuid.UUID(body["id"]))
    assert outcome == "fulfilled"

    async with session_factory() as session:
        status = await session.scalar(select(Order.status).where(Order.id == uuid.UUID(body["id"])))
    assert status == OrderStatus.PAID


async def test_reconcile_expires_an_order_with_no_payment_past_ttl(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    product = await create_active_product(commerce_client, staff, amount="149.00")
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "reconcile-expire-1"},
        json={"product_code": product["code"]},
    )
    body = order.json()
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Order)
            .where(Order.id == uuid.UUID(body["id"]))
            .values(expires_at=utcnow() - timedelta(minutes=1))
        )
    await _age_order(session_factory, body["id"], minutes=30)

    outcome = await reconcile_one(session_factory, gateway, uuid.UUID(body["id"]))
    assert outcome == "expired"
    async with session_factory() as session:
        status = await session.scalar(select(Order.status).where(Order.id == uuid.UUID(body["id"])))
    assert status == OrderStatus.EXPIRED


async def test_reconcile_sweep_only_touches_orders_past_the_grace_period(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    product = await create_active_product(commerce_client, staff, amount="199.00")
    fresh = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "reconcile-fresh-1"},
        json={"product_code": product["code"]},
    )
    fresh_body = fresh.json()

    stale = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "reconcile-stale-1"},
        json={"product_code": product["code"]},
    )
    # A second order for the same already-pending product is refused by create_order's
    # already_owned rule only once paid, so use a distinct product to keep this order valid.
    stale_body = stale.json()
    assert stale_body["id"] != fresh_body["id"]
    gateway.payment_captured(
        order_id=stale_body["razorpay_order_id"], amount_paise=stale_body["amount_paise"]
    )
    await _age_order(session_factory, stale_body["id"], minutes=30)

    counts = await reconcile_pending_orders(session_factory, gateway, min_age_minutes=10)
    assert counts.get("fulfilled", 0) == 1

    async with session_factory() as session:
        fresh_status = await session.scalar(
            select(Order.status).where(Order.id == uuid.UUID(fresh_body["id"]))
        )
        stale_status = await session.scalar(
            select(Order.status).where(Order.id == uuid.UUID(stale_body["id"]))
        )
    assert fresh_status == OrderStatus.PENDING_PAYMENT
    assert stale_status == OrderStatus.PAID
