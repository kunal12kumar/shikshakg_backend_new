"""Student-facing commerce: browse products, quote, create and pay for an order, list orders
and entitlements, request a refund. The purchase flow follows plan §11.2 exactly: create the
order intent in one transaction, call Razorpay with no transaction held, then a second
transaction records the provider's order id. Fulfillment itself lives in `fulfillment.py` and
is shared with the webhook handler."""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.core.time import utcnow
from app.modules.catalog.models import Exam
from app.modules.commerce.contents import describe_components, scope_titles
from app.modules.commerce.fulfillment import PaymentFact, epoch_to_datetime, fulfill_order
from app.modules.commerce.models import (
    Entitlement,
    EntitlementStatus,
    Order,
    OrderItem,
    OrderStatus,
    Payment,
    PaymentStatus,
    Product,
    ProductComponent,
    ProductPrice,
    ProductStatus,
    Refund,
    RefundStatus,
)
from app.modules.commerce.pricing import (
    ComponentSpec,
    OwnedCredit,
    Quote,
    compute_quote,
    to_paise,
)
from app.modules.commerce.schemas import (
    EntitlementOut,
    ExamAccessOut,
    FulfillmentOut,
    OrderCreateIn,
    OrderDetailOut,
    OrderItemOut,
    OrderOut,
    ProductComponentOut,
    ProductOut,
    ProductSummaryOut,
    QuoteOut,
    RefundOut,
    RefundRequestIn,
    VerifyPaymentIn,
)
from app.modules.identity.models import User
from app.platform.payments import PaymentGateway, PaymentGatewayError, verify_payment_signature

MAX_IDEMPOTENCY_KEY_LENGTH = 128


@dataclass(frozen=True, slots=True)
class _Loaded:
    product: Product
    price: ProductPrice
    components: list[ProductComponent]


class CommerceService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gateway: PaymentGateway,
        *,
        razorpay_key_id: str,
        razorpay_key_secret: str,
        order_pending_ttl_minutes: int,
        refund_request_window_days: int,
    ) -> None:
        self._sessions = session_factory
        self._gateway = gateway
        self._key_id = razorpay_key_id
        self._key_secret = razorpay_key_secret
        self._order_ttl = timedelta(minutes=order_pending_ttl_minutes)
        self._refund_window = timedelta(days=refund_request_window_days)

    # ── products (public) ────────────────────────────────────────────────────────────────────

    @staticmethod
    async def _current_price(session: AsyncSession, product_id: uuid.UUID) -> ProductPrice | None:
        now = utcnow()
        return await session.scalar(
            select(ProductPrice)
            .where(
                ProductPrice.product_id == product_id,
                ProductPrice.valid_from <= now,
                (ProductPrice.valid_to.is_(None)) | (ProductPrice.valid_to > now),
            )
            .order_by(ProductPrice.valid_from.desc())
            .limit(1)
        )

    @staticmethod
    async def _components(session: AsyncSession, product_id: uuid.UUID) -> list[ProductComponent]:
        return list(
            await session.scalars(
                select(ProductComponent).where(ProductComponent.product_id == product_id)
            )
        )

    async def _load_active(self, session: AsyncSession, product_code: str) -> _Loaded:
        product = await session.scalar(
            select(Product).where(
                Product.code == product_code.upper(), Product.status == ProductStatus.ACTIVE
            )
        )
        if product is None:
            raise NotFoundError("Product not found.", code="product_not_found")
        price = await self._current_price(session, product.id)
        if price is None:
            raise ConflictError("This product has no active price.", code="product_not_priced")
        components = await self._components(session, product.id)
        return _Loaded(product, price, components)

    @staticmethod
    def _summary(
        exam_slug: str, loaded: _Loaded, components: list[ProductComponentOut]
    ) -> ProductSummaryOut:
        return ProductSummaryOut(
            code=loaded.product.code,
            exam_slug=exam_slug,
            product_type=loaded.product.product_type,
            title=loaded.product.title,
            display_order=loaded.product.display_order,
            price=loaded.price.amount,
            list_price=loaded.price.list_amount,
            gst_rate=loaded.price.gst_rate,
            components=components,
        )

    async def list_products(self, exam_slug: str) -> list[ProductSummaryOut]:
        async with self._sessions() as session:
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
            if exam_id is None:
                raise NotFoundError("Exam not found.", code="exam_not_found")
            products = (
                await session.scalars(
                    select(Product)
                    .where(Product.exam_id == exam_id, Product.status == ProductStatus.ACTIVE)
                    .order_by(Product.display_order, Product.title)
                )
            ).all()
            out = []
            for product in products:
                price = await self._current_price(session, product.id)
                if price is None:
                    continue
                components = await self._components(session, product.id)
                described = await describe_components(session, components)
                out.append(self._summary(exam_slug, _Loaded(product, price, components), described))
            return out

    async def get_product(self, product_code: str) -> ProductOut:
        async with self._sessions() as session:
            loaded = await self._load_active(session, product_code)
            exam_slug = await session.scalar(
                select(Exam.slug).where(Exam.id == loaded.product.exam_id)
            )
            described = await describe_components(session, loaded.components)
            summary = self._summary(exam_slug or "", loaded, described)
            return ProductOut(
                **summary.model_dump(),
                description=loaded.product.description,
                validity_type=loaded.product.validity_type,
                validity_days=loaded.product.validity_days,
                valid_until=loaded.product.valid_until,
            )

    # ── owned entitlements / credit ──────────────────────────────────────────────────────────

    @staticmethod
    async def _owned_credits(
        session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID
    ) -> list[OwnedCredit]:
        rows = (
            await session.execute(
                select(
                    Entitlement.id,
                    Entitlement.entitlement_type,
                    Entitlement.course_id,
                    Entitlement.test_series_id,
                    Entitlement.source_order_item_id,
                ).where(
                    Entitlement.user_id == user_id,
                    Entitlement.exam_id == exam_id,
                    Entitlement.status == EntitlementStatus.ACTIVE,
                )
            )
        ).all()
        credits: list[OwnedCredit] = []
        for row in rows:
            paid = Decimal("0.00")
            if row.source_order_item_id is not None:
                paid = (
                    await session.scalar(
                        select(OrderItem.line_total).where(OrderItem.id == row.source_order_item_id)
                    )
                ) or Decimal("0.00")
            credits.append(
                OwnedCredit(
                    entitlement_id=row.id,
                    entitlement_type=row.entitlement_type,
                    paid_amount=paid,
                    course_id=row.course_id,
                    test_series_id=row.test_series_id,
                )
            )
        return credits

    @staticmethod
    def _component_specs(components: list[ProductComponent]) -> list[ComponentSpec]:
        return [
            ComponentSpec(c.entitlement_type, c.course_id, c.test_series_id) for c in components
        ]

    @staticmethod
    def _fully_owned(components: list[ComponentSpec], owned: list[OwnedCredit]) -> bool:
        return all(
            any(
                o.entitlement_type == c.entitlement_type
                and o.course_id == c.course_id
                and o.test_series_id == c.test_series_id
                for o in owned
            )
            for c in components
        )

    async def _quote(
        self, session: AsyncSession, user_id: uuid.UUID, loaded: _Loaded
    ) -> tuple[Quote, bool]:
        owned = await self._owned_credits(session, user_id, loaded.product.exam_id)
        specs = self._component_specs(loaded.components)
        quote = compute_quote(
            price_amount=loaded.price.amount,
            gst_rate=loaded.price.gst_rate,
            components=specs,
            owned=owned,
        )
        return quote, self._fully_owned(specs, owned)

    async def get_quote(self, user: User, product_code: str) -> QuoteOut:
        async with self._sessions() as session:
            loaded = await self._load_active(session, product_code)
            quote, already_owned = await self._quote(session, user.id, loaded)
            return QuoteOut(
                product_code=loaded.product.code,
                unit_price=quote.unit_price,
                discount=quote.discount,
                upgrade_credit=quote.upgrade_credit,
                line_total=quote.line_total,
                tax_amount=quote.tax_amount,
                gst_rate=quote.gst_rate,
                already_owned=already_owned,
                explanation=list(quote.explanation),
            )

    # ── orders ───────────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _order_out(order: Order, *, deduplicated: bool = False) -> OrderOut:
        return OrderOut(
            id=order.id,
            status=order.status,
            total_amount=order.total_amount,
            currency=order.currency,
            razorpay_key_id=None,
            razorpay_order_id=order.provider_order_id,
            amount_paise=to_paise(order.total_amount) if order.provider_order_id else None,
            created_at=order.created_at,
            deduplicated=deduplicated,
        )

    async def create_order(self, user: User, data: OrderCreateIn, idempotency_key: str) -> OrderOut:
        if not idempotency_key or len(idempotency_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise BadRequestError(
                "Send a non-empty Idempotency-Key header (at most 128 characters).",
                code="idempotency_key_required",
            )
        async with self._sessions() as session, session.begin():
            loaded = await self._load_active(session, data.product_code)
            quote, already_owned = await self._quote(session, user.id, loaded)
            if already_owned:
                raise ConflictError(
                    "You already have access to everything this product grants.",
                    code="already_owned",
                )
            order_id = uuid7()
            snapshot = {
                "code": loaded.product.code,
                "title": loaded.product.title,
                "components": [
                    {
                        "type": c.entitlement_type,
                        "course_id": str(c.course_id) if c.course_id else None,
                        "test_series_id": str(c.test_series_id) if c.test_series_id else None,
                    }
                    for c in loaded.components
                ],
            }
            inserted_order_id = await session.scalar(
                insert(Order)
                .values(
                    id=order_id,
                    user_id=user.id,
                    subtotal=quote.unit_price,
                    discount_total=quote.discount,
                    upgrade_credit_total=quote.upgrade_credit,
                    tax_total=quote.tax_amount,
                    total_amount=quote.line_total,
                    idempotency_key=idempotency_key,
                )
                .on_conflict_do_nothing(index_elements=[Order.user_id, Order.idempotency_key])
                .returning(Order.id)
            )
            deduplicated = inserted_order_id is None
            if deduplicated:
                order = await session.scalar(
                    select(Order).where(
                        Order.user_id == user.id, Order.idempotency_key == idempotency_key
                    )
                )
                assert order is not None  # noqa: S101 — the conflicting row must exist
            else:
                session.add(
                    OrderItem(
                        id=uuid7(),
                        order_id=order_id,
                        product_id=loaded.product.id,
                        product_snapshot=snapshot,
                        unit_price=quote.unit_price,
                        discount=quote.discount,
                        upgrade_credit=quote.upgrade_credit,
                        tax_amount=quote.tax_amount,
                        line_total=quote.line_total,
                        credited_entitlement_ids=list(quote.credited_entitlement_ids),
                    )
                )
                order = await session.get_one(Order, order_id)
                await session.flush()

        if order.status != OrderStatus.CREATED or order.provider_order_id is not None:
            return self._order_out(order, deduplicated=deduplicated)
        order = await self._open_with_provider(order)
        out = self._order_out(order, deduplicated=deduplicated)
        return out.model_copy(update={"razorpay_key_id": self._key_id})

    async def _open_with_provider(self, order: Order) -> Order:
        """tx2 of plan §11.2: call Razorpay with no transaction held, then record the provider
        order id. If Razorpay fails the order stays `created`; a retry (same Idempotency-Key)
        lands back here and tries again."""
        try:
            provider_order = await asyncio.to_thread(
                self._gateway.create_order,
                amount_paise=to_paise(order.total_amount),
                currency=order.currency,
                receipt=str(order.id),
                notes={"shikshag_order_id": str(order.id), "user_id": str(order.user_id)},
            )
        except PaymentGatewayError as exc:
            raise ConflictError(
                "Could not start the payment. Please try again.",
                code="payment_gateway_unavailable",
            ) from exc
        async with self._sessions() as session, session.begin():
            updated = await session.scalar(
                select(Order)
                .where(Order.id == order.id, Order.status == OrderStatus.CREATED)
                .with_for_update()
            )
            if updated is None:
                return await self._get_owned_order(order.user_id, order.id)
            updated.provider_order_id = str(provider_order["id"])
            updated.status = OrderStatus.PENDING_PAYMENT
            updated.expires_at = utcnow() + self._order_ttl
            await session.flush()
            await session.refresh(updated)
            return updated

    async def _get_owned_order(self, user_id: uuid.UUID, order_id: uuid.UUID) -> Order:
        async with self._sessions() as session:
            order = await session.scalar(
                select(Order).where(Order.id == order_id, Order.user_id == user_id)
            )
        if order is None:
            raise NotFoundError("Order not found.", code="order_not_found")
        return order

    async def list_orders(self, user: User, page: PageParams) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(Order)
            .where(Order.user_id == user.id)
            .order_by(Order.id.desc())
            .limit(page.limit + 1)
        )
        if after is not None:
            query = query.where(Order.id < after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda o: (o.id,)
        )
        return {
            "items": [self._order_out(o).model_dump(mode="json") for o in items],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def get_order(self, user: User, order_id: uuid.UUID) -> OrderDetailOut:
        async with self._sessions() as session:
            order = await session.scalar(
                select(Order).where(Order.id == order_id, Order.user_id == user.id)
            )
            if order is None:
                raise NotFoundError("Order not found.", code="order_not_found")
            items = (
                await session.scalars(select(OrderItem).where(OrderItem.order_id == order.id))
            ).all()
        base = self._order_out(order)
        return OrderDetailOut(
            **base.model_dump(),
            subtotal=order.subtotal,
            discount_total=order.discount_total,
            upgrade_credit_total=order.upgrade_credit_total,
            tax_total=order.tax_total,
            paid_at=order.paid_at,
            items=[
                OrderItemOut(
                    product_code=str(item.product_snapshot.get("code", "")),
                    product_title=str(item.product_snapshot.get("title", "")),
                    unit_price=item.unit_price,
                    discount=item.discount,
                    upgrade_credit=item.upgrade_credit,
                    tax_amount=item.tax_amount,
                    line_total=item.line_total,
                )
                for item in items
            ],
        )

    # ── payment ──────────────────────────────────────────────────────────────────────────────

    async def verify_payment(
        self, user: User, order_id: uuid.UUID, data: VerifyPaymentIn
    ) -> FulfillmentOut:
        order = await self._get_owned_order(user.id, order_id)
        if order.provider_order_id != data.razorpay_order_id:
            raise BadRequestError(
                "This payment doesn't belong to this order.", code="order_mismatch"
            )
        if not verify_payment_signature(
            razorpay_order_id=data.razorpay_order_id,
            razorpay_payment_id=data.razorpay_payment_id,
            razorpay_signature=data.razorpay_signature,
            key_secret=self._key_secret,
        ):
            raise BadRequestError("Invalid payment signature.", code="invalid_signature")
        try:
            payment = await asyncio.to_thread(self._gateway.fetch_payment, data.razorpay_payment_id)
        except PaymentGatewayError as exc:
            raise ConflictError(
                "Could not confirm the payment right now. It will be confirmed automatically "
                "shortly; check back in a minute.",
                code="payment_gateway_unavailable",
            ) from exc
        if payment.get("status") != "captured":
            fresh = await self._get_owned_order(user.id, order_id)
            return FulfillmentOut(order_id=order_id, status=fresh.status)
        fact = _payment_fact(payment)
        await fulfill_order(self._sessions, order_id, fact)
        fresh = await self._get_owned_order(user.id, order_id)
        return FulfillmentOut(order_id=order_id, status=fresh.status)

    # ── refunds ──────────────────────────────────────────────────────────────────────────────

    async def request_refund(
        self, user: User, order_id: uuid.UUID, data: RefundRequestIn
    ) -> RefundOut:
        async with self._sessions() as session, session.begin():
            order = await session.scalar(
                select(Order).where(Order.id == order_id, Order.user_id == user.id)
            )
            if order is None:
                raise NotFoundError("Order not found.", code="order_not_found")
            if order.status != OrderStatus.PAID:
                raise ConflictError("Only a paid order can be refunded.", code="not_refundable")
            assert order.paid_at is not None  # noqa: S101 — the DB check guarantees this
            if utcnow() - order.paid_at > self._refund_window:
                raise ConflictError(
                    f"The refund window ({self._refund_window.days} days) has passed.",
                    code="refund_window_expired",
                )
            existing = await session.scalar(
                select(Refund.id).where(
                    Refund.order_id == order.id,
                    Refund.status.in_([RefundStatus.REQUESTED, RefundStatus.PROCESSING]),
                )
            )
            if existing is not None:
                raise ConflictError(
                    "A refund is already pending for this order.", code="refund_pending"
                )
            payment = await session.scalar(
                select(Payment).where(
                    Payment.order_id == order.id, Payment.status == PaymentStatus.CAPTURED
                )
            )
            if payment is None:
                raise ConflictError("No captured payment found for this order.", code="no_payment")
            refund = Refund(
                id=uuid7(),
                order_id=order.id,
                payment_id=payment.id,
                amount=payment.amount,
                reason=data.reason,
                initiated_by=user.id,
            )
            session.add(refund)
            await session.flush()
            return RefundOut(
                id=refund.id,
                order_id=order.id,
                amount=refund.amount,
                reason=refund.reason,
                status=refund.status,
                created_at=refund.created_at,
                processed_at=refund.processed_at,
                note=refund.note,
            )

    # ── entitlements ─────────────────────────────────────────────────────────────────────────

    async def list_entitlements(self, user: User) -> list[EntitlementOut]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(Entitlement, Exam.slug, Exam.name)
                    .join(Exam, Exam.id == Entitlement.exam_id)
                    .where(
                        Entitlement.user_id == user.id,
                        Entitlement.status == EntitlementStatus.ACTIVE,
                    )
                    .order_by(Entitlement.starts_at.desc())
                )
            ).all()
            titles = await scope_titles(session, [e.Entitlement for e in rows])
        return [
            EntitlementOut(
                id=e.Entitlement.id,
                exam_slug=e.slug,
                exam_name=e.name,
                entitlement_type=e.Entitlement.entitlement_type,
                status=e.Entitlement.status,
                grant_source=e.Entitlement.grant_source,
                starts_at=e.Entitlement.starts_at,
                expires_at=e.Entitlement.expires_at,
                course_id=e.Entitlement.course_id,
                test_series_id=e.Entitlement.test_series_id,
                title=titles.get(e.Entitlement.id),
            )
            for e in rows
        ]

    async def get_exam_access(self, user: User, exam_slug: str) -> ExamAccessOut:
        async with self._sessions() as session:
            exam = await session.scalar(select(Exam).where(Exam.slug == exam_slug))
            if exam is None:
                raise NotFoundError("Exam not found.", code="exam_not_found")
            rows = (
                await session.scalars(
                    select(Entitlement).where(
                        Entitlement.user_id == user.id,
                        Entitlement.exam_id == exam.id,
                        Entitlement.status == EntitlementStatus.ACTIVE,
                    )
                )
            ).all()
            titles = await scope_titles(session, rows)
        return ExamAccessOut(
            exam_slug=exam_slug,
            entitlements=[
                EntitlementOut(
                    id=e.id,
                    exam_slug=exam_slug,
                    exam_name=exam.name,
                    entitlement_type=e.entitlement_type,
                    status=e.status,
                    grant_source=e.grant_source,
                    starts_at=e.starts_at,
                    expires_at=e.expires_at,
                    course_id=e.course_id,
                    test_series_id=e.test_series_id,
                    title=titles.get(e.id),
                )
                for e in rows
            ],
        )


def _payment_fact(payment: dict[str, Any]) -> PaymentFact:
    return PaymentFact(
        provider_payment_id=str(payment["id"]),
        provider_order_id=str(payment.get("order_id", "")),
        amount_paise=int(payment["amount"]),
        currency=str(payment.get("currency", "INR")),
        method=payment.get("method"),
        captured_at=epoch_to_datetime(payment.get("created_at")),
        raw=payment,
    )
