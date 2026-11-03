"""Order creation and the Idempotency-Key contract (plan §11.2, §8 #4): a retry with the same
key against the same user never creates a second order, and the created order carries the
Razorpay order id opened in a second, transaction-free step."""

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.commerce.models import Order
from tests.commerce_helpers import create_active_product
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]


async def test_create_order_opens_a_razorpay_order(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict, gateway
) -> None:
    product = await create_active_product(commerce_client, staff, amount="499.00")
    response = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "order-create-1"},
        json={"product_code": product["code"]},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "pending_payment"
    assert body["razorpay_order_id"] is not None
    assert body["razorpay_key_id"] == "rzp_test_key_id"
    assert body["amount_paise"] == 49900
    assert gateway.create_order_calls == [
        {"amount_paise": 49900, "currency": "INR", "receipt": body["id"]}
    ]


async def test_create_order_without_idempotency_key_is_rejected(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict
) -> None:
    product = await create_active_product(commerce_client, staff)
    response = await commerce_client.post(
        "/api/v1/orders", headers=bearer(student), json={"product_code": product["code"]}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_required"


async def test_repeating_the_idempotency_key_returns_the_same_order(
    commerce_client: AsyncClient,
    seeded: None,
    staff: dict,
    student: dict,
    session_factory: Sessions,
) -> None:
    product = await create_active_product(commerce_client, staff)
    headers = {**bearer(student), "Idempotency-Key": "order-create-retry-1"}
    first = await commerce_client.post(
        "/api/v1/orders", headers=headers, json={"product_code": product["code"]}
    )
    second = await commerce_client.post(
        "/api/v1/orders", headers=headers, json={"product_code": product["code"]}
    )
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert first.json()["deduplicated"] is False
    assert second.json()["deduplicated"] is True

    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(Order).where(Order.user_id == student["user"]["id"])
        )
    assert count == 1


async def test_idempotency_key_is_scoped_per_user(
    commerce_client: AsyncClient, seeded: None, staff: dict, mailbox
) -> None:
    from tests.helpers import register_and_activate, unique_email

    product = await create_active_product(commerce_client, staff)
    alice = await register_and_activate(commerce_client, mailbox, unique_email("alice"))
    bob = await register_and_activate(commerce_client, mailbox, unique_email("bob"))
    key = "shared-idempotency-key"

    a = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(alice), "Idempotency-Key": key},
        json={"product_code": product["code"]},
    )
    b = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(bob), "Idempotency-Key": key},
        json={"product_code": product["code"]},
    )
    assert a.status_code == 201
    assert b.status_code == 201
    assert a.json()["id"] != b.json()["id"]


async def test_get_and_list_orders_are_scoped_to_the_owner(
    commerce_client: AsyncClient, seeded: None, staff: dict, mailbox
) -> None:
    from tests.helpers import register_and_activate, unique_email

    product = await create_active_product(commerce_client, staff)
    alice = await register_and_activate(commerce_client, mailbox, unique_email("alice2"))
    bob = await register_and_activate(commerce_client, mailbox, unique_email("bob2"))
    created = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(alice), "Idempotency-Key": "alice-order-1"},
        json={"product_code": product["code"]},
    )
    order_id = created.json()["id"]

    mine = await commerce_client.get(f"/api/v1/orders/{order_id}", headers=bearer(alice))
    assert mine.status_code == 200

    not_mine = await commerce_client.get(f"/api/v1/orders/{order_id}", headers=bearer(bob))
    assert not_mine.status_code == 404

    listing = await commerce_client.get("/api/v1/orders", headers=bearer(alice))
    assert listing.status_code == 200
    assert order_id in {item["id"] for item in listing.json()["items"]}

    bob_listing = await commerce_client.get("/api/v1/orders", headers=bearer(bob))
    assert order_id not in {item["id"] for item in bob_listing.json()["items"]}


async def test_already_owned_product_cannot_be_reordered(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict, gateway
) -> None:
    from tests.commerce_helpers import sign_verify

    product = await create_active_product(commerce_client, staff, amount="99.00")
    order = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "already-owned-1"},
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
    assert verify.json()["status"] == "paid"

    again = await commerce_client.post(
        "/api/v1/orders",
        headers={**bearer(student), "Idempotency-Key": "already-owned-2"},
        json={"product_code": product["code"]},
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "already_owned"
