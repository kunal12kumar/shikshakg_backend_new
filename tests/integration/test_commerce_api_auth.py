"""Auth and error-envelope shape for the commerce router, on top of the generic route-coverage
matrix in tests/unit/test_route_policies.py: this file exercises the actual HTTP behaviour those
policies declare — 401 for an unauthenticated student route, 403 for a non-admin on an admin
route, and the `{"error": {...}}` envelope on a business error."""

from httpx import AsyncClient

from tests.commerce_helpers import create_active_product
from tests.helpers import bearer


async def test_orders_endpoint_requires_authentication(commerce_client: AsyncClient) -> None:
    response = await commerce_client.get("/api/v1/orders")
    assert response.status_code == 401
    body = response.json()
    assert "error" in body
    assert "code" in body["error"]
    assert "message" in body["error"]


async def test_admin_products_endpoint_rejects_a_plain_student(
    commerce_client: AsyncClient, student: dict
) -> None:
    response = await commerce_client.post(
        "/api/v1/admin/products",
        headers=bearer(student),
        json={
            "code": "SHOULD_NOT_EXIST",
            "exam_slug": "ssc-cgl",
            "product_type": "COURSE",
            "title": "x",
            "validity_type": "FIXED_DAYS",
            "validity_days": 30,
            "components": [{"entitlement_type": "COURSE_ACCESS"}],
            "amount": "1.00",
        },
    )
    assert response.status_code == 403


async def test_admin_products_endpoint_rejects_no_token(commerce_client: AsyncClient) -> None:
    response = await commerce_client.get("/api/v1/admin/products")
    assert response.status_code == 401


async def test_get_product_not_found_uses_the_standard_error_envelope(
    commerce_client: AsyncClient,
) -> None:
    response = await commerce_client.get("/api/v1/products/NOPE_NOT_A_PRODUCT")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "product_not_found"
    assert "request_id" in body["error"]


async def test_quote_for_nonexistent_product_is_a_404_with_envelope(
    commerce_client: AsyncClient, student: dict
) -> None:
    response = await commerce_client.post(
        "/api/v1/orders/quote", headers=bearer(student), json={"product_code": "NOPE_MISSING"}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "product_not_found"


async def test_entitlements_and_exam_access_require_sign_in(commerce_client: AsyncClient) -> None:
    for response in (
        await commerce_client.get("/api/v1/entitlements"),
        await commerce_client.get("/api/v1/exams/ssc-cgl/access"),
    ):
        assert response.status_code == 401


async def test_staff_can_view_commerce_admin_endpoints(
    commerce_client: AsyncClient, seeded: None, staff: dict
) -> None:
    product = await create_active_product(commerce_client, staff)
    listing = await commerce_client.get("/api/v1/admin/products", headers=bearer(staff))
    assert listing.status_code == 200
    codes = {p["code"] for p in listing.json()["items"]}
    assert product["code"] in codes

    orders = await commerce_client.get("/api/v1/admin/orders", headers=bearer(staff))
    assert orders.status_code == 200

    refunds = await commerce_client.get("/api/v1/admin/refunds", headers=bearer(staff))
    assert refunds.status_code == 200

    entitlements = await commerce_client.get("/api/v1/admin/entitlements", headers=bearer(staff))
    assert entitlements.status_code == 200


async def test_entitlement_grant_and_revoke_require_staff(
    commerce_client: AsyncClient, seeded: None, staff: dict, student: dict
) -> None:
    product = await create_active_product(commerce_client, staff, code="GRANT_PROD_1")
    denied = await commerce_client.post(
        "/api/v1/admin/entitlements/grant",
        headers=bearer(student),
        json={
            "user_email": student["user"]["email"],
            "product_code": product["code"],
            "reason": "test",
        },
    )
    assert denied.status_code == 403

    granted = await commerce_client.post(
        "/api/v1/admin/entitlements/grant",
        headers=bearer(staff),
        json={
            "user_email": student["user"]["email"],
            "product_code": product["code"],
            "reason": "goodwill",
        },
    )
    assert granted.status_code == 201
    entitlement_id = granted.json()[0]["id"]

    revoke_denied = await commerce_client.post(
        f"/api/v1/admin/entitlements/{entitlement_id}/revoke",
        headers=bearer(student),
        json={"reason": "nope"},
    )
    assert revoke_denied.status_code == 403

    revoked = await commerce_client.post(
        f"/api/v1/admin/entitlements/{entitlement_id}/revoke",
        headers=bearer(staff),
        json={"reason": "support request"},
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"


ADMIN_ONLY_READS = ("/api/v1/admin/products", "/api/v1/admin/orders", "/api/v1/admin/refunds", "/api/v1/admin/entitlements")


async def test_a_content_editor_cannot_reach_the_commerce_admin_routes(
    commerce_client: AsyncClient, editor: dict, staff: dict
) -> None:
    for path in ADMIN_ONLY_READS:
        refused = await commerce_client.get(path, headers=bearer(editor))
        assert refused.status_code == 403, path
        assert refused.json()["error"]["code"] == "permission_denied", path
        allowed = await commerce_client.get(path, headers=bearer(staff))
        assert allowed.status_code == 200, path
