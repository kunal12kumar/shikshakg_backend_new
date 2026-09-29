"""Login, refresh-token rotation and reuse detection, logout, token security (plan §8 row 3)."""

import asyncio
from datetime import timedelta
from typing import Any

import jwt
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.security import digest_token
from app.core.time import utcnow
from app.modules.identity.models import AuthSession, User
from tests.helpers import STRONG_PASSWORD, Mailbox, bearer, register_and_activate, unique_email

Sessions = async_sessionmaker[AsyncSession]
LOGIN = "/api/v1/auth/login"
REFRESH = "/api/v1/auth/refresh"
ME = "/api/v1/users/me"


async def _login(
    client: AsyncClient, email: str, password: str = STRONG_PASSWORD
) -> dict[str, Any]:
    response = await client.post(LOGIN, json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_login_returns_tokens_and_the_user(client: AsyncClient, mailbox: Mailbox) -> None:
    email = unique_email()
    await register_and_activate(client, mailbox, email)
    tokens = await _login(client, email.upper())  # emails are case-insensitive
    assert tokens["user"]["email"] == email
    assert tokens["expires_in"] == 15 * 60
    assert (await client.get(ME, headers=bearer(tokens))).status_code == 200


async def test_wrong_password_and_unknown_email_look_identical(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    email = unique_email()
    await register_and_activate(client, mailbox, email)
    wrong = await client.post(LOGIN, json={"email": email, "password": "not-the-password"})
    unknown = await client.post(
        LOGIN, json={"email": unique_email(), "password": "not-the-password"}
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]
    assert wrong.json()["error"]["code"] == unknown.json()["error"]["code"] == "invalid_credentials"


async def test_per_email_login_limit(client: AsyncClient, mailbox: Mailbox) -> None:
    email = unique_email()
    await register_and_activate(client, mailbox, email)
    statuses = [
        (await client.post(LOGIN, json={"email": email, "password": "guess-number-x"})).status_code
        for _ in range(11)
    ]
    assert statuses == [401] * 10 + [429]
    blocked = await client.post(LOGIN, json={"email": email, "password": STRONG_PASSWORD})
    assert blocked.status_code == 429  # even the right password waits out the window
    assert int(blocked.headers["Retry-After"]) >= 1


async def test_suspension_takes_effect_immediately(
    client: AsyncClient, mailbox: Mailbox, session_factory: Sessions
) -> None:
    email = unique_email()
    tokens = await register_and_activate(client, mailbox, email)
    async with session_factory() as session, session.begin():
        await session.execute(update(User).where(User.email == email).values(status="suspended"))
    assert (await client.get(ME, headers=bearer(tokens))).status_code == 401  # live token rejected
    login = await client.post(LOGIN, json={"email": email, "password": STRONG_PASSWORD})
    assert login.status_code == 403
    assert login.json()["error"]["code"] == "account_suspended"


async def test_refresh_rotates_the_pair(client: AsyncClient, student: dict[str, Any]) -> None:
    response = await client.post(REFRESH, json={"refresh_token": student["refresh_token"]})
    assert response.status_code == 200
    rotated = response.json()
    assert rotated["refresh_token"] != student["refresh_token"]
    assert (await client.get(ME, headers=bearer(rotated))).status_code == 200


async def test_rotated_token_reused_within_grace_is_allowed(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    first = await client.post(REFRESH, json={"refresh_token": student["refresh_token"]})
    again = await client.post(REFRESH, json={"refresh_token": student["refresh_token"]})
    assert (first.status_code, again.status_code) == (200, 200)  # two tabs raced


async def test_rotated_token_reused_after_grace_revokes_the_family(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    rotated = (await client.post(REFRESH, json={"refresh_token": student["refresh_token"]})).json()
    # Pretend the rotation happened long ago, so a replay now looks like a stolen token.
    async with session_factory() as session, session.begin():
        await session.execute(
            update(AuthSession)
            .where(AuthSession.refresh_token_hash == digest_token(student["refresh_token"]))
            .values(revoked_at=utcnow() - timedelta(minutes=5))
        )
    replay = await client.post(REFRESH, json={"refresh_token": student["refresh_token"]})
    assert replay.status_code == 401
    # Every session in the family is gone, including the legitimate latest one.
    assert (
        await client.post(REFRESH, json={"refresh_token": rotated["refresh_token"]})
    ).status_code == 401
    latest_access = await client.get(ME, headers=bearer(rotated))
    assert latest_access.status_code == 401
    assert latest_access.json()["error"]["code"] == "session_revoked"


async def test_concurrent_refreshes_stay_in_one_family(
    client: AsyncClient, student: dict[str, Any], session_factory: Sessions
) -> None:
    responses = await asyncio.gather(
        *(client.post(REFRESH, json={"refresh_token": student["refresh_token"]}) for _ in range(20))
    )
    assert [r.status_code for r in responses] == [200] * 20
    async with session_factory() as session:
        families = await session.scalar(
            select(func.count(func.distinct(AuthSession.family_id))).where(
                AuthSession.user_id == student["user"]["id"]
            )
        )
    assert families == 1


async def test_unknown_or_garbage_refresh_tokens_fail(client: AsyncClient) -> None:
    response = await client.post(REFRESH, json={"refresh_token": "x" * 43})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_refresh_token"


async def test_logout_ends_the_session_immediately(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    response = await client.post(
        "/api/v1/auth/logout",
        headers=bearer(student),
        json={"refresh_token": student["refresh_token"]},
    )
    assert response.status_code == 204
    assert (
        await client.get(ME, headers=bearer(student))
    ).status_code == 401  # before the JWT expires
    assert (
        await client.post(REFRESH, json={"refresh_token": student["refresh_token"]})
    ).status_code == 401


async def test_logout_all_ends_every_session(client: AsyncClient, mailbox: Mailbox) -> None:
    email = unique_email()
    phone = await register_and_activate(client, mailbox, email)
    laptop = await _login(client, email)
    assert (await client.post("/api/v1/auth/logout-all", headers=bearer(laptop))).status_code == 204
    assert (await client.get(ME, headers=bearer(phone))).status_code == 401
    assert (
        await client.post(REFRESH, json={"refresh_token": phone["refresh_token"]})
    ).status_code == 401


async def test_protected_routes_reject_missing_and_forged_tokens(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    missing = await client.get(ME)
    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    claims = jwt.decode(student["access_token"], options={"verify_signature": False})
    forged = jwt.encode(
        {**claims, "role": "admin"}, "attacker-secret-attacker-secret-attacker", algorithm="HS256"
    )
    assert (await client.get(ME, headers={"Authorization": f"Bearer {forged}"})).status_code == 401


async def test_change_password_keeps_this_session_and_ends_the_others(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    email = unique_email()
    other = await register_and_activate(client, mailbox, email)
    current = await _login(client, email)
    wrong = await client.post(
        "/api/v1/users/me/change-password",
        headers=bearer(current),
        json={"current_password": "not-it-at-all", "new_password": "a brand new passphrase"},
    )
    assert wrong.status_code == 400  # not 401, which the frontend would treat as "session expired"
    changed = await client.post(
        "/api/v1/users/me/change-password",
        headers=bearer(current),
        json={"current_password": STRONG_PASSWORD, "new_password": "a brand new passphrase"},
    )
    assert changed.status_code == 204
    assert (await client.get(ME, headers=bearer(current))).status_code == 200
    assert (await client.get(ME, headers=bearer(other))).status_code == 401
    assert (
        await client.post(LOGIN, json={"email": email, "password": STRONG_PASSWORD})
    ).status_code == 401
    assert (
        await client.post(LOGIN, json={"email": email, "password": "a brand new passphrase"})
    ).status_code == 200
