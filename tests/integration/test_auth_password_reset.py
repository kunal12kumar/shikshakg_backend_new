"""Forgot password → emailed link → reset (the frontend sends `new_password`)."""

from typing import Any

from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient

from tests.helpers import (
    STRONG_PASSWORD,
    Mailbox,
    bearer,
    google_token,
    register_and_activate,
    unique_email,
)

FORGOT = "/api/v1/auth/forgot-password"
RESET = "/api/v1/auth/reset-password"
NEW_PASSWORD = "an entirely new passphrase"


async def test_reset_replaces_the_password_and_ends_every_session(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    email = unique_email()
    tokens = await register_and_activate(client, mailbox, email)
    assert (await client.post(FORGOT, json={"email": email})).status_code == 202
    await mailbox.deliver()
    assert "/reset-password?token=" in mailbox.messages_to(email)[-1].text

    reset = await client.post(
        RESET, json={"token": mailbox.last_token(email), "new_password": NEW_PASSWORD}
    )
    assert reset.status_code == 200
    assert (await client.get("/api/v1/users/me", headers=bearer(tokens))).status_code == 401
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401
    old = await client.post(
        "/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD}
    )
    new = await client.post("/api/v1/auth/login", json={"email": email, "password": NEW_PASSWORD})
    assert (old.status_code, new.status_code) == (401, 200)


async def test_unknown_email_gets_the_same_answer_and_no_email(
    client: AsyncClient, mailbox: Mailbox
) -> None:
    known = unique_email()
    await register_and_activate(client, mailbox, known)
    sent_before = len(mailbox.sender.messages)
    unknown = await client.post(FORGOT, json={"email": unique_email()})
    real = await client.post(FORGOT, json={"email": known})
    assert unknown.status_code == real.status_code == 202
    assert unknown.json() == real.json()
    await mailbox.deliver()
    assert len(mailbox.sender.messages) == sent_before + 1  # only the real account got one


async def test_reset_link_works_once(client: AsyncClient, mailbox: Mailbox) -> None:
    email = unique_email()
    await register_and_activate(client, mailbox, email)
    await client.post(FORGOT, json={"email": email})
    await mailbox.deliver()
    token = mailbox.last_token(email)
    assert (
        await client.post(RESET, json={"token": token, "new_password": NEW_PASSWORD})
    ).status_code == 200
    again = await client.post(
        RESET, json={"token": token, "new_password": "yet another passphrase"}
    )
    assert again.status_code == 400


async def test_reset_activates_a_pending_account(client: AsyncClient, mailbox: Mailbox) -> None:
    email = unique_email()
    await client.post(
        "/api/v1/auth/register", json={"email": email, "full_name": "Never Activated"}
    )
    await client.post(FORGOT, json={"email": email})
    await mailbox.deliver()
    reset = await client.post(
        RESET, json={"token": mailbox.last_token(email), "new_password": NEW_PASSWORD}
    )
    assert reset.status_code == 200
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": NEW_PASSWORD})
    assert login.status_code == 200
    assert login.json()["user"]["email_verified"] is True


async def test_google_only_account_sets_a_password_through_reset(
    client: AsyncClient, mailbox: Mailbox, google_key: rsa.RSAPrivateKey
) -> None:
    signed_in: dict[str, Any] = (
        await client.post("/api/v1/auth/google", json={"id_token": google_token(google_key)})
    ).json()
    change = await client.post(
        "/api/v1/users/me/change-password",
        headers=bearer(signed_in),
        json={"current_password": "anything", "new_password": NEW_PASSWORD},
    )
    assert change.status_code == 409
    assert change.json()["error"]["code"] == "no_password_set"

    await client.post(FORGOT, json={"email": "aspirant@gmail.com"})
    await mailbox.deliver()
    reset = await client.post(
        RESET,
        json={"token": mailbox.last_token("aspirant@gmail.com"), "new_password": NEW_PASSWORD},
    )
    assert reset.status_code == 200
    login = await client.post(
        "/api/v1/auth/login", json={"email": "aspirant@gmail.com", "password": NEW_PASSWORD}
    )
    assert login.status_code == 200
    assert login.json()["user"]["has_password"] is True
