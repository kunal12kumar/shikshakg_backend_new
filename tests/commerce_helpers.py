"""Shared helpers for commerce integration tests: creating an active, priced product through
the admin API, and signing a Razorpay-shaped webhook body."""

import hashlib
import hmac
import json
import uuid
from typing import Any

from httpx import AsyncClient

from tests.helpers import bearer


async def create_active_product(
    client: AsyncClient,
    staff: dict[str, Any],
    *,
    exam_slug: str = "ssc-cgl",
    product_type: str = "COURSE",
    entitlement_type: str = "COURSE_ACCESS",
    amount: str = "999.00",
    code: str | None = None,
    validity_days: int = 365,
) -> dict[str, Any]:
    """Creates a product (draft by default) and immediately activates it, so `list_products` /
    `get_product` / `create_order` all see it. Returns the admin product representation."""
    code = code or f"PROD_{uuid.uuid4().hex[:10].upper()}"
    response = await client.post(
        "/api/v1/admin/products",
        headers=bearer(staff),
        json={
            "code": code,
            "exam_slug": exam_slug,
            "product_type": product_type,
            "title": f"Test product {code}",
            "validity_type": "FIXED_DAYS",
            "validity_days": validity_days,
            "components": [{"entitlement_type": entitlement_type}],
            "amount": amount,
        },
    )
    assert response.status_code == 201, response.text
    product = response.json()
    activated = await client.patch(
        f"/api/v1/admin/products/{code}", headers=bearer(staff), json={"status": "active"}
    )
    assert activated.status_code == 200, activated.text
    return activated.json() if activated.status_code == 200 else product


def sign_verify(order_id: str, payment_id: str, secret: str) -> str:
    message = f"{order_id}|{payment_id}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def sign_webhook(payload: dict[str, Any], secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, signature


def payment_captured_payload(
    *, order_provider_id: str, payment_id: str, amount_paise: int, currency: str = "INR"
) -> dict[str, Any]:
    return {
        "event": "payment.captured",
        "created_at": 1_700_000_000,
        "payload": {
            "payment": {
                "entity": {
                    "id": payment_id,
                    "order_id": order_provider_id,
                    "amount": amount_paise,
                    "currency": currency,
                    "status": "captured",
                    "method": "upi",
                    "created_at": 1_700_000_000,
                }
            }
        },
    }
