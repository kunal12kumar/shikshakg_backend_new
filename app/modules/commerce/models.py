"""Commerce tables (plan §7.2 "Access & commerce", §11).

`Product(exam, type, validity) → ProductComponents → (on payment) Entitlements(exam, type[,
scope], expiry)`. A COMBO is only a bundle of components — no content is ever duplicated.

`test_series_id` (Phase 4) and `course_id` (Phase 5) are real foreign keys.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, ExcludeConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin

PRODUCT_CODE_PATTERN = "^[A-Z0-9]+(_[A-Z0-9]+)*$"
_EMPTY_JSON = text("'{}'::jsonb")


class ProductType(StrEnum):
    COURSE = "COURSE"
    TEST_SERIES = "TEST_SERIES"
    PYQ = "PYQ"
    COMBO = "COMBO"


class ProductStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    RETIRED = "retired"


class ValidityType(StrEnum):
    FIXED_DAYS = "FIXED_DAYS"
    FIXED_END_DATE = "FIXED_END_DATE"


class EntitlementType(StrEnum):
    COURSE_ACCESS = "COURSE_ACCESS"
    TEST_SERIES_ACCESS = "TEST_SERIES_ACCESS"
    # Every previous-year paper of the exam. A TEST_SERIES_ACCESS grant that is not tied to one
    # series ("all-access") also opens PYQs, so older purchases keep working.
    PYQ_ACCESS = "PYQ_ACCESS"


class OrderStatus(StrEnum):
    CREATED = "created"
    PENDING_PAYMENT = "pending_payment"
    PAID = "paid"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REFUNDED = "refunded"
    PARTIALLY_REFUNDED = "partially_refunded"
    NEEDS_REVIEW = "needs_review"


# Fulfillment moves an order forward from any of these (plan §8 #6, #11's late-payment note).
FULFILLABLE_ORDER_STATUSES = frozenset(
    {
        OrderStatus.CREATED,
        OrderStatus.PENDING_PAYMENT,
        OrderStatus.EXPIRED,
        OrderStatus.CANCELLED,
    }
)


class PaymentStatus(StrEnum):
    CREATED = "created"
    AUTHORIZED = "authorized"
    CAPTURED = "captured"
    FAILED = "failed"
    REFUNDED = "refunded"
    PARTIALLY_REFUNDED = "partially_refunded"


class PaymentEventProcessingStatus(StrEnum):
    PENDING = "pending"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"


class RefundStatus(StrEnum):
    REQUESTED = "requested"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"  # the payment gateway could not send it
    REJECTED = "rejected"  # staff turned it down


class GrantSource(StrEnum):
    PURCHASE = "purchase"
    ADMIN_GRANT = "admin_grant"
    TRIAL = "trial"


class EntitlementStatus(StrEnum):
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    REFUNDED = "refunded"
    SUPERSEDED = "superseded"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(member.value) for member in enum)})"


class Product(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "products"

    code: Mapped[str] = mapped_column(String(64), unique=True)
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    product_type: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{ProductStatus.DRAFT}'"))
    validity_type: Mapped[str] = mapped_column(String(20))
    validity_days: Mapped[int | None]
    valid_until: Mapped[datetime | None]
    display_order: Mapped[int] = mapped_column(server_default=text("0"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        CheckConstraint(f"code ~ '{PRODUCT_CODE_PATTERN}'", name="code_format"),
        CheckConstraint(_in("product_type", ProductType), name="product_type_valid"),
        CheckConstraint(_in("status", ProductStatus), name="status_valid"),
        CheckConstraint(_in("validity_type", ValidityType), name="validity_type_valid"),
        CheckConstraint(
            f"(validity_type = '{ValidityType.FIXED_DAYS}' AND validity_days > 0 AND "
            f"valid_until IS NULL) OR (validity_type = '{ValidityType.FIXED_END_DATE}' AND "
            "valid_until IS NOT NULL AND validity_days IS NULL)",
            name="validity_shape",
        ),
        # Query: the public product list for an exam, active only, display order.
        Index(
            "ix_products_exam_id_display_order",
            "exam_id",
            "display_order",
            postgresql_where=text(f"status = '{ProductStatus.ACTIVE}'"),
        ),
    )


class ProductComponent(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One thing a product grants. A product lists as many as it needs:

    * `COURSE_ACCESS` with a `course_id` is that course; without one, every course of the exam.
    * `TEST_SERIES_ACCESS` with a `test_series_id` is that series; without one, all-access to
      every series plus PYQs and the practice tools.
    * `PYQ_ACCESS` is every previous-year paper of the exam (no scope).
    """

    __tablename__ = "product_components"

    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    entitlement_type: Mapped[str] = mapped_column(String(20))
    course_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("courses.id", ondelete="RESTRICT")
    )
    test_series_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("test_series.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        Index(
            "uq_product_components_product_id_scope",
            "product_id",
            "entitlement_type",
            "course_id",
            "test_series_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(_in("entitlement_type", EntitlementType), name="entitlement_type_valid"),
        CheckConstraint(
            f"(entitlement_type = '{EntitlementType.COURSE_ACCESS}' AND test_series_id IS NULL) "
            f"OR (entitlement_type = '{EntitlementType.TEST_SERIES_ACCESS}' AND course_id IS NULL) "
            f"OR (entitlement_type = '{EntitlementType.PYQ_ACCESS}' AND course_id IS NULL "
            "AND test_series_id IS NULL)",
            name="scope_matches_type",
        ),
    )


class ProductPrice(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Prices are versioned by a validity range, never edited in place: a price change inserts
    a new row. GST-inclusive (`amount` is what the student pays; `tax_amount` at order time is
    the GST portion inside it, a display/reporting breakdown, not an addition)."""

    __tablename__ = "product_prices"

    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    currency: Mapped[str] = mapped_column(String(3), server_default=text("'INR'"))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    list_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    tax_inclusive: Mapped[bool] = mapped_column(server_default=text("true"))
    gst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default=text("18.00"))
    valid_from: Mapped[datetime] = mapped_column(server_default=text("now()"))
    valid_to: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        CheckConstraint("amount >= 0", name="amount_non_negative"),
        CheckConstraint("list_amount IS NULL OR list_amount >= amount", name="list_amount_valid"),
        CheckConstraint("gst_rate >= 0 AND gst_rate <= 100", name="gst_rate_valid"),
        CheckConstraint("valid_to IS NULL OR valid_to > valid_from", name="valid_range_ordered"),
        # Two prices of the same product can never be active at the same instant.
        ExcludeConstraint(
            ("product_id", "="),
            (text("tstzrange(valid_from, coalesce(valid_to, 'infinity'))"), "&&"),
            using="gist",
            name="excl_product_prices_no_overlap",
        ),
        # Query: the currently active price of a product.
        Index("ix_product_prices_product_id_valid_from", "product_id", "valid_from"),
    )


class Order(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "orders"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(String(20), server_default=text(f"'{OrderStatus.CREATED}'"))
    currency: Mapped[str] = mapped_column(String(3), server_default=text("'INR'"))
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    discount_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default=text("0"))
    upgrade_credit_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default=text("0"))
    tax_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default=text("0"))
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    provider: Mapped[str] = mapped_column(String(20), server_default=text("'razorpay'"))
    provider_order_id: Mapped[str | None] = mapped_column(String(64))
    paid_at: Mapped[datetime | None]
    expires_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key"),
        UniqueConstraint("provider", "provider_order_id"),
        CheckConstraint(_in("status", OrderStatus), name="status_valid"),
        CheckConstraint(
            "subtotal >= 0 AND discount_total >= 0 AND upgrade_credit_total >= 0 AND "
            "tax_total >= 0 AND total_amount >= 0",
            name="amounts_non_negative",
        ),
        CheckConstraint(
            "total_amount = subtotal - discount_total - upgrade_credit_total",
            name="total_matches_lines",
        ),
        CheckConstraint(
            f"status <> '{OrderStatus.PAID}' OR paid_at IS NOT NULL", name="paid_has_timestamp"
        ),
        # Query: "my orders", newest first.
        Index("ix_orders_user_id_id", "user_id", "id"),
        # Query: the reconciliation sweep (pending_payment orders older than N minutes).
        Index(
            "ix_orders_pending_created_at",
            "created_at",
            postgresql_where=text(f"status = '{OrderStatus.PENDING_PAYMENT}'"),
        ),
    )


class OrderItem(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """An immutable price snapshot: the product's price, and the upgrade credit applied, exactly
    as they were at order time — later product/price changes never alter a past order."""

    __tablename__ = "order_items"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    product_snapshot: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default=text("0"))
    upgrade_credit: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default=text("0"))
    tax_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default=text("0"))
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    # Entitlements whose paid value was credited into this line (Phase 3 upgrade path, §11.3).
    credited_entitlement_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), server_default=text("'{}'::uuid[]")
    )

    __table_args__ = (
        CheckConstraint(
            "unit_price >= 0 AND discount >= 0 AND upgrade_credit >= 0 AND tax_amount >= 0 "
            "AND line_total >= 0",
            name="amounts_non_negative",
        ),
        CheckConstraint(
            "line_total = unit_price - discount - upgrade_credit", name="line_total_matches"
        ),
        Index("ix_order_items_order_id", "order_id"),
    )


class Payment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "payments"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"))
    provider: Mapped[str] = mapped_column(String(20), server_default=text("'razorpay'"))
    provider_payment_id: Mapped[str] = mapped_column(String(64))
    provider_order_id: Mapped[str | None] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), server_default=text("'INR'"))
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{PaymentStatus.CREATED}'")
    )
    method: Mapped[str | None] = mapped_column(String(30))
    error_code: Mapped[str | None] = mapped_column(String(100))
    raw: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    captured_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("provider", "provider_payment_id"),
        CheckConstraint("amount >= 0", name="amount_non_negative"),
        CheckConstraint(_in("status", PaymentStatus), name="status_valid"),
        Index("ix_payments_order_id", "order_id"),
    )


class PaymentEvent(UUIDPrimaryKeyMixin, Base):
    """Raw webhook log and dedupe key. Every inbound webhook is inserted here first, inside the
    same transaction as its idempotent handling, so a redelivered event is a guaranteed no-op
    even if the handler crashes partway (plan §8 #5)."""

    __tablename__ = "payment_events"

    provider: Mapped[str] = mapped_column(String(20), server_default=text("'razorpay'"))
    provider_event_id: Mapped[str] = mapped_column(String(128))
    event_type: Mapped[str] = mapped_column(String(60))
    signature_valid: Mapped[bool]
    payload: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    received_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    processed_at: Mapped[datetime | None]
    processing_status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{PaymentEventProcessingStatus.PENDING}'")
    )
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("provider", "provider_event_id"),
        CheckConstraint(
            _in("processing_status", PaymentEventProcessingStatus), name="processing_status_valid"
        ),
        # Query: the retry sweep for events that failed or are still pending.
        Index(
            "ix_payment_events_received_at",
            "received_at",
            postgresql_where=text(
                f"processing_status IN ('{PaymentEventProcessingStatus.PENDING}', "
                f"'{PaymentEventProcessingStatus.FAILED}')"
            ),
        ),
    )


class Refund(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "refunds"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"))
    payment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payments.id", ondelete="RESTRICT"))
    provider_refund_id: Mapped[str | None] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    reason: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{RefundStatus.REQUESTED}'")
    )
    initiated_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    processed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    processed_at: Mapped[datetime | None]
    note: Mapped[str | None] = mapped_column(String(500))

    __table_args__ = (
        UniqueConstraint("provider_refund_id"),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(_in("status", RefundStatus), name="status_valid"),
        Index("ix_refunds_payment_id", "payment_id"),
        # Query: the admin refund-request queue.
        Index(
            "ix_refunds_requested",
            "id",
            postgresql_where=text(f"status = '{RefundStatus.REQUESTED}'"),
        ),
    )


class Entitlement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What a user can access. The hot path (`ix_entitlements_active_lookup`) is one indexed
    query per protected request (plan §9): never cached in Redis, because stale authorization
    is worse than a 0.2 ms query."""

    __tablename__ = "entitlements"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    exam_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("exams.id", ondelete="RESTRICT"))
    entitlement_type: Mapped[str] = mapped_column(String(20))
    course_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("courses.id", ondelete="RESTRICT")
    )
    test_series_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("test_series.id", ondelete="RESTRICT")
    )
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    source_order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT")
    )
    source_order_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("order_items.id", ondelete="RESTRICT")
    )
    grant_source: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{EntitlementStatus.ACTIVE}'")
    )
    starts_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    expires_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
    revoke_reason: Mapped[str | None] = mapped_column(String(200))
    # Deferred to COMMIT: fulfill_order supersedes the owned row (setting this column) before
    # inserting its replacement, in the same transaction — the FK target doesn't exist yet at
    # the moment of the UPDATE (plan §8 #7).
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("entitlements.id", ondelete="RESTRICT", deferrable=True, initially="DEFERRED")
    )
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )

    __table_args__ = (
        # Idempotent fulfillment: retrying a webhook can never insert the same grant twice.
        Index(
            "uq_entitlements_source_order_item_id_scope",
            "source_order_item_id",
            "entitlement_type",
            "course_id",
            "test_series_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
            # Staff grants have no order item; they are guarded by the one-active-per-scope index.
            postgresql_where=text("source_order_item_id IS NOT NULL"),
        ),
        CheckConstraint(_in("entitlement_type", EntitlementType), name="entitlement_type_valid"),
        CheckConstraint(_in("grant_source", GrantSource), name="grant_source_valid"),
        CheckConstraint(_in("status", EntitlementStatus), name="status_valid"),
        CheckConstraint("expires_at IS NULL OR expires_at > starts_at", name="expiry_after_start"),
        # One-directional: a revoked entitlement always has both, but a refunded one may carry
        # them too (the refund admin action records why and when, the same shape as a revoke).
        CheckConstraint(
            f"status <> '{EntitlementStatus.REVOKED}' OR (revoked_at IS NOT NULL AND "
            "revoke_reason IS NOT NULL)",
            name="revoked_has_reason",
        ),
        CheckConstraint(
            f"(status = '{EntitlementStatus.SUPERSEDED}') = (superseded_by IS NOT NULL)",
            name="superseded_has_successor",
        ),
        CheckConstraint(
            f"grant_source = '{GrantSource.PURCHASE}' OR (source_order_id IS NULL AND "
            "source_order_item_id IS NULL)",
            name="source_order_only_for_purchase",
        ),
        # Only one active entitlement per (user, exam, type, scope) at a time.
        Index(
            "ix_entitlements_one_active_per_scope",
            "user_id",
            "exam_id",
            "entitlement_type",
            "course_id",
            "test_series_id",
            unique=True,
            postgresql_where=text(f"status = '{EntitlementStatus.ACTIVE}'"),
            postgresql_nulls_not_distinct=True,
        ),
        # The hot access-check path: "does this user have active access to this exam+type".
        Index(
            "ix_entitlements_active_lookup",
            "user_id",
            "exam_id",
            "entitlement_type",
            postgresql_where=text(f"status = '{EntitlementStatus.ACTIVE}'"),
        ),
    )
