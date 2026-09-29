"""Account emails and their outbox consumers.

The raw single-use token is minted here, in the worker, right before sending: it is never
stored in the outbox payload or anywhere else in the database (only its SHA-256 digest is).
Each attempt mints a fresh token and supersedes older unused ones, so if a retry sends a second
email, only the newest link works.
"""

import html
import uuid
from datetime import timedelta
from typing import Literal

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security import digest_token, new_opaque_token
from app.core.time import utcnow
from app.modules.identity.models import AuthToken, TokenPurpose, User, UserStatus
from app.platform.email import EmailMessage, EmailSender, PermanentEmailError
from app.platform.outbox import claim_message, is_processed, load_event

log = get_logger(__name__)

EmailKind = Literal["verification", "password_reset"]
Outcome = Literal["sent", "duplicate", "skipped", "rejected"]


def _layout(title: str, intro: str, link: str, cta: str, footer: str) -> str:
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:520px;margin:auto;'
        'color:#13211a">'
        f'<h2 style="color:#11734a">{html.escape(title)}</h2>'
        f"<p>{html.escape(intro)}</p>"
        f'<p><a href="{html.escape(link)}" style="display:inline-block;background:#11734a;'
        f'color:#fff;padding:12px 20px;border-radius:8px;text-decoration:none">{html.escape(cta)}</a></p>'
        f'<p style="font-size:13px;color:#5b6c62">{html.escape(footer)}</p>'
        f'<p style="font-size:12px;color:#5b6c62;word-break:break-all">{html.escape(link)}</p>'
        "</div>"
    )


def verification_email(to: str, full_name: str, link: str, ttl_hours: int) -> EmailMessage:
    first_name = full_name.split(" ")[0]
    intro = f"Hi {first_name}, welcome to Shikshag! Set your password to activate your account."
    footer = (
        f"This link works once and expires in {ttl_hours} hours. "
        "If you didn't create a Shikshag account, you can ignore this email."
    )
    return EmailMessage(
        to=to,
        subject="Activate your Shikshag account",
        text=f"{intro}\n\n{link}\n\n{footer}\n",
        html=_layout("Activate your account", intro, link, "Set your password", footer),
    )


def password_reset_email(to: str, full_name: str, link: str, ttl_minutes: int) -> EmailMessage:
    first_name = full_name.split(" ")[0]
    intro = f"Hi {first_name}, we received a request to reset your Shikshag password."
    footer = (
        f"This link works once and expires in {ttl_minutes} minutes. If you didn't ask for this, "
        "ignore this email; your password stays the same."
    )
    return EmailMessage(
        to=to,
        subject="Reset your Shikshag password",
        text=f"{intro}\n\n{link}\n\n{footer}\n",
        html=_layout("Reset your password", intro, link, "Choose a new password", footer),
    )


async def issue_email_token(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    purpose: TokenPurpose,
    ttl: timedelta,
    source_event_id: uuid.UUID | None,
) -> str:
    """Create a single-use token (digest stored) and supersede older open tokens of this purpose."""
    now = utcnow()
    await session.execute(
        update(AuthToken)
        .where(
            AuthToken.user_id == user_id,
            AuthToken.purpose == purpose.value,
            AuthToken.consumed_at.is_(None),
            AuthToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )
    raw = new_opaque_token()
    session.add(
        AuthToken(
            user_id=user_id,
            purpose=purpose.value,
            token_hash=digest_token(raw),
            expires_at=now + ttl,
            source_event_id=source_event_id,
        )
    )
    await session.flush()
    return raw


async def deliver_account_email(
    session_factory: async_sessionmaker[AsyncSession],
    sender: EmailSender,
    settings: Settings,
    event_id: uuid.UUID,
    kind: EmailKind,
) -> Outcome:
    consumer = f"identity.email.{kind}"
    async with session_factory() as session:
        if await is_processed(session, consumer=consumer, event_id=event_id):
            return "duplicate"

    message: EmailMessage | None = None
    async with session_factory() as session, session.begin():
        event = await load_event(session, event_id)
        user_id = uuid.UUID(str(event.payload["user_id"])) if event is not None else None
        user = await session.get(User, user_id) if user_id is not None else None
        if (
            user is not None
            and kind == "verification"
            and user.status == UserStatus.PENDING_VERIFICATION
        ):
            raw = await issue_email_token(
                session,
                user_id=user.id,
                purpose=TokenPurpose.VERIFY_EMAIL,
                ttl=timedelta(hours=settings.VERIFY_EMAIL_TOKEN_TTL_HOURS),
                source_event_id=event_id,
            )
            link = f"{settings.FRONTEND_URL}/set-password?token={raw}"
            message = verification_email(
                user.email, user.full_name, link, settings.VERIFY_EMAIL_TOKEN_TTL_HOURS
            )
        elif (
            user is not None
            and kind == "password_reset"
            and user.status
            in (
                UserStatus.PENDING_VERIFICATION,
                UserStatus.ACTIVE,
            )
        ):
            raw = await issue_email_token(
                session,
                user_id=user.id,
                purpose=TokenPurpose.RESET_PASSWORD,
                ttl=timedelta(minutes=settings.RESET_PASSWORD_TOKEN_TTL_MINUTES),
                source_event_id=event_id,
            )
            link = f"{settings.FRONTEND_URL}/reset-password?token={raw}"
            message = password_reset_email(
                user.email, user.full_name, link, settings.RESET_PASSWORD_TOKEN_TTL_MINUTES
            )
        if message is None:
            # Nothing to send any more (already activated, suspended, …): record and stop.
            await claim_message(session, consumer=consumer, event_id=event_id)
            return "skipped"

    outcome: Outcome = "sent"
    try:
        await sender.send(message)
    except PermanentEmailError as exc:
        log.error("identity.email_rejected", kind=kind, event_id=str(event_id), error=str(exc))
        outcome = "rejected"
    # TransientEmailError propagates: the task retries and mints a fresh link.
    async with session_factory() as session, session.begin():
        await claim_message(session, consumer=consumer, event_id=event_id)
    return outcome
