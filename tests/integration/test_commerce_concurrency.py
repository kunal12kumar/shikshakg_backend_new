"""Commerce concurrency tests (plan §15 item 4, exit criteria #4-#8, #18): 20-way races against
the real database, each asserting the resulting invariant rather than just "no exception"."""

import asyncio
import uuid
from datetime import timedelta

from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.commerce.fulfillment import PaymentFact, fulfill_order
from app.modules.commerce.models import (
    Entitlement,
    EntitlementStatus,
    Order,
    OrderStatus,
    Payment,
    PaymentEvent,
)
from app.modules.commerce.reconcile import reconcile_one
from app.modules.commerce.schemas import OrderCreateIn
from app.modules.commerce.service import CommerceService
from app.modules.commerce.webhook import handle_razorpay_webhook
from app.modules.identity.models import User
from tests.commerce_helpers import (
    create_active_product,
    payment_captured_payload,
    sign_verify,
    sign_webhook,
)
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
WEBHOOK_SECRET = "whsec_test_webhook_secret"


async def test_20_concurrent_order_creations_with_the_same_idempotency_key_make_one_order(
    commerce_client: AsyncClient,
    commerce_app,
    seeded: None,
    staff: dict,
    student: dict,
    session_factory: Sessions,
) -> None:
    """Goes straight through `CommerceService.create_order` (bypassing the HTTP rate limit,
    which would otherwise throttle 20 same-second requests before the invariant is even
    exercised) against the same real database the API uses."""
    product = await create_active_product(commerce_client, staff, amount="349.00")
    commerce: CommerceService = commerce_app.state.commerce
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == student["user"]["email"]))
    assert user is not None
    key = "concurrent-create-key-1"

    results = await asyncio.gather(
        *(
            commerce.create_order(user, OrderCreateIn(product_code=product["code"]), key)
            for _ in range(20)
        )
    )

    order_ids = {r.id for r in results}
    assert len(order_ids) == 1
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Order)
            .where(Order.user_id == user.id, Order.idempotency_key == key)
        )
    assert count == 1


async def test_20_concurrent_identical_webhooks_dedupe_to_one_payment_event(
    commerce_client: AsyncClient,
    commerce_app,
    seeded: None,
    staff: dict,
    student: dict,
    session_factory: Sessions,
) -> None:
    product = await create_active_product(commerce_client, staff, amount="249.00")
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "webhook-concurrency-1"},
        json={"product_code": product["code"]},
    )
    body = order.json()
    payload = payment_captured_payload(
        order_provider_id=body["razorpay_order_id"],
        payment_id="pay_concurrent_1",
        amount_paise=body["amount_paise"],
    )
    raw, signature = sign_webhook(payload, WEBHOOK_SECRET)
    session_factory_app = commerce_app.state.session_factory

    async def deliver() -> None:
        # A duplicate delivery is a silent no-op (dedupe on provider_event_id) — the handler
        # never raises for it, so nothing here needs to catch anything.
        await handle_razorpay_webhook(
            session_factory_app,
            raw_body=raw,
            signature=signature,
            secret=WEBHOOK_SECRET,
            payload=payload,
            event_id_header="evt_concurrent_1",
        )

    await asyncio.gather(*(deliver() for _ in range(20)))

    async with session_factory() as session:
        event_count = await session.scalar(
            select(func.count())
            .select_from(PaymentEvent)
            .where(PaymentEvent.provider_event_id == "evt_concurrent_1")
        )
        payment_count = await session.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.provider_payment_id == "pay_concurrent_1")
        )
        order_row = await session.get(Order, uuid.UUID(body["id"]))
    assert event_count == 1
    assert payment_count == 1
    assert order_row is not None
    assert order_row.status == OrderStatus.PAID


async def test_20_verify_and_webhook_races_grant_the_entitlement_exactly_once(
    commerce_client: AsyncClient,
    commerce_app,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    """10 concurrent calls to the verify fast path race 10 concurrent webhook deliveries for the
    *same* captured payment. `fulfill_order` is the convergence point for both; exactly one
    payment row and one active entitlement must result."""
    product = await create_active_product(commerce_client, staff, amount="599.00")
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "verify-webhook-race-1"},
        json={"product_code": product["code"]},
    )
    body = order.json()
    payment = gateway.payment_captured(
        order_id=body["razorpay_order_id"],
        amount_paise=body["amount_paise"],
        payment_id="pay_race_concurrent_1",
    )
    session_factory_app = commerce_app.state.session_factory
    fact = PaymentFact(
        provider_payment_id=payment["id"],
        provider_order_id=body["razorpay_order_id"],
        amount_paise=body["amount_paise"],
        currency="INR",
        method="upi",
        captured_at=None,
        raw=payment,
    )

    async def via_verify() -> None:
        await fulfill_order(session_factory_app, uuid.UUID(body["id"]), fact)

    payload = payment_captured_payload(
        order_provider_id=body["razorpay_order_id"],
        payment_id=payment["id"],
        amount_paise=body["amount_paise"],
    )
    raw, signature = sign_webhook(payload, WEBHOOK_SECRET)

    async def via_webhook() -> None:
        await handle_razorpay_webhook(
            session_factory_app,
            raw_body=raw,
            signature=signature,
            secret=WEBHOOK_SECRET,
            payload=payload,
            event_id_header="evt_race_concurrent_1",
        )

    tasks = [via_verify() for _ in range(10)] + [via_webhook() for _ in range(10)]
    await asyncio.gather(*tasks)

    async with session_factory() as session:
        payment_count = await session.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.provider_payment_id == payment["id"])
        )
        active_entitlements = await session.scalar(
            select(func.count())
            .select_from(Entitlement)
            .where(
                Entitlement.source_order_id == uuid.UUID(body["id"]),
                Entitlement.status == EntitlementStatus.ACTIVE,
            )
        )
        order_row = await session.get(Order, uuid.UUID(body["id"]))
    assert payment_count == 1
    assert active_entitlements == 1
    assert order_row is not None
    assert order_row.status == OrderStatus.PAID


async def test_20_concurrent_refund_process_calls_process_exactly_once(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    product = await create_active_product(commerce_client, staff, amount="799.00")
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "refund-race-1"},
        json={"product_code": product["code"]},
    )
    body = order.json()
    payment = gateway.payment_captured(
        order_id=body["razorpay_order_id"], amount_paise=body["amount_paise"]
    )
    signature = sign_verify(body["razorpay_order_id"], payment["id"], "rzp_test_key_secret")
    await commerce_client.post(
        f"/api/v1/payments/razorpay/verify?order_id={body['id']}",
        headers=bearer(student),
        json={
            "razorpay_order_id": body["razorpay_order_id"],
            "razorpay_payment_id": payment["id"],
            "razorpay_signature": signature,
        },
    )
    request = await commerce_client.post(
        f"/api/v1/orders/{body['id']}/refund-request",
        headers=bearer(student),
        json={"reason": "race test"},
    )
    refund_id = request.json()["id"]

    async def process() -> int:
        response = await commerce_client.post(
            f"/api/v1/admin/refunds/{refund_id}/process", headers=bearer(staff), json={}
        )
        return response.status_code

    statuses = await asyncio.gather(*(process() for _ in range(20)))
    assert statuses.count(200) == 1
    assert all(code in (200, 409) for code in statuses)

    async with session_factory() as session:
        refund_calls = len(gateway.create_refund_calls)
        active_entitlements = await session.scalar(
            select(func.count())
            .select_from(Entitlement)
            .where(
                Entitlement.source_order_id == uuid.UUID(body["id"]),
                Entitlement.status == EntitlementStatus.ACTIVE,
            )
        )
    assert refund_calls == 1
    assert active_entitlements == 0


async def test_concurrent_reconcile_sweeps_never_double_fulfil_an_order(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    product = await create_active_product(commerce_client, staff, amount="429.00")
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "reconcile-race-1"},
        json={"product_code": product["code"]},
    )
    body = order.json()
    gateway.payment_captured(order_id=body["razorpay_order_id"], amount_paise=body["amount_paise"])
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Order)
            .where(Order.id == uuid.UUID(body["id"]))
            .values(created_at=utcnow() - timedelta(minutes=30))
        )

    outcomes = await asyncio.gather(
        *(reconcile_one(session_factory, gateway, uuid.UUID(body["id"])) for _ in range(20))
    )
    assert outcomes.count("fulfilled") >= 1

    async with session_factory() as session:
        payment_count = await session.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.order_id == uuid.UUID(body["id"]))
        )
        order_row = await session.get(Order, uuid.UUID(body["id"]))
    assert payment_count == 1
    assert order_row is not None
    assert order_row.status == OrderStatus.PAID
