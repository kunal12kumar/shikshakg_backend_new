"""Public catalog and quote pricing (plan §11.1, §11.3): products are public, a quote needs a
sign-in, and upgrade credit is honoured end to end against the real database."""

from decimal import Decimal

from httpx import AsyncClient

from tests.commerce_helpers import create_active_product, sign_verify
from tests.helpers import bearer
from tests.integration.conftest import FakeGateway


async def test_list_products_is_public_and_only_shows_active(
    client: AsyncClient, seeded: None, staff: dict, student: dict
) -> None:
    active = await create_active_product(client, staff, amount="499.00")
    draft_code = "PROD_DRAFT_ONE"
    draft = await client.post(
        "/api/v1/admin/products",
        headers=bearer(staff),
        json={
            "code": draft_code,
            "exam_slug": "ssc-cgl",
            "product_type": "COURSE",
            "title": "Draft product",
            "validity_type": "FIXED_DAYS",
            "validity_days": 30,
            "components": [{"entitlement_type": "COURSE_ACCESS"}],
            "amount": "199.00",
        },
    )
    assert draft.status_code == 201, draft.text

    response = await client.get("/api/v1/exams/ssc-cgl/products")
    assert response.status_code == 200
    codes = {p["code"] for p in response.json()}
    assert active["code"] in codes
    assert draft_code not in codes


async def test_get_product_returns_full_detail(
    client: AsyncClient, seeded: None, staff: dict
) -> None:
    product = await create_active_product(client, staff, amount="299.00")
    response = await client.get(f"/api/v1/products/{product['code']}")
    assert response.status_code == 200
    body = response.json()
    assert body["price"] == "299.00"
    assert body["components"][0]["entitlement_type"] == "COURSE_ACCESS"


async def test_quote_requires_sign_in(client: AsyncClient, seeded: None, staff: dict) -> None:
    product = await create_active_product(client, staff)
    response = await client.post("/api/v1/orders/quote", json={"product_code": product["code"]})
    assert response.status_code == 401


async def test_quote_full_price_when_nothing_owned(
    client: AsyncClient, seeded: None, staff: dict, student: dict
) -> None:
    product = await create_active_product(client, staff, amount="999.00")
    response = await client.post(
        "/api/v1/orders/quote", headers=bearer(student), json={"product_code": product["code"]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["line_total"] == "999.00"
    assert body["upgrade_credit"] == "0.00"
    assert body["already_owned"] is False


async def test_quote_applies_upgrade_credit_for_owned_scope(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict, gateway: FakeGateway
) -> None:
    """Buying and paying for a cheaper COURSE_ACCESS product grants an entitlement; quoting a
    pricier product with the same component then credits the amount paid (plan §11.3)."""
    cheap = await create_active_product(
        commerce_client, staff, amount="199.00", code="PROD_CHEAP_COURSE"
    )
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "quote-credit-setup-1"},
        json={"product_code": cheap["code"]},
    )
    assert order.status_code == 201, order.text
    order_body = order.json()
    provider_order_id = order_body["razorpay_order_id"]
    payment = gateway.payment_captured(
        order_id=provider_order_id, amount_paise=order_body["amount_paise"]
    )
    signature = sign_verify(provider_order_id, payment["id"], "rzp_test_key_secret")
    verify = await commerce_client.post(
        f"/api/v1/payments/razorpay/verify?order_id={order_body['id']}",
        headers=bearer(student),
        json={
            "razorpay_order_id": provider_order_id,
            "razorpay_payment_id": payment["id"],
            "razorpay_signature": signature,
        },
    )
    assert verify.status_code == 200, verify.text
    assert verify.json()["status"] == "paid"

    expensive = await create_active_product(
        commerce_client, staff, amount="999.00", code="PROD_EXPENSIVE_COURSE"
    )
    quote = await commerce_client.post(
        "/api/v1/orders/quote", headers=bearer(student), json={"product_code": expensive["code"]}
    )
    assert quote.status_code == 200
    body = quote.json()
    assert body["upgrade_credit"] == "199.00"
    assert Decimal(body["line_total"]) == Decimal("800.00")
    # Both products grant an unscoped COURSE_ACCESS entitlement, so owning the cheap one already
    # satisfies the expensive one's only component — `already_owned` reflects that (the credit
    # figure above is what a purchase would still cost, informational once already_owned=True).
    assert body["already_owned"] is True
