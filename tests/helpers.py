"""Shared test utilities: fake Google ID tokens, a capturing email sender, and account shortcuts."""

import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.time import utcnow
from app.modules.identity.emails import deliver_account_email
from app.platform.email import EmailMessage
from app.platform.outbox.models import OutboxEvent

GOOGLE_CLIENT_IDS = [
    "test-web-client.apps.googleusercontent.com",
    "test-second-client.apps.googleusercontent.com",
]
STRONG_PASSWORD = "correct-horse-battery-staple"
_TOKEN_IN_LINK = re.compile(r"token=([A-Za-z0-9_\-]+)")


def new_rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def google_token(key: rsa.RSAPrivateKey, **overrides: Any) -> str:
    """A Google-style ID token signed with `key`. Override any claim; pass None to drop it."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": "https://accounts.google.com",
        "aud": GOOGLE_CLIENT_IDS[0],
        "sub": "google-sub-1",
        "email": "aspirant@gmail.com",
        "email_verified": True,
        "name": "Asha Kumari",
        "picture": "https://example.com/avatar.png",
        "iat": now,
        "exp": now + 3600,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})


@dataclass
class FakeEmailSender:
    messages: list[EmailMessage] = field(default_factory=list)

    async def send(self, message: EmailMessage) -> None:
        self.messages.append(message)


@dataclass
class Mailbox:
    """Plays the worker's role: delivers pending account-email events through a fake sender."""

    session_factory: async_sessionmaker[AsyncSession]
    settings: Settings
    sender: FakeEmailSender = field(default_factory=FakeEmailSender)

    async def deliver(self) -> list[EmailMessage]:
        async with self.session_factory() as session:
            events = (
                await session.execute(
                    select(OutboxEvent.id, OutboxEvent.event_type)
                    .where(
                        OutboxEvent.event_type.in_(
                            [
                                "identity.verification_email_requested",
                                "identity.password_reset_requested",
                            ]
                        ),
                        OutboxEvent.dispatched_at.is_(None),
                    )
                    .order_by(OutboxEvent.id)
                )
            ).all()
        for event_id, event_type in events:
            kind = "verification" if "verification" in event_type else "password_reset"
            await deliver_account_email(
                self.session_factory, self.sender, self.settings, event_id, kind
            )
            async with self.session_factory() as session, session.begin():
                await session.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id == event_id)
                    .values(dispatched_at=utcnow())
                )
        return self.sender.messages

    def messages_to(self, email: str) -> list[EmailMessage]:
        return [m for m in self.sender.messages if m.to == email]

    def last_token(self, email: str) -> str:
        messages = self.messages_to(email)
        assert messages, f"no email was sent to {email}"
        match = _TOKEN_IN_LINK.search(messages[-1].text)
        assert match is not None
        return match.group(1)


async def register_and_activate(
    client: AsyncClient,
    mailbox: Mailbox,
    email: str,
    *,
    password: str = STRONG_PASSWORD,
    full_name: str = "Test Aspirant",
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/auth/register", json={"full_name": full_name, "email": email}
    )
    assert response.status_code == 202, response.text
    await mailbox.deliver()
    activated = await client.post(
        "/api/v1/auth/set-password", json={"token": mailbox.last_token(email), "password": password}
    )
    assert activated.status_code == 200, activated.text
    body: dict[str, Any] = activated.json()
    return body


def bearer(tokens: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def unique_email(prefix: str = "student") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"
