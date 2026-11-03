"""The order-receipt email and its outbox consumer (plan §11.2: `order.paid` → receipt email).
Follows the same idempotency shape as the identity module's account emails: check-then-send,
claim the delivery only after the send attempt so a crash before claiming is a safe retry."""

import html
import uuid
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.modules.commerce.models import Order, OrderItem
from app.modules.identity.models import User
from app.platform.email import EmailMessage, EmailSender, PermanentEmailError
from app.platform.outbox import claim_message, is_processed, load_event

log = get_logger(__name__)

Outcome = Literal["sent", "duplicate", "skipped", "rejected"]
_CONSUMER = "commerce.order_receipt_email"


def order_receipt_email(
    to: str, full_name: str, order: Order, items: list[OrderItem]
) -> EmailMessage:
    first_name = full_name.split(" ")[0]
    lines = "\n".join(
        f"- {item.product_snapshot.get('title', '')}: ₹{item.line_total}" for item in items
    )
    text = (
        f"Hi {first_name}, thanks for your purchase!\n\n"
        f"Order {order.id}\n{lines}\n\nTotal paid: ₹{order.total_amount}\n\n"
        "You can see this order any time in your Shikshag account under Orders."
    )
    return EmailMessage(
        to=to,
        subject="Your Shikshag order receipt",
        text=text,
        html=f'<pre style="font-family:Arial,Helvetica,sans-serif">{html.escape(text)}</pre>',
    )


async def _skip(session_factory: async_sessionmaker[AsyncSession], event_id: uuid.UUID) -> Outcome:
    async with session_factory() as session, session.begin():
        await claim_message(session, consumer=_CONSUMER, event_id=event_id)
    return "skipped"


async def deliver_order_receipt(
    session_factory: async_sessionmaker[AsyncSession], sender: EmailSender, event_id: uuid.UUID
) -> Outcome:
    async with session_factory() as session:
        if await is_processed(session, consumer=_CONSUMER, event_id=event_id):
            return "duplicate"

    async with session_factory() as session:
        event = await load_event(session, event_id)
        order = (
            await session.get(Order, uuid.UUID(str(event.payload["order_id"])))
            if event is not None
            else None
        )
        if order is None:
            message = None
        else:
            user = await session.get(User, order.user_id)
            if user is None:
                message = None
            else:
                items = list(
                    await session.scalars(select(OrderItem).where(OrderItem.order_id == order.id))
                )
                message = order_receipt_email(user.email, user.full_name, order, items)
    if message is None:
        return await _skip(session_factory, event_id)

    outcome: Outcome = "sent"
    try:
        await sender.send(message)
    except PermanentEmailError as exc:
        log.error("commerce.receipt_email_rejected", event_id=str(event_id), error=str(exc))
        outcome = "rejected"
    # TransientEmailError propagates: the task retries and resends the same receipt.
    async with session_factory() as session, session.begin():
        await claim_message(session, consumer=_CONSUMER, event_id=event_id)
    return outcome
