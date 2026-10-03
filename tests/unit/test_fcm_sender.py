"""The FCM sender against a mock HTTP transport: the token exchange, the request shape, caching,
and how each kind of failure is classified. It proves our side of the protocol as we understand
Google's documentation; it has not been run against the real service."""

import json
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization

from app.core.config import Settings
from app.platform.push import (
    ConsolePushSender,
    FcmPushSender,
    InvalidTokenError,
    PermanentPushError,
    PushMessage,
    TransientPushError,
    UnavailablePushSender,
    create_push_sender,
    create_push_sender_safely,
)
from tests.conftest import make_settings
from tests.helpers import new_rsa_key

TOKEN_URI = "https://oauth2.example.test/token"
MESSAGE = PushMessage("device-token-0123456789", "Title", "Body", {"type": "exam_event"})


class Fake:
    """A scriptable Google: an OAuth token endpoint and the FCM send endpoint."""

    def __init__(self) -> None:
        self.key = new_rsa_key()
        self.token_calls: list[dict[str, str]] = []
        self.sends: list[dict[str, Any]] = []
        self.send_headers: list[str] = []
        self.send_responses: list[httpx.Response] = []
        self.token_status = 200
        self.token_counter = 0
        self.raise_on_send: Exception | None = None

    def account(self) -> dict[str, Any]:
        pem = self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        return {
            "project_id": "demo-project",
            "client_email": "sender@demo-project.iam.gserviceaccount.com",
            "private_key": pem,
            "token_uri": TOKEN_URI,
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URI:
            form = dict(pair.split("=", 1) for pair in request.content.decode().split("&"))
            self.token_calls.append(form)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            self.token_counter += 1
            return httpx.Response(
                200, json={"access_token": f"access-{self.token_counter}", "expires_in": 3600}
            )
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sends.append(json.loads(request.content))
        self.send_headers.append(request.headers["Authorization"])
        assert str(request.url) == (
            "https://fcm.googleapis.com/v1/projects/demo-project/messages:send"
        )
        return self.send_responses.pop(0) if self.send_responses else httpx.Response(200, json={})

    def sender(self) -> FcmPushSender:
        return FcmPushSender(self.account(), transport=httpx.MockTransport(self.handler))


async def test_a_message_is_posted_with_a_bearer_token_and_the_documented_body() -> None:
    fake = Fake()
    await fake.sender().send(MESSAGE)
    assert fake.send_headers == ["Bearer access-1"]
    assert fake.sends == [
        {
            "message": {
                "token": "device-token-0123456789",
                "notification": {"title": "Title", "body": "Body"},
                "data": {"type": "exam_event"},
            }
        }
    ]


async def test_the_token_request_is_a_signed_assertion_the_public_key_verifies() -> None:
    fake = Fake()
    await fake.sender().send(MESSAGE)
    (call,) = fake.token_calls
    assert call["grant_type"] == "urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer"
    claims = jwt.decode(
        call["assertion"],
        fake.key.public_key(),
        algorithms=["RS256"],
        audience=TOKEN_URI,
    )
    assert claims["iss"] == "sender@demo-project.iam.gserviceaccount.com"
    assert claims["scope"] == "https://www.googleapis.com/auth/firebase.messaging"
    assert claims["exp"] - claims["iat"] == 3600


async def test_the_access_token_is_reused_until_close_to_expiry() -> None:
    fake = Fake()
    sender = fake.sender()
    for _ in range(3):
        await sender.send(MESSAGE)
    assert len(fake.token_calls) == 1
    sender._expires_at = 0.0
    await sender.send(MESSAGE)
    assert len(fake.token_calls) == 2
    assert fake.send_headers[-1] == "Bearer access-2"


async def test_a_revoked_access_token_is_refreshed_once_and_the_message_retried() -> None:
    fake = Fake()
    fake.send_responses = [httpx.Response(401, json={}), httpx.Response(200, json={})]
    await fake.sender().send(MESSAGE)
    assert fake.send_headers == ["Bearer access-1", "Bearer access-2"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(404, json={"error": {"status": "NOT_FOUND"}}), InvalidTokenError),
        (
            httpx.Response(
                400,
                json={
                    "error": {
                        "status": "INVALID_ARGUMENT",
                        "details": [{"errorCode": "UNREGISTERED"}],
                    }
                },
            ),
            InvalidTokenError,
        ),
        (httpx.Response(429, json={}), TransientPushError),
        (httpx.Response(503, json={}), TransientPushError),
        (httpx.Response(403, json={}), TransientPushError),
        (httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}}), PermanentPushError),
        (httpx.Response(500, text="<html>oops</html>"), TransientPushError),
    ],
)
async def test_failures_are_classified_so_the_caller_knows_whether_to_retry_or_disable(
    response: httpx.Response, expected: type[Exception]
) -> None:
    fake = Fake()
    fake.send_responses = [response]
    with pytest.raises(expected):
        await fake.sender().send(MESSAGE)


async def test_network_trouble_and_a_failing_token_endpoint_are_transient() -> None:
    fake = Fake()
    fake.raise_on_send = httpx.ConnectError("down")
    with pytest.raises(TransientPushError):
        await fake.sender().send(MESSAGE)
    broken = Fake()
    broken.token_status = 400
    with pytest.raises(TransientPushError):
        await broken.sender().send(MESSAGE)


async def test_the_console_sender_records_messages_without_a_network() -> None:
    sender = ConsolePushSender()
    await sender.send(MESSAGE)
    assert sender.sent == [MESSAGE]


def test_the_sender_can_read_the_service_account_from_a_file(tmp_path: Path) -> None:
    key_file = tmp_path / "account.json"
    key_file.write_text(json.dumps(Fake().account()), encoding="utf-8")
    settings = make_settings(PUSH_PROVIDER="fcm", FCM_SERVICE_ACCOUNT_FILE=str(key_file))
    assert settings.fcm_credentials_configured
    assert isinstance(create_push_sender(settings), FcmPushSender)


def test_the_sender_factory_and_deployed_settings_rules() -> None:
    assert isinstance(create_push_sender(make_settings()), ConsolePushSender)
    fake = Fake()
    fcm = make_settings(PUSH_PROVIDER="fcm", FCM_SERVICE_ACCOUNT_JSON=json.dumps(fake.account()))
    assert isinstance(create_push_sender(fcm), FcmPushSender)
    with pytest.raises(RuntimeError):
        create_push_sender(make_settings(PUSH_PROVIDER="fcm"))

    def deployed(**kw: object) -> Settings:
        return make_settings(
            ENV="production",
            JWT_SECRET_KEY="k9Zq4vLm" * 8,
            EMAIL_PROVIDER="resend",
            RESEND_API_KEY="re_test",
            FRONTEND_URL="https://app.example.com",
            **kw,
        )

    assert deployed().PUSH_ENABLED is False  # off by default: a deployment that ignores push starts
    with pytest.raises(ValueError, match="PUSH_PROVIDER=console"):
        deployed(PUSH_ENABLED=True)
    with pytest.raises(ValueError, match="FCM_SERVICE_ACCOUNT_JSON"):
        deployed(PUSH_PROVIDER="fcm", PUSH_ENABLED=True)
    assert deployed(PUSH_ENABLED=False).PUSH_ENABLED is False  # off is a legitimate choice


async def test_a_missing_key_file_makes_push_unavailable_instead_of_crashing_the_worker(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        PUSH_PROVIDER="fcm", FCM_SERVICE_ACCOUNT_FILE=str(tmp_path / "not-there.json")
    )
    with pytest.raises(FileNotFoundError):
        create_push_sender(settings)  # the strict factory still says exactly what is wrong
    sender = create_push_sender_safely(settings)
    assert isinstance(sender, UnavailablePushSender)
    assert "not-there.json" in sender.reason
    with pytest.raises(TransientPushError):
        await sender.send(MESSAGE)


def test_a_key_file_that_is_not_json_is_also_handled_safely(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    sender = create_push_sender_safely(
        make_settings(PUSH_PROVIDER="fcm", FCM_SERVICE_ACCOUNT_FILE=str(broken))
    )
    assert isinstance(sender, UnavailablePushSender)
