"""Refund flow (plan §11.4): a student requests a refund on a paid order, an admin processes or
rejects it; a full refund revokes the entitlements it granted."""

import uuid

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.commerce.models import Entitlement, EntitlementStatus, Order, OrderStatus
from tests.commerce_helpers import create_active_product, sign_verify
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]


async def _paid_order(
    commerce_client: AsyncClient, staff: dict, student: dict, gateway, amount="499.00"
):
    product = await create_active_product(commerce_client, staff, amount=amount)
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": f"refund-setup-{product['code']}"},
        json={"product_code": product["code"]},
    )
    body = order.json()
    payment = gateway.payment_captured(
        order_id=body["razorpay_order_id"], amount_paise=body["amount_paise"]
    )
    signature = sign_verify(body["razorpay_order_id"], payment["id"], "rzp_test_key_secret")
    verify = await commerce_client.post(
        f"/api/v1/payments/razorpay/verify?order_id={body['id']}",
        headers=bearer(student),
        json={
            "razorpay_order_id": body["razorpay_order_id"],
            "razorpay_payment_id": payment["id"],
            "razorpay_signature": signature,
        },
    )
    assert verify.status_code == 200
    return body


async def test_refund_request_requires_a_paid_order(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict
) -> None:
    product = await create_active_product(commerce_client, staff)
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "refund-unpaid-1"},
        json={"product_code": product["code"]},
    )
    response = await commerce_client.post(
        f"/api/v1/orders/{order.json()['id']}/refund-request",
        headers=bearer(student),
        json={"reason": "Changed my mind"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_refundable"


async def test_full_refund_revokes_the_entitlement(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    order = await _paid_order(commerce_client, staff, student, gateway)
    request = await commerce_client.post(
        f"/api/v1/orders/{order['id']}/refund-request",
        headers=bearer(student),
        json={"reason": "Bought by mistake"},
    )
    assert request.status_code == 200, request.text
    refund_id = request.json()["id"]
    assert request.json()["status"] == "requested"

    processed = await commerce_client.post(
        f"/api/v1/admin/refunds/{refund_id}/process",
        headers=bearer(staff),
        json={},
    )
    assert processed.status_code == 200, processed.text
    assert processed.json()["status"] == "processed"

    async with session_factory() as session:
        order_row = await session.get(Order, uuid.UUID(order["id"]))
        active = await session.scalar(
            select(func.count())
            .select_from(Entitlement)
            .where(
                Entitlement.source_order_id == uuid.UUID(order["id"]),
                Entitlement.status == EntitlementStatus.ACTIVE,
            )
        )
        refunded = await session.scalar(
            select(func.count())
            .select_from(Entitlement)
            .where(
                Entitlement.source_order_id == uuid.UUID(order["id"]),
                Entitlement.status == EntitlementStatus.REFUNDED,
            )
        )
    assert order_row is not None
    assert order_row.status == OrderStatus.REFUNDED
    assert active == 0
    assert refunded == 1


async def test_a_second_refund_request_while_one_is_pending_is_rejected(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict, gateway
) -> None:
    order = await _paid_order(commerce_client, staff, student, gateway)
    first = await commerce_client.post(
        f"/api/v1/orders/{order['id']}/refund-request",
        headers=bearer(student),
        json={"reason": "first"},
    )
    assert first.status_code == 200
    second = await commerce_client.post(
        f"/api/v1/orders/{order['id']}/refund-request",
        headers=bearer(student),
        json={"reason": "second"},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "refund_pending"


async def test_admin_can_reject_a_refund_request(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict, gateway
) -> None:
    order = await _paid_order(commerce_client, staff, student, gateway)
    request = await commerce_client.post(
        f"/api/v1/orders/{order['id']}/refund-request",
        headers=bearer(student),
        json={"reason": "reconsidering"},
    )
    refund_id = request.json()["id"]
    rejected = await commerce_client.post(
        f"/api/v1/admin/refunds/{refund_id}/reject",
        headers=bearer(staff),
        json={"note": "Outside policy"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["note"] == "Outside policy"
    # A refusal is listed under its own state, not with gateway failures.
    listed = await commerce_client.get("/api/v1/admin/refunds?status=rejected", headers=bearer(staff))
    assert [r["id"] for r in listed.json()["items"]] == [refund_id]
    failed = await commerce_client.get("/api/v1/admin/refunds?status=failed", headers=bearer(staff))
    assert failed.json()["items"] == []


async def test_refund_processing_requires_staff(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict, gateway
) -> None:
    order = await _paid_order(commerce_client, staff, student, gateway)
    request = await commerce_client.post(
        f"/api/v1/orders/{order['id']}/refund-request",
        headers=bearer(student),
        json={"reason": "test"},
    )
    refund_id = request.json()["id"]
    response = await commerce_client.post(
        f"/api/v1/admin/refunds/{refund_id}/process",
        headers=bearer(student),
        json={},
    )
    assert response.status_code == 403
