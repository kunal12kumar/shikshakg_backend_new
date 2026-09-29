"""Email delivery classification, and the fail-open behaviour of Redis-backed helpers."""

import json
import uuid
from typing import Any

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.cooldown import acquire_cooldown
from app.modules.catalog.cache import CatalogCache
from app.modules.identity.revocation import SessionRevocations
from app.platform.email import (
    ConsoleEmailSender,
    EmailMessage,
    PermanentEmailError,
    ResendEmailSender,
    TransientEmailError,
    create_email_sender,
)
from tests.conftest import make_settings

MESSAGE = EmailMessage(to="a@example.com", subject="Hi", text="text", html="<p>html</p>")


def _resend(handler: Any) -> ResendEmailSender:
    return ResendEmailSender(
        api_key="re_test",
        from_address="Shikshag <no-reply@example.com>",
        transport=httpx.MockTransport(handler),
    )


async def test_resend_sends_the_expected_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "email-id"})

    await _resend(handler).send(MESSAGE)
    [request] = seen
    assert request.headers["Authorization"] == "Bearer re_test"
    assert json.loads(request.content) == {
        "from": "Shikshag <no-reply@example.com>",
        "to": ["a@example.com"],
        "subject": "Hi",
        "text": "text",
        "html": "<p>html</p>",
    }


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, TransientEmailError), (503, TransientEmailError), (422, PermanentEmailError)],
)
async def test_resend_classifies_failures(status: int, error: type[Exception]) -> None:
    with pytest.raises(error):
        await _resend(lambda _r: httpx.Response(status)).send(MESSAGE)


async def test_resend_network_errors_are_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    with pytest.raises(TransientEmailError):
        await _resend(handler).send(MESSAGE)


def test_sender_factory() -> None:
    assert isinstance(create_email_sender(make_settings()), ConsoleEmailSender)
    resend = create_email_sender(make_settings(EMAIL_PROVIDER="resend", RESEND_API_KEY="re_key"))
    assert isinstance(resend, ResendEmailSender)


class BrokenRedis:
    """Every command fails as if Redis were down."""

    def __getattr__(self, _name: str) -> Any:
        async def fail(*_args: Any, **_kwargs: Any) -> Any:
            raise RedisConnectionError("redis is down")

        return fail

    def pipeline(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RedisConnectionError("redis is down")


async def test_cooldown_fails_open() -> None:
    assert await acquire_cooldown(BrokenRedis(), "key", 60) is True  # type: ignore[arg-type]


async def test_revocation_check_fails_open_and_revoke_does_not_raise() -> None:
    revocations = SessionRevocations(BrokenRedis(), ttl_seconds=60)  # type: ignore[arg-type]
    assert await revocations.is_revoked(uuid.uuid4()) is False
    await revocations.revoke([uuid.uuid4()])


async def test_catalog_cache_falls_back_to_the_database_loader() -> None:
    cache = CatalogCache(BrokenRedis(), ttl_seconds=60)  # type: ignore[arg-type]
    calls = 0

    async def loader() -> list[str]:
        nonlocal calls
        calls += 1
        return ["from-db"]

    assert await cache.get_or_load("exams", loader) == ["from-db"]
    await cache.invalidate()  # logged, never raised
    assert calls == 1


async def test_catalog_cache_can_be_disabled() -> None:
    cache = CatalogCache(BrokenRedis(), ttl_seconds=0)  # type: ignore[arg-type]

    async def loader() -> str:
        return "fresh"

    assert await cache.get_or_load("anything", loader) == "fresh"
