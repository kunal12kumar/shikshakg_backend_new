"""`fulfill_order`: the single atomic function that turns a captured payment into entitlements
(plan §11.2, §8 #6-#7). Called from both the client-verify fast path and the authoritative
webhook — whichever arrives second is a no-op, proven by a concurrency test.

Ordering inside the transaction matters: a credited (owned) entitlement is superseded *before*
the new one is inserted, with the new row's id decided up front, so the partial unique index
`ix_entitlements_one_active_per_scope` never sees two active rows for the same scope even for
an instant.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.commerce.events import publish_entitlement_changed
from app.modules.commerce.models import (
    FULFILLABLE_ORDER_STATUSES,
    Entitlement,
    EntitlementStatus,
    GrantSource,
    Order,
    OrderItem,
    OrderStatus,
    Payment,
    PaymentStatus,
    Product,
    ProductComponent,
    ValidityType,
)
from app.modules.commerce.pricing import from_paise
from app.platform.outbox import publish_event

log = get_logger(__name__)

FulfillOutcome = Literal[
    "fulfilled", "already_fulfilled", "amount_mismatch", "credit_invalidated", "order_not_found"
]
ORDER_PAID_EVENT = "commerce.order_paid"


@dataclass(frozen=True, slots=True)
class PaymentFact:
    """What the gateway told us about a captured payment — from the verify fast path
    (`fetch_payment`) or a webhook payload. Cross-checked against the order here, never
    trusted blindly (plan §11.2: amount/currency mismatch ⇒ `needs_review`, no entitlements)."""

    provider_payment_id: str
    provider_order_id: str
    amount_paise: int
    currency: str
    method: str | None
    captured_at: datetime | None
    raw: dict[str, Any]


def epoch_to_datetime(value: Any) -> datetime | None:
    """Razorpay timestamps are Unix seconds; both the verify fast path and the webhook parse
    one into the `PaymentFact.captured_at` it hands to `fulfill_order`."""
    if isinstance(value, int | float):
        from datetime import UTC

        return datetime.fromtimestamp(value, tz=UTC)
    return None


def _expiry_for(product: Product) -> datetime | None:
    if product.validity_type == ValidityType.FIXED_DAYS:
        assert product.validity_days is not None  # noqa: S101 — enforced by the DB check
        return utcnow() + timedelta(days=product.validity_days)
    return product.valid_until


async def fulfill_order(
    session_factory: async_sessionmaker[AsyncSession], order_id: uuid.UUID, fact: PaymentFact
) -> FulfillOutcome:
    async with session_factory() as session, session.begin():
        claimed = await session.scalar(
            update(Order)
            .where(Order.id == order_id, Order.status.in_(FULFILLABLE_ORDER_STATUSES))
            .values(status=OrderStatus.PAID, paid_at=utcnow())
            .returning(Order.id)
            .execution_options(synchronize_session=False)
        )
        if claimed is None:
            existing = await session.get(Order, order_id)
            if existing is None:
                log.warning("commerce.fulfill_unknown_order", order_id=str(order_id))
                return "order_not_found"
            log.info(
                "commerce.fulfill_noop", order_id=str(order_id), current_status=existing.status
            )
            return "already_fulfilled"

        order = await session.get_one(Order, order_id)
        paid_amount = from_paise(fact.amount_paise)
        # Recorded whether or not it matches: money genuinely moved, and admins reviewing a
        # 'needs_review' order need to see exactly what Razorpay captured.
        await session.execute(
            insert(Payment)
            .values(
                id=uuid7(),
                order_id=order.id,
                provider="razorpay",
                provider_payment_id=fact.provider_payment_id,
                provider_order_id=fact.provider_order_id,
                amount=paid_amount,
                currency=fact.currency,
                status=PaymentStatus.CAPTURED,
                method=fact.method,
                raw=fact.raw,
                captured_at=fact.captured_at or utcnow(),
            )
            .on_conflict_do_update(
                index_elements=[Payment.provider, Payment.provider_payment_id],
                set_={
                    "status": PaymentStatus.CAPTURED,
                    "captured_at": fact.captured_at or utcnow(),
                    "raw": fact.raw,
                },
            )
        )
        if paid_amount != order.total_amount or fact.currency != order.currency:
            order.status = OrderStatus.NEEDS_REVIEW
            log.error(
                "commerce.amount_mismatch",
                order_id=str(order_id),
                expected=str(order.total_amount),
                expected_currency=order.currency,
                got=str(paid_amount),
                got_currency=fact.currency,
            )
            return "amount_mismatch"

        items = (
            await session.scalars(select(OrderItem).where(OrderItem.order_id == order.id))
        ).all()
        for item in items:
            if item.credited_entitlement_ids:
                still_active = set(
                    await session.scalars(
                        select(Entitlement.id).where(
                            Entitlement.id.in_(item.credited_entitlement_ids),
                            Entitlement.status == EntitlementStatus.ACTIVE,
                        )
                    )
                )
                if still_active != set(item.credited_entitlement_ids):
                    order.status = OrderStatus.NEEDS_REVIEW
                    log.error(
                        "commerce.credit_invalidated",
                        order_id=str(order_id),
                        order_item_id=str(item.id),
                    )
                    return "credit_invalidated"

            product = await session.get_one(Product, item.product_id)
            components = (
                await session.scalars(
                    select(ProductComponent).where(ProductComponent.product_id == product.id)
                )
            ).all()
            expires_at = _expiry_for(product)
            credited = {
                cid: await session.get_one(Entitlement, cid)
                for cid in item.credited_entitlement_ids
            }
            for component in components:
                new_id = uuid7()
                # Supersede a matching owned entitlement *before* inserting the replacement, so
                # the two are never both active at once against the one-active-per-scope index.
                for owned in credited.values():
                    if (
                        owned.entitlement_type == component.entitlement_type
                        and owned.course_id == component.course_id
                        and owned.test_series_id == component.test_series_id
                        and owned.status == EntitlementStatus.ACTIVE
                    ):
                        await session.execute(
                            update(Entitlement)
                            .where(
                                Entitlement.id == owned.id,
                                Entitlement.status == EntitlementStatus.ACTIVE,
                            )
                            .values(status=EntitlementStatus.SUPERSEDED, superseded_by=new_id)
                        )
                granted = await session.scalar(
                    insert(Entitlement)
                    .values(
                        id=new_id,
                        user_id=order.user_id,
                        exam_id=product.exam_id,
                        entitlement_type=component.entitlement_type,
                        course_id=component.course_id,
                        test_series_id=component.test_series_id,
                        product_id=product.id,
                        source_order_id=order.id,
                        source_order_item_id=item.id,
                        grant_source=GrantSource.PURCHASE,
                        status=EntitlementStatus.ACTIVE,
                        expires_at=expires_at,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[
                            Entitlement.source_order_item_id,
                            Entitlement.entitlement_type,
                            Entitlement.course_id,
                            Entitlement.test_series_id,
                        ],
                        index_where=Entitlement.source_order_item_id.is_not(None),
                    )
                    .returning(Entitlement.id)
                )
                if granted is None:
                    log.info(
                        "commerce.entitlement_already_granted",
                        order_item_id=str(item.id),
                        entitlement_type=component.entitlement_type,
                    )

        await publish_entitlement_changed(session, order.user_id)
        await publish_event(
            session,
            event_type=ORDER_PAID_EVENT,
            aggregate_type="order",
            aggregate_id=order.id,
            payload={"order_id": str(order.id), "user_id": str(order.user_id)},
        )
    log.info("commerce.order_fulfilled", order_id=str(order_id))
    return "fulfilled"
