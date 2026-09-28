import pytest
from sqlalchemy.exc import DBAPIError

from app.core.logging import REDACTED, redact_sensitive
from app.db.retry import is_transient, retry_on_transient


def test_redaction_masks_credential_like_keys() -> None:
    event = {
        "event": "auth.login",
        "email": "student@example.com",
        "password": "hunter2",
        "refresh_token": "abc",
        "Authorization": "Bearer xyz",
        "razorpay_signature": "sig",
        "api_key": "k",
    }
    redacted = redact_sensitive(None, "info", dict(event))
    assert redacted["event"] == "auth.login"
    assert redacted["email"] == "student@example.com"
    for key in ("password", "refresh_token", "Authorization", "razorpay_signature", "api_key"):
        assert redacted[key] == REDACTED


class _DriverError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _db_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("SELECT 1", {}, _DriverError(sqlstate))


@pytest.mark.parametrize(
    ("sqlstate", "expected"), [("40001", True), ("40P01", True), ("23505", False)]
)
def test_is_transient(sqlstate: str, expected: bool) -> None:
    assert is_transient(_db_error(sqlstate)) is expected


async def test_retries_serialization_failures_then_succeeds() -> None:
    calls = 0

    @retry_on_transient(attempts=3, base_delay_seconds=0)
    async def operation() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise _db_error("40001")
        return "ok"

    assert await operation() == "ok"
    assert calls == 3


async def test_gives_up_after_the_last_attempt() -> None:
    calls = 0

    @retry_on_transient(attempts=3, base_delay_seconds=0)
    async def operation() -> None:
        nonlocal calls
        calls += 1
        raise _db_error("40P01")

    with pytest.raises(DBAPIError):
        await operation()
    assert calls == 3


async def test_never_retries_non_transient_errors() -> None:
    calls = 0

    @retry_on_transient(attempts=3, base_delay_seconds=0)
    async def operation() -> None:
        nonlocal calls
        calls += 1
        raise _db_error("23505")  # unique violation: retrying cannot help

    with pytest.raises(DBAPIError):
        await operation()
    assert calls == 1
