"""Register → activation email → set password (plan §8 rows 1-2)."""

import asyncio

from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.identity.models import AuthToken, User, UserConsent
from tests.helpers import STRONG_PASSWORD, Mailbox, bearer, register_and_activate, unique_email

Sessions = async_sessionmaker[AsyncSession]
REGISTER = "/api/v1/auth/register"
SET_PASSWORD = "/api/v1/auth/set-password"


async def _user(session_factory: Sessions, email: str) -> User | None:
    async with session_factory() as session:
        return await session.scalar(select(User).where(User.email == email))


async def test_register_sends_an_activation_link(
    client: AsyncClient, mailbox: Mailbox, session_factory: Sessions
) -> None:
    email = unique_email()
    # Exactly the payload the current frontend sends, including the ignored `role`.
    response = await client.post(
        REGISTER, json={"email": email, "full_name": "Asha Kumari", "role": "g_student"}
    )
    assert response.status_code == 202
    user = await _user(session_factory, email)
    assert user is not None
    assert (user.status, user.role, user.email_verified_at) == (
        "pending_verification",
        "student",
        None,
    )

    messages = await mailbox.deliver()
    assert [m.to for m in messages] == [email]
    assert "/set-password?token=" in messages[0].text
    async with session_factory() as session:
        stored = await session.scalar(select(AuthToken).where(AuthToken.user_id == user.id))
    assert stored is not None
    assert mailbox.last_token(email).encode() not in stored.token_hash  # only the digest is stored


async def test_client_cannot_choose_its_role(
    client: AsyncClient, session_factory: Sessions
) -> None:
    email = unique_email()
    await client.post(REGISTER, json={"email": email, "full_name": "Sneaky", "role": "admin"})
    user = await _user(session_factory, email)
    assert user is not None
    assert user.role == "student"


async def test_terms_acceptance_is_recorded_only_when_sent(
    client: AsyncClient, session_factory: Sessions
) -> None:
    with_terms, without_terms = unique_email(), unique_email()
    await client.post(REGISTER, json={"email": with_terms, "full_name": "A", "accept_terms": True})
    await client.post(REGISTER, json={"email": without_terms, "full_name": "B"})
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(User.email, UserConsent.consent_type).join(
                    UserConsent, UserConsent.user_id == User.id
                )
            )
        ).all()
    assert sorted(rows) == [(with_terms, "privacy"), (with_terms, "terms")]


async def test_declining_terms_is_rejected(client: AsyncClient) -> None:
    response = await client.post(
        REGISTER, json={"email": unique_email(), "full_name": "A", "accept_terms": False}
    )
    assert response.status_code == 422


async def test_activation_sets_the_password_and_signs_in(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    email = unique_email()
    tokens = await register_and_activate(client, mailbox, email, full_name="Asha Kumari")
    assert tokens["token_type"] == "bearer"
    assert tokens["user"]["email"] == email
    assert tokens["user"]["status"] == "active"
    assert tokens["user"]["email_verified"] is True
    assert tokens["user"]["has_password"] is True
    me = await client.get("/api/v1/auth/me", headers=bearer(tokens))
    assert me.status_code == 200
    assert me.json()["full_name"] == "Asha Kumari"


async def test_activation_link_works_once(client: AsyncClient, mailbox: Mailbox) -> None:
    email = unique_email()
    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    token = mailbox.last_token(email)
    first = await client.post(SET_PASSWORD, json={"token": token, "password": STRONG_PASSWORD})
    second = await client.post(SET_PASSWORD, json={"token": token, "password": STRONG_PASSWORD})
    assert first.status_code == 200
    assert second.status_code == 400
    assert second.json()["error"]["code"] == "invalid_or_expired_token"


async def test_expired_activation_link_is_rejected(
    client: AsyncClient, mailbox: Mailbox, session_factory: Sessions
) -> None:
    email = unique_email()
    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    async with session_factory() as session, session.begin():
        await session.execute(update(AuthToken).values(expires_at=utcnow()))
    response = await client.post(
        SET_PASSWORD, json={"token": mailbox.last_token(email), "password": STRONG_PASSWORD}
    )
    assert response.status_code == 400


async def test_weak_passwords_are_rejected_with_a_reason(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    email = unique_email()
    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    response = await client.post(
        SET_PASSWORD, json={"token": mailbox.last_token(email), "password": "password123"}
    )
    assert response.status_code == 422
    assert "too common" in response.json()["error"]["details"][0]["message"]
    assert "password123" not in response.text


async def test_concurrent_registrations_create_one_account_and_one_email(
    client: AsyncClient, mailbox: Mailbox, session_factory: Sessions
) -> None:
    email = unique_email()
    responses = await asyncio.gather(
        *(client.post(REGISTER, json={"email": email, "full_name": "Racer"}) for _ in range(20))
    )
    statuses = [r.status_code for r in responses]
    assert set(statuses) <= {202, 429}  # the per-email limit (5/hour) turns the rest away
    assert 1 <= statuses.count(202) <= 5
    async with session_factory() as session:
        users = await session.scalar(
            select(func.count()).select_from(User).where(User.email == email)
        )
    assert users == 1
    await mailbox.deliver()
    assert len(mailbox.messages_to(email)) == 1  # the cooldown collapses repeats into one email


async def test_concurrent_activation_consumes_the_link_once(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    email = unique_email()
    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    token = mailbox.last_token(email)
    responses = await asyncio.gather(
        *(
            client.post(SET_PASSWORD, json={"token": token, "password": STRONG_PASSWORD})
            for _ in range(20)
        )
    )
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200] + [400] * 19


async def test_registering_again_sends_a_fresh_link_and_kills_the_old_one(
    client: AsyncClient, mailbox: Mailbox, redis_client: Redis
) -> None:
    email = unique_email()
    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    old_token = mailbox.last_token(email)

    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    assert len(mailbox.messages_to(email)) == 1  # within the one-minute cooldown

    await redis_client.flushdb()  # let the cooldown lapse
    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    assert len(mailbox.messages_to(email)) == 2
    stale = await client.post(SET_PASSWORD, json={"token": old_token, "password": STRONG_PASSWORD})
    fresh = await client.post(
        SET_PASSWORD, json={"token": mailbox.last_token(email), "password": STRONG_PASSWORD}
    )
    assert (stale.status_code, fresh.status_code) == (400, 200)


async def test_registering_an_active_email_reveals_nothing_and_sends_nothing(
    client: AsyncClient, mailbox: Mailbox, redis_client: Redis
) -> None:
    email = unique_email()
    await register_and_activate(client, mailbox, email)
    await redis_client.flushdb()
    existing = await client.post(REGISTER, json={"email": email, "full_name": "Again"})
    brand_new = await client.post(REGISTER, json={"email": unique_email(), "full_name": "New"})
    assert existing.status_code == brand_new.status_code == 202
    assert existing.json() == brand_new.json()
    await mailbox.deliver()
    assert len(mailbox.messages_to(email)) == 1  # only the original activation email


async def test_resend_verification(
    client: AsyncClient, mailbox: Mailbox, redis_client: Redis
) -> None:
    email = unique_email()
    await client.post(REGISTER, json={"email": email, "full_name": "A"})
    await mailbox.deliver()
    await redis_client.flushdb()
    response = await client.post("/api/v1/auth/resend-verification", json={"email": email.upper()})
    assert response.status_code == 202
    await mailbox.deliver()
    assert len(mailbox.messages_to(email)) == 2
