import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.core.errors import BadRequestError
from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.core.uploads import read_limited_body
from app.modules.commerce.admin import CommerceAdminService
from app.modules.commerce.models import OrderStatus, ProductStatus, RefundStatus
from app.modules.commerce.schemas import (
    EntitlementAdminOut,
    EntitlementGrantIn,
    EntitlementOut,
    EntitlementRevokeIn,
    ExamAccessOut,
    FulfillmentOut,
    OrderAdminOut,
    OrderCreateIn,
    OrderDetailOut,
    OrderOut,
    PriceCreateIn,
    ProductAdminOut,
    ProductCreateIn,
    ProductOut,
    ProductUpdateIn,
    QuoteOut,
    RefundAdminOut,
    RefundOut,
    RefundProcessIn,
    RefundRejectIn,
    RefundRequestIn,
    VerifyPaymentIn,
)
from app.modules.commerce.service import CommerceService
from app.modules.commerce.webhook import (
    UnknownWebhookEventError,
    WebhookSignatureError,
    handle_razorpay_webhook,
)
from app.modules.identity.dependencies import CurrentUserDep, StaffDep

_PUBLIC_CACHE = {"Cache-Control": "public, max-age=60"}
_WEBHOOK_MAX_BYTES = 256 * 1024
QUOTE_RULE = RateLimitRule(limit=30, period_seconds=60)
ORDER_CREATE_RULE = RateLimitRule(limit=10, period_seconds=60)
VERIFY_RULE = RateLimitRule(limit=20, period_seconds=60)
REFUND_REQUEST_RULE = RateLimitRule(limit=5, period_seconds=3600)


def get_commerce(request: Request) -> CommerceService:
    service: CommerceService = request.app.state.commerce
    return service


def get_commerce_admin(request: Request) -> CommerceAdminService:
    service: CommerceAdminService = request.app.state.commerce_admin
    return service


CommerceDep = Annotated[CommerceService, Depends(get_commerce)]
CommerceAdminDep = Annotated[CommerceAdminService, Depends(get_commerce_admin)]
PageDep = Annotated[PageParams, Depends(page_params)]


def _public(payload: Any) -> JSONResponse:
    return JSONResponse(payload, headers=_PUBLIC_CACHE)


# ── public ───────────────────────────────────────────────────────────────────────────────────

public_router = APIRouter(tags=["commerce"])


@public_router.get("/exams/{exam_slug}/products")
async def list_products(exam_slug: str, commerce: CommerceDep) -> JSONResponse:
    items = await commerce.list_products(exam_slug)
    return _public([p.model_dump(mode="json") for p in items])


@public_router.get("/products/{product_code}", response_model=ProductOut)
async def get_product(product_code: str, commerce: CommerceDep) -> JSONResponse:
    return _public((await commerce.get_product(product_code)).model_dump(mode="json"))


# ── student (signed in) ──────────────────────────────────────────────────────────────────────

student_router = APIRouter(tags=["commerce"])


@student_router.post("/orders/quote")
async def quote(
    request: Request, data: OrderCreateIn, current: CurrentUserDep, commerce: CommerceDep
) -> QuoteOut:
    await enforce_rate_limit(request, "commerce.quote", str(current.id), QUOTE_RULE)
    return await commerce.get_quote(current.user, data.product_code)


@student_router.post("/orders", status_code=status.HTTP_201_CREATED)
async def create_order(
    request: Request,
    data: OrderCreateIn,
    current: CurrentUserDep,
    commerce: CommerceDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> OrderOut:
    await enforce_rate_limit(request, "commerce.order_create", str(current.id), ORDER_CREATE_RULE)
    if not idempotency_key:
        raise BadRequestError(
            "Send an Idempotency-Key header so a retry never double-charges you.",
            code="idempotency_key_required",
        )
    return await commerce.create_order(current.user, data, idempotency_key)


@student_router.get("/orders")
async def list_orders(
    current: CurrentUserDep, commerce: CommerceDep, page: PageDep
) -> dict[str, Any]:
    return await commerce.list_orders(current.user, page)


@student_router.get("/orders/{order_id}")
async def get_order(
    order_id: uuid.UUID, current: CurrentUserDep, commerce: CommerceDep
) -> OrderDetailOut:
    return await commerce.get_order(current.user, order_id)


@student_router.post("/orders/{order_id}/refund-request")
async def request_refund(
    order_id: uuid.UUID,
    data: RefundRequestIn,
    current: CurrentUserDep,
    commerce: CommerceDep,
    request: Request,
) -> RefundOut:
    await enforce_rate_limit(
        request, "commerce.refund_request", str(current.id), REFUND_REQUEST_RULE
    )
    return await commerce.request_refund(current.user, order_id, data)


@student_router.post("/payments/razorpay/verify")
async def verify_payment(
    request: Request,
    order_id: Annotated[uuid.UUID, Query()],
    data: VerifyPaymentIn,
    current: CurrentUserDep,
    commerce: CommerceDep,
) -> FulfillmentOut:
    """The checkout callback's fast path. Authoritative confirmation still comes from the
    webhook below; both converge on the same idempotent `fulfill_order`."""
    await enforce_rate_limit(request, "commerce.verify", str(current.id), VERIFY_RULE)
    return await commerce.verify_payment(current.user, order_id, data)


@student_router.get("/entitlements")
async def list_entitlements(current: CurrentUserDep, commerce: CommerceDep) -> list[EntitlementOut]:
    return await commerce.list_entitlements(current.user)


@student_router.get("/exams/{exam_slug}/access")
async def get_exam_access(
    exam_slug: str, current: CurrentUserDep, commerce: CommerceDep
) -> ExamAccessOut:
    return await commerce.get_exam_access(current.user, exam_slug)


# ── payments webhook (Sig, not bearer auth) ─────────────────────────────────────────────────

payments_router = APIRouter(tags=["commerce"])


@payments_router.post("/payments/webhooks/razorpay", status_code=status.HTTP_200_OK)
async def razorpay_webhook(request: Request) -> dict[str, str]:
    """Authoritative payment confirmation (plan §11.2). Protected by
    `X-Razorpay-Signature` over the **raw** body, verified before anything is parsed — not by
    a bearer token, so this route is public in the route-coverage sense and carries the plan's
    "Sig" policy instead. Always durably logs the event first, then returns 2xx fast; heavy
    follow-up (entitlement grants) happens in the same transaction as that log, but the HTTP
    response itself doesn't wait on any outbound call."""
    signature = request.headers.get("X-Razorpay-Signature")
    if not signature:
        raise BadRequestError("Missing signature.", code="missing_signature")
    raw = await read_limited_body(request, _WEBHOOK_MAX_BYTES)
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise BadRequestError("Invalid JSON.", code="invalid_json") from exc
    webhook_secret = request.app.state.settings.RAZORPAY_WEBHOOK_SECRET
    secret = webhook_secret.get_secret_value() if webhook_secret else ""
    try:
        await handle_razorpay_webhook(
            request.app.state.session_factory,
            raw_body=raw,
            signature=signature,
            secret=secret,
            payload=payload,
            event_id_header=request.headers.get("X-Razorpay-Event-Id"),
        )
    except WebhookSignatureError as exc:
        raise BadRequestError("Invalid signature.", code="invalid_signature") from exc
    except UnknownWebhookEventError:
        pass  # logged and ignored inside the handler; still 2xx so Razorpay stops retrying
    return {"status": "ok"}


# ── admin ────────────────────────────────────────────────────────────────────────────────────

admin_router = APIRouter(prefix="/admin", tags=["admin: commerce"])


@admin_router.post("/products", status_code=status.HTTP_201_CREATED)
async def create_product(
    data: ProductCreateIn, staff: StaffDep, commerce: CommerceAdminDep
) -> ProductAdminOut:
    return await commerce.create_product(staff.id, data)


@admin_router.get("/products")
async def list_admin_products(
    staff: StaffDep,
    commerce: CommerceAdminDep,
    page: PageDep,
    exam: Annotated[str | None, Query(max_length=64)] = None,
    product_status: Annotated[ProductStatus | None, Query(alias="status")] = None,
) -> dict[str, Any]:
    return await commerce.list_products(page, exam_slug=exam, status=product_status)


@admin_router.get("/products/{code}")
async def get_admin_product(
    code: str, staff: StaffDep, commerce: CommerceAdminDep
) -> ProductAdminOut:
    return await commerce.get_product(code)


@admin_router.patch("/products/{code}")
async def update_product(
    code: str, data: ProductUpdateIn, staff: StaffDep, commerce: CommerceAdminDep
) -> ProductAdminOut:
    return await commerce.update_product(staff.id, code, data)


@admin_router.post("/products/{code}/prices", status_code=status.HTTP_201_CREATED)
async def set_price(
    code: str, data: PriceCreateIn, staff: StaffDep, commerce: CommerceAdminDep
) -> ProductAdminOut:
    return await commerce.set_price(staff.id, code, data)


@admin_router.get("/orders")
async def list_admin_orders(
    staff: StaffDep,
    commerce: CommerceAdminDep,
    page: PageDep,
    user_email: Annotated[str | None, Query(max_length=320)] = None,
    order_status: Annotated[OrderStatus | None, Query(alias="status")] = None,
) -> dict[str, Any]:
    return await commerce.list_orders(page, user_email=user_email, status=order_status)


@admin_router.get("/orders/{order_id}")
async def get_admin_order(
    order_id: uuid.UUID, staff: StaffDep, commerce: CommerceAdminDep
) -> OrderAdminOut:
    return await commerce.get_order(order_id)


@admin_router.get("/refunds")
async def list_refunds(
    staff: StaffDep,
    commerce: CommerceAdminDep,
    page: PageDep,
    refund_status: Annotated[RefundStatus, Query(alias="status")] = RefundStatus.REQUESTED,
) -> dict[str, Any]:
    return await commerce.list_refund_requests(page, status=refund_status)


@admin_router.post("/refunds/{refund_id}/process")
async def process_refund(
    refund_id: uuid.UUID, data: RefundProcessIn, staff: StaffDep, commerce: CommerceAdminDep
) -> RefundAdminOut:
    return await commerce.process_refund(staff.id, refund_id, data)


@admin_router.post("/refunds/{refund_id}/reject")
async def reject_refund(
    refund_id: uuid.UUID, data: RefundRejectIn, staff: StaffDep, commerce: CommerceAdminDep
) -> RefundAdminOut:
    return await commerce.reject_refund(staff.id, refund_id, data)


@admin_router.get("/entitlements")
async def list_admin_entitlements(
    staff: StaffDep,
    commerce: CommerceAdminDep,
    page: PageDep,
    user_email: Annotated[str | None, Query(max_length=320)] = None,
    exam: Annotated[str | None, Query(max_length=64)] = None,
) -> dict[str, Any]:
    return await commerce.list_entitlements(page, user_email=user_email, exam_slug=exam)


@admin_router.post("/entitlements/grant", status_code=status.HTTP_201_CREATED)
async def grant_entitlement(
    data: EntitlementGrantIn, staff: StaffDep, commerce: CommerceAdminDep
) -> list[EntitlementAdminOut]:
    return await commerce.grant_entitlement(staff.id, data)


@admin_router.post("/entitlements/{entitlement_id}/revoke")
async def revoke_entitlement(
    entitlement_id: uuid.UUID,
    data: EntitlementRevokeIn,
    staff: StaffDep,
    commerce: CommerceAdminDep,
) -> EntitlementAdminOut:
    return await commerce.revoke_entitlement(staff.id, entitlement_id, data)
