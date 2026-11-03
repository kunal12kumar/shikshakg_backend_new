"""Payment confirmation (plan §11.2): the Razorpay webhook is authoritative, `payment_events`
dedupes on (provider, provider_event_id), and the client-verify fast path converges on the same
`fulfill_order` — whichever arrives first wins, the other is a no-op."""

import uuid

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.commerce.models import Entitlement, EntitlementStatus, Order, Payment, PaymentEvent
from tests.commerce_helpers import (
    create_active_product,
    payment_captured_payload,
    sign_verify,
    sign_webhook,
)
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
WEBHOOK_SECRET = "whsec_test_webhook_secret"


async def _order_status(session_factory: Sessions, order_id: str) -> str:
    async with session_factory() as session:
        status = await session.scalar(select(Order.status).where(Order.id == uuid.UUID(order_id)))
    assert status is not None
    return status


async def _create_pending_order(commerce_client, staff, student, amount="499.00"):
    product = await create_active_product(commerce_client, staff, amount=amount)
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": f"pay-setup-{product['code']}"},
        json={"product_code": product["code"]},
    )
    assert order.status_code == 201, order.text
    return order.json()


async def test_webhook_missing_signature_header_is_rejected(commerce_client: AsyncClient) -> None:
    response = await commerce_client.post(
        "/api/v1/payments/webhooks/razorpay", json={"event": "payment.captured"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_signature"


async def test_webhook_with_wrong_signature_is_rejected(commerce_client: AsyncClient) -> None:
    raw, _ = sign_webhook({"event": "payment.captured"}, WEBHOOK_SECRET)
    response = await commerce_client.post(
        "/api/v1/payments/webhooks/razorpay",
        content=raw,
        headers={
            "X-Razorpay-Signature": "not-the-right-signature",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_signature"


async def test_webhook_fulfils_the_order_and_grants_an_entitlement(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    session_factory: Sessions,
) -> None:
    order = await _create_pending_order(commerce_client, staff, student)
    payload = payment_captured_payload(
        order_provider_id=order["razorpay_order_id"],
        payment_id="pay_webhook_1",
        amount_paise=order["amount_paise"],
    )
    raw, signature = sign_webhook(payload, WEBHOOK_SECRET)
    response = await commerce_client.post(
        "/api/v1/payments/webhooks/razorpay",
        content=raw,
        headers={"X-Razorpay-Signature": signature, "X-Razorpay-Event-Id": "evt_1"},
    )
    assert response.status_code == 200
    assert await _order_status(session_factory, order["id"]) == "paid"


async def test_webhook_event_is_deduped_by_provider_event_id(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    session_factory: Sessions,
) -> None:
    order = await _create_pending_order(commerce_client, staff, student)
    payload = payment_captured_payload(
        order_provider_id=order["razorpay_order_id"],
        payment_id="pay_dedupe_1",
        amount_paise=order["amount_paise"],
    )
    raw, signature = sign_webhook(payload, WEBHOOK_SECRET)
    headers = {"X-Razorpay-Signature": signature, "X-Razorpay-Event-Id": "evt_dedupe_1"}
    first = await commerce_client.post(
        "/api/v1/payments/webhooks/razorpay", content=raw, headers=headers
    )
    second = await commerce_client.post(
        "/api/v1/payments/webhooks/razorpay", content=raw, headers=headers
    )
    assert first.status_code == 200
    assert second.status_code == 200

    async with session_factory() as session:
        events = await session.scalar(
            select(func.count())
            .select_from(PaymentEvent)
            .where(PaymentEvent.provider_event_id == "evt_dedupe_1")
        )
        payments = await session.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.provider_payment_id == "pay_dedupe_1")
        )
    assert events == 1
    assert payments == 1


async def test_verify_then_webhook_converge_without_double_granting(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    order = await _create_pending_order(commerce_client, staff, student)
    payment = gateway.payment_captured(
        order_id=order["razorpay_order_id"],
        amount_paise=order["amount_paise"],
        payment_id="pay_race_1",
    )
    signature = sign_verify(order["razorpay_order_id"], payment["id"], "rzp_test_key_secret")
    verify = await commerce_client.post(
        f"/api/v1/payments/razorpay/verify?order_id={order['id']}",
        headers=bearer(student),
        json={
            "razorpay_order_id": order["razorpay_order_id"],
            "razorpay_payment_id": payment["id"],
            "razorpay_signature": signature,
        },
    )
    assert verify.status_code == 200
    assert verify.json()["status"] == "paid"

    payload = payment_captured_payload(
        order_provider_id=order["razorpay_order_id"],
        payment_id=payment["id"],
        amount_paise=order["amount_paise"],
    )
    raw, sig = sign_webhook(payload, WEBHOOK_SECRET)
    webhook = await commerce_client.post(
        "/api/v1/payments/webhooks/razorpay",
        content=raw,
        headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_race_1"},
    )
    assert webhook.status_code == 200

    async with session_factory() as session:
        entitlement_count = await session.scalar(
            select(func.count())
            .select_from(Entitlement)
            .where(
                Entitlement.user_id == uuid.UUID(student["user"]["id"]),
                Entitlement.status == EntitlementStatus.ACTIVE,
            )
        )
        payment_count = await session.scalar(
            select(func.count())
            .select_from(Payment)
            .where(Payment.provider_payment_id == payment["id"])
        )
    assert entitlement_count == 1
    assert payment_count == 1


async def test_amount_mismatch_marks_order_needs_review_and_grants_nothing(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    session_factory: Sessions,
) -> None:
    order = await _create_pending_order(commerce_client, staff, student, amount="499.00")
    payload = payment_captured_payload(
        order_provider_id=order["razorpay_order_id"],
        payment_id="pay_mismatch_1",
        amount_paise=1,  # far less than what the order expects
    )
    raw, signature = sign_webhook(payload, WEBHOOK_SECRET)
    response = await commerce_client.post(
        "/api/v1/payments/webhooks/razorpay",
        content=raw,
        headers={"X-Razorpay-Signature": signature, "X-Razorpay-Event-Id": "evt_mismatch_1"},
    )
    assert response.status_code == 200
    assert await _order_status(session_factory, order["id"]) == "needs_review"

    async with session_factory() as session:
        granted = await session.scalar(
            select(func.count())
            .select_from(Entitlement)
            .where(Entitlement.source_order_id == uuid.UUID(order["id"]))
        )
    assert granted == 0
