import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.catalog.models import SLUG_PATTERN
from app.modules.commerce.models import EntitlementType, ProductStatus, ProductType, ValidityType

Slug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN, min_length=1, max_length=64)]
ProductCode = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]+(_[A-Z0-9]+)*$", max_length=64)]
Money = Annotated[Decimal, Field(ge=0, decimal_places=2, max_digits=12)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── public / student ─────────────────────────────────────────────────────────────────────────


class ProductComponentOut(BaseModel):
    """One item a product grants, already labelled for display."""

    entitlement_type: str
    course_id: uuid.UUID | None = None
    test_series_id: uuid.UUID | None = None
    title: str = ""
    detail: str | None = None


class ProductSummaryOut(BaseModel):
    code: str
    exam_slug: str
    product_type: str
    title: str
    display_order: int
    price: Money
    list_price: Money | None
    gst_rate: Decimal
    components: list[ProductComponentOut]


class ProductOut(ProductSummaryOut):
    description: str | None
    validity_type: str
    validity_days: int | None
    valid_until: datetime | None


class QuoteOut(BaseModel):
    product_code: str
    unit_price: Money
    discount: Money
    upgrade_credit: Money
    line_total: Money
    tax_amount: Money
    gst_rate: Decimal
    already_owned: bool
    explanation: list[str]


class OrderCreateIn(_In):
    product_code: ProductCode


class OrderOut(BaseModel):
    id: uuid.UUID
    status: str
    total_amount: Money
    currency: str
    # Present once the Razorpay order exists (status >= pending_payment); the frontend opens
    # Razorpay Checkout with exactly these fields.
    razorpay_key_id: str | None
    razorpay_order_id: str | None
    amount_paise: int | None
    created_at: datetime
    deduplicated: bool = False


class OrderItemOut(BaseModel):
    product_code: str
    product_title: str
    unit_price: Money
    discount: Money
    upgrade_credit: Money
    tax_amount: Money
    line_total: Money


class OrderDetailOut(OrderOut):
    subtotal: Money
    discount_total: Money
    upgrade_credit_total: Money
    tax_total: Money
    paid_at: datetime | None
    items: list[OrderItemOut]


class VerifyPaymentIn(_In):
    razorpay_order_id: str = Field(min_length=1, max_length=64)
    razorpay_payment_id: str = Field(min_length=1, max_length=64)
    razorpay_signature: str = Field(min_length=1, max_length=256)


class FulfillmentOut(BaseModel):
    order_id: uuid.UUID
    status: str


class RefundRequestIn(_In):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class RefundOut(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    amount: Money
    reason: str
    status: str
    created_at: datetime
    processed_at: datetime | None
    note: str | None


class EntitlementOut(BaseModel):
    id: uuid.UUID
    exam_slug: str
    exam_name: str
    entitlement_type: str
    status: str
    grant_source: str
    starts_at: datetime
    expires_at: datetime | None
    # Set when the grant is for one course or one test series; both empty means exam-wide.
    course_id: uuid.UUID | None = None
    test_series_id: uuid.UUID | None = None
    title: str | None = None  # that course's or series' name


class ExamAccessOut(BaseModel):
    exam_slug: str
    entitlements: list[EntitlementOut]


# ── admin ────────────────────────────────────────────────────────────────────────────────────


class ProductComponentIn(_In):
    """One item of a new product. Leave both ids empty for all of the exam's courses
    (COURSE_ACCESS) or all-access to tests (TEST_SERIES_ACCESS); PYQ_ACCESS never takes an id."""

    entitlement_type: EntitlementType
    course_id: uuid.UUID | None = None
    test_series_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _scope_matches_type(self) -> "ProductComponentIn":
        t = self.entitlement_type
        if t == EntitlementType.COURSE_ACCESS and self.test_series_id is not None:
            raise ValueError("A course item cannot name a test series.")
        if t == EntitlementType.TEST_SERIES_ACCESS and self.course_id is not None:
            raise ValueError("A test-series item cannot name a course.")
        if t == EntitlementType.PYQ_ACCESS and (self.course_id or self.test_series_id):
            raise ValueError("Previous-year papers are granted for the whole exam.")
        return self


class ProductCreateIn(_In):
    code: ProductCode
    exam_slug: Slug
    # Worked out from the contents when left out: only courses, only tests, only PYQs, else COMBO.
    product_type: ProductType | None = None
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    description: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=5000)] | None
    ) = None
    validity_type: ValidityType
    validity_days: int | None = Field(default=None, gt=0, le=3650)
    valid_until: datetime | None = None
    display_order: int = 0
    components: list[ProductComponentIn] = Field(min_length=1, max_length=40)
    amount: Money
    list_amount: Money | None = None
    gst_rate: Annotated[Decimal, Field(ge=0, le=100, decimal_places=2, max_digits=5)] = Decimal(
        "18.00"
    )

    @model_validator(mode="after")
    def _validity_shape(self) -> "ProductCreateIn":
        if self.validity_type == ValidityType.FIXED_DAYS:
            if not self.validity_days or self.valid_until is not None:
                raise ValueError("FIXED_DAYS needs validity_days and no valid_until.")
        elif not self.valid_until or self.validity_days is not None:
            raise ValueError("FIXED_END_DATE needs valid_until and no validity_days.")
        return self

    @model_validator(mode="after")
    def _components_valid(self) -> "ProductCreateIn":
        keys = [(c.entitlement_type, c.course_id, c.test_series_id) for c in self.components]
        if len(set(keys)) != len(keys):
            raise ValueError("The same item is listed twice.")
        types = {c.entitlement_type for c in self.components}
        if self.product_type is None:
            if types == {EntitlementType.COURSE_ACCESS}:
                self.product_type = ProductType.COURSE
            elif types == {EntitlementType.TEST_SERIES_ACCESS}:
                self.product_type = ProductType.TEST_SERIES
            elif types == {EntitlementType.PYQ_ACCESS}:
                self.product_type = ProductType.PYQ
            else:
                self.product_type = ProductType.COMBO
        return self


class ProductUpdateIn(_In):
    title: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    description: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=5000)] | None
    ) = None
    status: ProductStatus | None = None
    display_order: int | None = None
    validity_type: ValidityType | None = None
    validity_days: int | None = Field(default=None, gt=0, le=3650)
    valid_until: datetime | None = None


class PriceCreateIn(_In):
    amount: Money
    list_amount: Money | None = None
    gst_rate: Annotated[Decimal, Field(ge=0, le=100, decimal_places=2, max_digits=5)] = Decimal(
        "18.00"
    )
    valid_from: datetime | None = None  # defaults to now


class ProductAdminOut(ProductOut):
    id: uuid.UUID
    status: str
    price_valid_from: datetime | None
    price_valid_to: datetime | None


class OrderAdminOut(OrderDetailOut):
    user_id: uuid.UUID
    user_email: str
    idempotency_key: str
    provider_order_id: str | None


class RefundAdminOut(RefundOut):
    payment_id: uuid.UUID
    initiated_by: uuid.UUID
    processed_by: uuid.UUID | None


class RefundProcessIn(_In):
    amount: Money | None = None  # None = full refund of what remains capturable
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class RefundRejectIn(_In):
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class EntitlementGrantIn(_In):
    """Admin grants (goodwill, trial, support cases) are tied to a real product: it supplies the
    exam, the component(s) granted (both, for a COMBO) and the default validity, exactly as a
    purchase of it would. `entitlements.product_id` is never null, purchased or not."""

    user_email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=320)]
    product_code: ProductCode
    validity_days: int | None = Field(default=None, gt=0, le=3650)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class EntitlementRevokeIn(_In):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class EntitlementAdminOut(EntitlementOut):
    id: uuid.UUID
    user_id: uuid.UUID
    user_email: str
    product_code: str | None
    revoked_at: datetime | None
    revoke_reason: str | None
    superseded_by: uuid.UUID | None
