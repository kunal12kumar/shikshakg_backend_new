"""Entitlements: supersede-on-upgrade and the partial unique index that guarantees only one
active entitlement per (user, exam, type, scope) (plan §7.2, fulfillment.py docstring)."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.modules.commerce.models import Entitlement, EntitlementStatus, GrantSource
from tests.commerce_helpers import create_active_product, sign_verify
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]


async def _pay(commerce_client, staff, student, gateway, product):
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": f"ent-{product['code']}"},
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


async def _create_combo(client, staff, *, code: str, amount: str) -> dict:
    response = await client.post(
        "/api/v1/admin/products",
        headers=bearer(staff),
        json={
            "code": code,
            "exam_slug": "ssc-cgl",
            "product_type": "COMBO",
            "title": f"Combo {code}",
            "validity_type": "FIXED_DAYS",
            "validity_days": 365,
            "components": [
                {"entitlement_type": "COURSE_ACCESS"},
                {"entitlement_type": "TEST_SERIES_ACCESS"},
            ],
            "amount": amount,
        },
    )
    assert response.status_code == 201, response.text
    activated = await client.patch(
        f"/api/v1/admin/products/{code}", headers=bearer(staff), json={"status": "active"}
    )
    assert activated.status_code == 200, activated.text
    return activated.json()


async def test_upgrading_to_a_combo_supersedes_the_owned_course_entitlement(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    gateway,
    session_factory: Sessions,
) -> None:
    """Owning a plain COURSE_ACCESS product, then buying a COMBO (COURSE_ACCESS +
    TEST_SERIES_ACCESS), supersedes the owned COURSE_ACCESS entitlement with the combo's and
    grants a fresh TEST_SERIES_ACCESS entitlement — the exact scenario `fulfillment.py`'s
    docstring describes."""
    course = await create_active_product(commerce_client, staff, amount="199.00", code="ENT_CHEAP")
    await _pay(commerce_client, staff, student, gateway, course)

    combo = await _create_combo(commerce_client, staff, code="ENT_COMBO", amount="999.00")
    quote = await commerce_client.post(
        "/api/v1/orders/quote", headers=bearer(student), json={"product_code": combo["code"]}
    )
    assert quote.status_code == 200
    assert quote.json()["already_owned"] is False
    assert quote.json()["upgrade_credit"] == "199.00"

    await _pay(commerce_client, staff, student, gateway, combo)

    async with session_factory() as session:
        course_rows = (
            await session.scalars(
                select(Entitlement).where(
                    Entitlement.user_id == uuid.UUID(student["user"]["id"]),
                    Entitlement.entitlement_type == "COURSE_ACCESS",
                )
            )
        ).all()
        test_series_rows = (
            await session.scalars(
                select(Entitlement).where(
                    Entitlement.user_id == uuid.UUID(student["user"]["id"]),
                    Entitlement.entitlement_type == "TEST_SERIES_ACCESS",
                    Entitlement.status == EntitlementStatus.ACTIVE,
                )
            )
        ).all()
    by_status = {r.status: r for r in course_rows}
    assert len(course_rows) == 2
    assert (
        by_status[EntitlementStatus.SUPERSEDED].superseded_by
        == by_status[EntitlementStatus.ACTIVE].id
    )
    assert len(test_series_rows) == 1


async def test_only_one_active_entitlement_per_scope_is_enforced_by_the_db(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    session_factory: Sessions,
) -> None:
    from app.modules.catalog.models import Exam

    product = await create_active_product(commerce_client, staff, amount="99.00", code="ENT_SCOPE")
    async with session_factory() as session:
        exam_id = await session.scalar(select(Exam.id).where(Exam.slug == "ssc-cgl"))
    product_id = uuid.UUID(product["id"])
    user_id = uuid.UUID(student["user"]["id"])

    async def _insert() -> None:
        async with session_factory() as session, session.begin():
            session.add(
                Entitlement(
                    id=uuid7(),
                    user_id=user_id,
                    exam_id=exam_id,
                    entitlement_type="COURSE_ACCESS",
                    product_id=product_id,
                    grant_source=GrantSource.ADMIN_GRANT,
                    status=EntitlementStatus.ACTIVE,
                )
            )

    await _insert()
    with pytest.raises(IntegrityError, match="ix_entitlements_one_active_per_scope"):
        await _insert()
