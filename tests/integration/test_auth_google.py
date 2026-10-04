"""Google sign-in with GIS ID tokens, signed here by a local test key."""

import asyncio
import time
from collections.abc import AsyncIterator

import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.main import create_app
from app.modules.identity.models import AuthIdentity, User, UserConsent
from tests.helpers import (
    GOOGLE_CLIENT_IDS,
    Mailbox,
    bearer,
    google_token,
    new_rsa_key,
    register_and_activate,
)

Sessions = async_sessionmaker[AsyncSession]
GOOGLE = "/api/v1/auth/google"


async def _count(session_factory: Sessions, model: type) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_first_sign_in_creates_an_active_verified_account(
    client: AsyncClient, google_key: rsa.RSAPrivateKey, session_factory: Sessions
) -> None:
    response = await client.post(
        GOOGLE, json={"id_token": google_token(google_key), "accept_terms": True}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["email"] == "aspirant@gmail.com"
    assert body["user"]["status"] == "active"
    assert body["user"]["email_verified"] is True
    assert body["user"]["has_password"] is False
    assert body["user"]["full_name"] == "Asha Kumari"
    assert "needs_role_selection" not in body  # the frontend then signs straight in
    assert await _count(session_factory, UserConsent) == 2
    assert (await client.get("/api/v1/users/me", headers=bearer(body))).status_code == 200


async def test_returning_user_gets_the_same_account(
    client: AsyncClient, google_key: rsa.RSAPrivateKey
) -> None:
    first = (await client.post(GOOGLE, json={"id_token": google_token(google_key)})).json()
    second = (
        await client.post(
            GOOGLE, json={"id_token": google_token(google_key, aud=GOOGLE_CLIENT_IDS[1])}
        )
    ).json()
    assert first["user"]["id"] == second["user"]["id"]


async def test_pending_email_account_is_activated_and_linked(
    client: AsyncClient, google_key: rsa.RSAPrivateKey, session_factory: Sessions
) -> None:
    await client.post(
        "/api/v1/auth/register", json={"email": "pending@gmail.com", "full_name": "Pending"}
    )
    response = await client.post(
        GOOGLE, json={"id_token": google_token(google_key, email="pending@gmail.com")}
    )
    assert response.status_code == 200
    assert response.json()["user"]["status"] == "active"
    assert await _count(session_factory, User) == 1
    assert await _count(session_factory, AuthIdentity) == 1


async def test_existing_password_account_is_linked(
    client: AsyncClient, mailbox: Mailbox, google_key: rsa.RSAPrivateKey
) -> None:
    tokens = await register_and_activate(client, mailbox, "both@gmail.com")
    response = await client.post(
        GOOGLE, json={"id_token": google_token(google_key, email="both@gmail.com")}
    )
    assert response.status_code == 200
    assert response.json()["user"]["id"] == tokens["user"]["id"]
    assert response.json()["user"]["has_password"] is True


@pytest.mark.parametrize(
    "claims",
    [
        {"email_verified": False},
        {"aud": "someone-elses-app.apps.googleusercontent.com"},
        {"iss": "https://evil.example.com"},
        {"exp": int(time.time()) - 3600},
    ],
)
async def test_untrustworthy_tokens_are_rejected(
    client: AsyncClient,
    google_key: rsa.RSAPrivateKey,
    session_factory: Sessions,
    claims: dict[str, object],
) -> None:
    response = await client.post(GOOGLE, json={"id_token": google_token(google_key, **claims)})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "google_token_invalid"
    assert await _count(session_factory, User) == 0


async def test_token_signed_by_another_key_is_rejected(client: AsyncClient) -> None:
    response = await client.post(GOOGLE, json={"id_token": google_token(new_rsa_key())})
    assert response.status_code == 401


async def test_concurrent_first_sign_ins_create_one_account(
    client: AsyncClient, google_key: rsa.RSAPrivateKey, session_factory: Sessions
) -> None:
    token = google_token(google_key)
    responses = await asyncio.gather(
        *(client.post(GOOGLE, json={"id_token": token}) for _ in range(10))
    )
    assert [r.status_code for r in responses] == [200] * 10
    assert len({r.json()["user"]["id"] for r in responses}) == 1
    assert await _count(session_factory, User) == 1
    assert await _count(session_factory, AuthIdentity) == 1


async def test_email_already_linked_to_another_google_account_conflicts(
    client: AsyncClient, google_key: rsa.RSAPrivateKey
) -> None:
    await client.post(GOOGLE, json={"id_token": google_token(google_key, sub="google-sub-1")})
    response = await client.post(
        GOOGLE, json={"id_token": google_token(google_key, sub="google-sub-2")}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "google_account_conflict"


@pytest.fixture
async def client_without_google(
    settings: Settings, migrated_database: str
) -> AsyncIterator[AsyncClient]:
    application = create_app(settings.model_copy(update={"GOOGLE_CLIENT_ID": []}))
    async with LifespanManager(application):
        transport = ASGITransport(app=application, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            yield http


async def test_google_sign_in_can_be_disabled(
    client_without_google: AsyncClient, google_key: rsa.RSAPrivateKey
) -> None:
    response = await client_without_google.post(GOOGLE, json={"id_token": google_token(google_key)})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "google_signin_disabled"


async def test_a_google_sign_up_without_the_checkbox_can_accept_the_terms_afterwards(
    client: AsyncClient, google_key: rsa.RSAPrivateKey, session_factory: Sessions
) -> None:
    """Google sign-up has no checkbox on the form, so acceptance arrives later and is recorded once."""
    first = await client.post(GOOGLE, json={"id_token": google_token(google_key)})
    assert first.status_code == 200, first.text
    me = bearer(first.json())
    assert await _count(session_factory, UserConsent) == 0

    before = (await client.get("/api/v1/users/me/consents", headers=me)).json()
    assert (before["up_to_date"], before["terms"]["accepted_version"]) == (False, None)
    assert before["terms"]["current_version"] and before["privacy"]["current_version"]

    # Refusing, or leaving the field out, records nothing.
    for body in ({"accept_terms": False}, {}):
        refused = await client.post("/api/v1/users/me/consents", headers=me, json=body)
        assert refused.status_code == 422, body
    assert await _count(session_factory, UserConsent) == 0

    accepted = await client.post("/api/v1/users/me/consents", headers=me, json={"accept_terms": True})
    assert accepted.status_code == 200, accepted.text
    status = accepted.json()
    assert status["up_to_date"] is True
    assert status["terms"]["accepted_version"] == status["terms"]["current_version"]
    assert status["terms"]["accepted_at"] and status["privacy"]["accepted_at"]
    assert await _count(session_factory, UserConsent) == 2

    # Repeating changes nothing (two tabs, a retry).
    again = await client.post("/api/v1/users/me/consents", headers=me, json={"accept_terms": True})
    assert again.status_code == 200 and again.json() == status
    assert await _count(session_factory, UserConsent) == 2
    assert (await client.get("/api/v1/users/me/consents", headers=me)).json() == status


async def test_consent_routes_need_a_signed_in_user(client: AsyncClient) -> None:
    assert (await client.get("/api/v1/users/me/consents")).status_code == 401
    assert (await client.post("/api/v1/users/me/consents", json={"accept_terms": True})).status_code == 401
