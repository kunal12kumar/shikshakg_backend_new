"""Staff commerce administration: products, prices, orders, refunds and entitlement grants.
Every write is audited in the same transaction (plan §9)."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.core.time import utcnow
from app.db.errors import CHECK_VIOLATION, EXCLUSION_VIOLATION, UNIQUE_VIOLATION, violation
from app.modules.assessments.models import TestSeries
from app.modules.catalog.models import Exam
from app.modules.commerce.contents import describe_components
from app.modules.commerce.events import publish_entitlement_changed
from app.modules.commerce.models import (
    Entitlement,
    EntitlementStatus,
    GrantSource,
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
    ValidityType,
)
from app.modules.commerce.pricing import to_paise
from app.modules.commerce.schemas import (
    EntitlementAdminOut,
    EntitlementGrantIn,
    EntitlementRevokeIn,
    OrderAdminOut,
    OrderItemOut,
    OrderOut,
    PriceCreateIn,
    ProductAdminOut,
    ProductCreateIn,
    ProductUpdateIn,
    RefundAdminOut,
    RefundProcessIn,
    RefundRejectIn,
)
from app.modules.courses.models import Course
from app.modules.identity.models import User
from app.platform.audit import record_admin_action
from app.platform.payments import PaymentGateway, PaymentGatewayError

_REFUND_TERMINAL = frozenset({RefundStatus.PROCESSED, RefundStatus.FAILED})


class CommerceAdminService:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], gateway: PaymentGateway
    ) -> None:
        self._sessions = session_factory
        self._gateway = gateway

    async def _write[T](self, work: Callable[[AsyncSession], Awaitable[T]]) -> T:
        try:
            async with self._sessions() as session, session.begin():
                return await work(session)
        except IntegrityError as exc:
            v = violation(exc)
            if v.sqlstate in (UNIQUE_VIOLATION, EXCLUSION_VIOLATION):
                raise ConflictError(
                    "That already exists or overlaps an existing one.",
                    code="duplicate",
                    details={"constraint": v.constraint},
                ) from exc
            if v.sqlstate == CHECK_VIOLATION:
                raise ConflictError(
                    "That would break a data rule.",
                    code="constraint_violation",
                    details={"constraint": v.constraint},
                ) from exc
            raise

    # ── products & prices ────────────────────────────────────────────────────────────────────

    async def _product_out(self, session: AsyncSession, product: Product) -> ProductAdminOut:
        exam_slug = await session.scalar(select(Exam.slug).where(Exam.id == product.exam_id))
        price = await session.scalar(
            select(ProductPrice)
            .where(ProductPrice.product_id == product.id)
            .order_by(ProductPrice.valid_from.desc())
            .limit(1)
        )
        components = (
            await session.scalars(
                select(ProductComponent).where(ProductComponent.product_id == product.id)
            )
        ).all()
        return ProductAdminOut(
            id=product.id,
            code=product.code,
            exam_slug=exam_slug or "",
            product_type=product.product_type,
            title=product.title,
            description=product.description,
            display_order=product.display_order,
            status=product.status,
            validity_type=product.validity_type,
            validity_days=product.validity_days,
            valid_until=product.valid_until,
            price=price.amount if price else Decimal("0.00"),
            list_price=price.list_amount if price else None,
            gst_rate=price.gst_rate if price else Decimal("0.00"),
            price_valid_from=price.valid_from if price else None,
            price_valid_to=price.valid_to if price else None,
            components=await describe_components(session, components),
        )

    @staticmethod
    async def _check_components(session: AsyncSession, exam: Exam, data: ProductCreateIn) -> None:
        """Every named course or series must exist and belong to this product's exam."""
        for c in data.components:
            if c.course_id is not None:
                owner = await session.scalar(select(Course.exam_id).where(Course.id == c.course_id))
                if owner != exam.id:
                    raise BadRequestError(
                        "A selected course does not belong to this exam.", code="component_invalid"
                    )
            if c.test_series_id is not None:
                owner = await session.scalar(
                    select(TestSeries.exam_id).where(TestSeries.id == c.test_series_id)
                )
                if owner != exam.id:
                    raise BadRequestError(
                        "A selected test series does not belong to this exam.",
                        code="component_invalid",
                    )

    async def create_product(self, actor: uuid.UUID, data: ProductCreateIn) -> ProductAdminOut:
        async def work(session: AsyncSession) -> ProductAdminOut:
            exam = await session.scalar(select(Exam).where(Exam.slug == data.exam_slug))
            if exam is None:
                raise NotFoundError("Exam not found.", code="exam_not_found")
            assert data.product_type is not None  # noqa: S101 — filled in by the schema
            product_type = data.product_type
            await self._check_components(session, exam, data)
            product = Product(
                id=uuid7(),
                code=data.code,
                exam_id=exam.id,
                product_type=product_type.value,
                title=data.title,
                description=data.description,
                validity_type=data.validity_type.value,
                validity_days=data.validity_days,
                valid_until=data.valid_until,
                display_order=data.display_order,
                created_by=actor,
            )
            session.add(product)
            await session.flush()
            session.add_all(
                ProductComponent(
                    id=uuid7(),
                    product_id=product.id,
                    entitlement_type=c.entitlement_type.value,
                    course_id=c.course_id,
                    test_series_id=c.test_series_id,
                )
                for c in data.components
            )
            session.add(
                ProductPrice(
                    id=uuid7(),
                    product_id=product.id,
                    amount=data.amount,
                    list_amount=data.list_amount,
                    gst_rate=data.gst_rate,
                    created_by=actor,
                )
            )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="commerce.product_created",
                entity_type="product",
                entity_id=product.id,
                after={
                    "code": product.code,
                    "exam_slug": data.exam_slug,
                    "amount": str(data.amount),
                },
            )
            await session.refresh(product)
            return await self._product_out(session, product)

        return await self._write(work)

    @staticmethod
    async def _product_by_code(session: AsyncSession, code: str, *, lock: bool = False) -> Product:
        query = select(Product).where(Product.code == code.upper())
        if lock:
            query = query.with_for_update()
        product = await session.scalar(query)
        if product is None:
            raise NotFoundError("Product not found.", code="product_not_found")
        return product

    async def get_product(self, code: str) -> ProductAdminOut:
        async with self._sessions() as session:
            return await self._product_out(session, await self._product_by_code(session, code))

    async def list_products(
        self, page: PageParams, *, exam_slug: str | None, status: ProductStatus | None
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(Product).order_by(Product.id.desc()).limit(page.limit + 1)
        async with self._sessions() as session:
            if exam_slug is not None:
                exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
                query = query.where(Product.exam_id == exam_id)
            if status is not None:
                query = query.where(Product.status == status)
            if after is not None:
                query = query.where(Product.id < after)
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda p: (p.id,)
            )
            out = [(await self._product_out(session, p)).model_dump(mode="json") for p in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def update_product(
        self, actor: uuid.UUID, code: str, data: ProductUpdateIn
    ) -> ProductAdminOut:
        changes = data.model_dump(exclude_unset=True)
        if not changes:
            raise BadRequestError("Nothing to change.", code="empty_update")

        async def work(session: AsyncSession) -> ProductAdminOut:
            product = await self._product_by_code(session, code, lock=True)
            before = {k: getattr(product, k) for k in changes}
            for key, value in changes.items():
                setattr(product, key, value.value if hasattr(value, "value") else value)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="commerce.product_updated",
                entity_type="product",
                entity_id=product.id,
                before={k: str(v) for k, v in before.items()},
                after=data.model_dump(mode="json", exclude_unset=True),
            )
            await session.refresh(product)
            return await self._product_out(session, product)

        return await self._write(work)

    async def set_price(self, actor: uuid.UUID, code: str, data: PriceCreateIn) -> ProductAdminOut:
        """A price is never edited: the current one's `valid_to` is closed at the new price's
        `valid_from`, and a fresh row starts there (plan §7.2: versioned by validity range)."""

        async def work(session: AsyncSession) -> ProductAdminOut:
            product = await self._product_by_code(session, code, lock=True)
            starts = data.valid_from or utcnow()
            current = await session.scalar(
                select(ProductPrice)
                .where(ProductPrice.product_id == product.id, ProductPrice.valid_to.is_(None))
                .order_by(ProductPrice.valid_from.desc())
                .limit(1)
            )
            if current is not None:
                if starts <= current.valid_from:
                    raise BadRequestError(
                        "The new price must start after the current one.", code="invalid_valid_from"
                    )
                current.valid_to = starts
            session.add(
                ProductPrice(
                    id=uuid7(),
                    product_id=product.id,
                    amount=data.amount,
                    list_amount=data.list_amount,
                    gst_rate=data.gst_rate,
                    valid_from=starts,
                    created_by=actor,
                )
            )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="commerce.price_set",
                entity_type="product",
                entity_id=product.id,
                after={"amount": str(data.amount), "valid_from": starts.isoformat()},
            )
            await session.refresh(product)
            return await self._product_out(session, product)

        return await self._write(work)

    # ── orders (admin view) ──────────────────────────────────────────────────────────────────

    async def _order_admin_out(self, session: AsyncSession, order: Order) -> OrderAdminOut:
        user_email = await session.scalar(select(User.email).where(User.id == order.user_id))
        items = (
            await session.scalars(select(OrderItem).where(OrderItem.order_id == order.id))
        ).all()
        base = OrderOut(
            id=order.id,
            status=order.status,
            total_amount=order.total_amount,
            currency=order.currency,
            razorpay_key_id=None,
            razorpay_order_id=order.provider_order_id,
            amount_paise=None,
            created_at=order.created_at,
        )
        return OrderAdminOut(
            **base.model_dump(),
            subtotal=order.subtotal,
            discount_total=order.discount_total,
            upgrade_credit_total=order.upgrade_credit_total,
            tax_total=order.tax_total,
            paid_at=order.paid_at,
            user_id=order.user_id,
            user_email=user_email or "",
            idempotency_key=order.idempotency_key,
            provider_order_id=order.provider_order_id,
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

    async def list_orders(
        self, page: PageParams, *, user_email: str | None, status: OrderStatus | None
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(Order).order_by(Order.id.desc()).limit(page.limit + 1)
        async with self._sessions() as session:
            if user_email is not None:
                user_id = await session.scalar(select(User.id).where(User.email == user_email))
                query = query.where(Order.user_id == user_id)
            if status is not None:
                query = query.where(Order.status == status)
            if after is not None:
                query = query.where(Order.id < after)
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda o: (o.id,)
            )
            out = [(await self._order_admin_out(session, o)).model_dump(mode="json") for o in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def get_order(self, order_id: uuid.UUID) -> OrderAdminOut:
        async with self._sessions() as session:
            order = await session.get(Order, order_id)
            if order is None:
                raise NotFoundError("Order not found.", code="order_not_found")
            return await self._order_admin_out(session, order)

    # ── refunds ──────────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _refund_out(refund: Refund) -> RefundAdminOut:
        return RefundAdminOut(
            id=refund.id,
            order_id=refund.order_id,
            amount=refund.amount,
            reason=refund.reason,
            status=refund.status,
            created_at=refund.created_at,
            processed_at=refund.processed_at,
            note=refund.note,
            payment_id=refund.payment_id,
            initiated_by=refund.initiated_by,
            processed_by=refund.processed_by,
        )

    async def list_refund_requests(
        self, page: PageParams, *, status: RefundStatus
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(Refund).where(Refund.status == status).order_by(Refund.id).limit(page.limit + 1)
        )
        if after is not None:
            query = query.where(Refund.id > after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
        items, next_cursor, has_more = build_page(
            rows, limit=page.limit, cursor_key=lambda r: (r.id,)
        )
        return {
            "items": [self._refund_out(r).model_dump(mode="json") for r in items],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def process_refund(
        self, actor: uuid.UUID, refund_id: uuid.UUID, data: RefundProcessIn
    ) -> RefundAdminOut:
        """Two transactions around the Razorpay call (plan §11.4, §8 #8): the first locks the
        payment, checks the running refund total against what was captured, and claims the
        refund by moving it to `processing`; the second records the provider's confirmation and
        only then updates payment/order status and (on a full refund) revokes entitlements."""
        async with self._sessions() as session, session.begin():
            refund = await session.scalar(
                select(Refund).where(Refund.id == refund_id).with_for_update()
            )
            if refund is None:
                raise NotFoundError("Refund request not found.", code="refund_not_found")
            if refund.status != RefundStatus.REQUESTED:
                raise ConflictError(
                    "This refund isn't awaiting processing.", code="refund_not_pending"
                )
            payment = await session.scalar(
                select(Payment).where(Payment.id == refund.payment_id).with_for_update()
            )
            if payment is None:  # pragma: no cover — FK guarantees this
                raise ConflictError("The original payment is missing.", code="payment_missing")
            already_refunded = (
                await session.scalar(
                    select(func.coalesce(func.sum(Refund.amount), 0)).where(
                        Refund.payment_id == payment.id, Refund.status == RefundStatus.PROCESSED
                    )
                )
            ) or 0
            amount = data.amount if data.amount is not None else payment.amount - already_refunded
            if amount <= 0 or already_refunded + amount > payment.amount:
                raise ConflictError(
                    "That amount exceeds what's left to refund on this payment.",
                    code="refund_exceeds_captured",
                    details={
                        "captured": str(payment.amount),
                        "already_refunded": str(already_refunded),
                    },
                )
            refund.amount = amount
            refund.status = RefundStatus.PROCESSING
            await session.flush()
            provider_payment_id = payment.provider_payment_id
            full_refund = already_refunded + amount >= payment.amount

        try:
            provider_refund = await asyncio.to_thread(
                self._gateway.create_refund,
                provider_payment_id,
                amount_paise=None if full_refund else to_paise(amount),
                notes={"shikshag_refund_id": str(refund_id)},
            )
        except PaymentGatewayError as exc:
            async with self._sessions() as session, session.begin():
                refund = await session.get_one(Refund, refund_id)
                refund.status = RefundStatus.FAILED
                refund.note = f"Razorpay error: {exc}"[:500]
            raise ConflictError(
                "Razorpay could not process this refund. It has been marked failed; retry by "
                "requesting a new one.",
                code="payment_gateway_unavailable",
            ) from exc

        async with self._sessions() as session, session.begin():
            refund = await session.get_one(Refund, refund_id)
            refund.status = RefundStatus.PROCESSED
            refund.provider_refund_id = str(provider_refund.get("id") or "")
            refund.processed_by = actor
            refund.processed_at = utcnow()
            refund.note = data.note
            payment = await session.get_one(Payment, refund.payment_id)
            payment.status = (
                PaymentStatus.REFUNDED if full_refund else PaymentStatus.PARTIALLY_REFUNDED
            )
            order = await session.get_one(Order, refund.order_id)
            order.status = OrderStatus.REFUNDED if full_refund else OrderStatus.PARTIALLY_REFUNDED
            if full_refund:
                await session.execute(
                    update(Entitlement)
                    .where(
                        Entitlement.source_order_id == order.id,
                        Entitlement.status == EntitlementStatus.ACTIVE,
                    )
                    .values(
                        status=EntitlementStatus.REFUNDED,
                        revoked_at=utcnow(),
                        revoke_reason="Order refunded in full",
                    )
                    .execution_options(synchronize_session=False)
                )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="commerce.refund_processed",
                entity_type="refund",
                entity_id=refund_id,
                after={"amount": str(amount), "full_refund": full_refund},
            )
            await session.refresh(refund)
            return self._refund_out(refund)

    async def reject_refund(
        self, actor: uuid.UUID, refund_id: uuid.UUID, data: RefundRejectIn
    ) -> RefundAdminOut:
        async def work(session: AsyncSession) -> RefundAdminOut:
            refund = await session.scalar(
                select(Refund).where(
                    Refund.id == refund_id, Refund.status == RefundStatus.REQUESTED
                )
            )
            if refund is None:
                existing = await session.get(Refund, refund_id)
                if existing is None:
                    raise NotFoundError("Refund request not found.", code="refund_not_found")
                raise ConflictError(
                    "This refund isn't awaiting a decision.", code="refund_not_pending"
                )
            refund.status = RefundStatus.REJECTED
            refund.note = data.note
            refund.processed_by = actor
            refund.processed_at = utcnow()
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="commerce.refund_rejected",
                entity_type="refund",
                entity_id=refund_id,
                after={"note": data.note},
            )
            return self._refund_out(refund)

        return await self._write(work)

    # ── entitlements ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    async def _entitlement_out(
        session: AsyncSession, entitlement: Entitlement
    ) -> EntitlementAdminOut:
        exam = await session.get_one(Exam, entitlement.exam_id)
        user_email = await session.scalar(select(User.email).where(User.id == entitlement.user_id))
        product_code = await session.scalar(
            select(Product.code).where(Product.id == entitlement.product_id)
        )
        return EntitlementAdminOut(
            id=entitlement.id,
            exam_slug=exam.slug,
            exam_name=exam.name,
            entitlement_type=entitlement.entitlement_type,
            status=entitlement.status,
            grant_source=entitlement.grant_source,
            starts_at=entitlement.starts_at,
            expires_at=entitlement.expires_at,
            user_id=entitlement.user_id,
            user_email=user_email or "",
            product_code=product_code,
            revoked_at=entitlement.revoked_at,
            revoke_reason=entitlement.revoke_reason,
            superseded_by=entitlement.superseded_by,
        )

    async def grant_entitlement(
        self, actor: uuid.UUID, data: EntitlementGrantIn
    ) -> list[EntitlementAdminOut]:
        async def work(session: AsyncSession) -> list[EntitlementAdminOut]:
            user = await session.scalar(select(User).where(User.email == data.user_email))
            if user is None:
                raise NotFoundError("No user with this email.", code="user_not_found")
            product = await self._product_by_code(session, data.product_code)
            components = (
                await session.scalars(
                    select(ProductComponent).where(ProductComponent.product_id == product.id)
                )
            ).all()
            if not components:
                raise ConflictError(
                    "This product has no components to grant.", code="no_components"
                )
            expires_at = None
            if data.validity_days is not None:
                expires_at = utcnow() + timedelta(days=data.validity_days)
            elif product.validity_type == ValidityType.FIXED_DAYS:
                assert product.validity_days is not None  # noqa: S101 — DB check guarantees it
                expires_at = utcnow() + timedelta(days=product.validity_days)
            else:
                expires_at = product.valid_until
            granted = []
            for component in components:
                existing = await session.scalar(
                    select(Entitlement.id).where(
                        Entitlement.user_id == user.id,
                        Entitlement.exam_id == product.exam_id,
                        Entitlement.entitlement_type == component.entitlement_type,
                        Entitlement.course_id == component.course_id,
                        Entitlement.test_series_id == component.test_series_id,
                        Entitlement.status == EntitlementStatus.ACTIVE,
                    )
                )
                if existing is not None:
                    raise ConflictError(
                        f"The user already has active {component.entitlement_type} access for this exam.",
                        code="already_owned",
                    )
                entitlement = Entitlement(
                    id=uuid7(),
                    user_id=user.id,
                    exam_id=product.exam_id,
                    entitlement_type=component.entitlement_type,
                    course_id=component.course_id,
                    test_series_id=component.test_series_id,
                    product_id=product.id,
                    grant_source=GrantSource.ADMIN_GRANT,
                    expires_at=expires_at,
                    granted_by=actor,
                )
                session.add(entitlement)
                granted.append(entitlement)
            await session.flush()
            await publish_entitlement_changed(session, user.id)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="commerce.entitlement_granted",
                entity_type="user",
                entity_id=user.id,
                after={"product_code": product.code, "reason": data.reason},
            )
            return [await self._entitlement_out(session, e) for e in granted]

        return await self._write(work)

    async def revoke_entitlement(
        self, actor: uuid.UUID, entitlement_id: uuid.UUID, data: EntitlementRevokeIn
    ) -> EntitlementAdminOut:
        async def work(session: AsyncSession) -> EntitlementAdminOut:
            entitlement = await session.scalar(
                select(Entitlement).where(
                    Entitlement.id == entitlement_id, Entitlement.status == EntitlementStatus.ACTIVE
                )
            )
            if entitlement is None:
                if await session.get(Entitlement, entitlement_id) is None:
                    raise NotFoundError("Entitlement not found.", code="entitlement_not_found")
                raise ConflictError("This entitlement isn't active.", code="not_active")
            entitlement.status = EntitlementStatus.REVOKED
            entitlement.revoked_at = utcnow()
            entitlement.revoke_reason = data.reason
            await session.flush()
            await publish_entitlement_changed(session, entitlement.user_id)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="commerce.entitlement_revoked",
                entity_type="entitlement",
                entity_id=entitlement_id,
                after={"reason": data.reason},
            )
            return await self._entitlement_out(session, entitlement)

        return await self._write(work)

    async def list_entitlements(
        self, page: PageParams, *, user_email: str | None, exam_slug: str | None
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(Entitlement).order_by(Entitlement.id.desc()).limit(page.limit + 1)
        async with self._sessions() as session:
            if user_email is not None:
                user_id = await session.scalar(select(User.id).where(User.email == user_email))
                query = query.where(Entitlement.user_id == user_id)
            if exam_slug is not None:
                exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
                query = query.where(Entitlement.exam_id == exam_id)
            if after is not None:
                query = query.where(Entitlement.id < after)
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda e: (e.id,)
            )
            out = [(await self._entitlement_out(session, e)).model_dump(mode="json") for e in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}
