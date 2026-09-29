import time
import uuid

import jwt
import pytest

from app.core.security import (
    AccessTokenService,
    InvalidAccessTokenError,
    PasswordService,
    WeakPasswordError,
    check_password_policy,
    digest_token,
    new_opaque_token,
)
from tests.conftest import TEST_JWT_SECRET, make_settings


@pytest.mark.parametrize(
    ("password", "reason"),
    [
        ("short", "at least 8"),
        ("x" * 129, "at most 128"),
        ("        ", "only spaces"),
        ("Password123", "too common"),
        ("shikshag123", "too common"),
    ],
)
def test_password_policy_rejects_weak_passwords(password: str, reason: str) -> None:
    with pytest.raises(WeakPasswordError, match=reason):
        check_password_policy(password)


def test_password_policy_accepts_a_passphrase() -> None:
    check_password_policy("correct horse battery staple")


def test_argon2_hash_and_verify() -> None:
    service = PasswordService(make_settings())
    hashed = service.hash("correct horse battery staple")
    assert hashed.startswith("$argon2id$")
    assert service.verify(hashed, "correct horse battery staple")
    assert not service.verify(hashed, "wrong password")


def test_missing_hash_never_verifies_but_still_does_the_work() -> None:
    service = PasswordService(make_settings())
    assert service.verify(None, "anything at all") is False


def test_opaque_tokens_are_random_and_stored_as_digests() -> None:
    first, second = new_opaque_token(), new_opaque_token()
    assert first != second
    assert len(digest_token(first)) == 32
    assert digest_token(first) == digest_token(first)


@pytest.fixture
def tokens() -> AccessTokenService:
    return AccessTokenService(make_settings())


def test_access_token_round_trip(tokens: AccessTokenService) -> None:
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    token, _ = tokens.issue(user_id=user_id, session_id=session_id, role="student")
    claims = tokens.decode(token)
    assert (claims.user_id, claims.session_id, claims.role) == (user_id, session_id, "student")


def _forge(**overrides: object) -> dict[str, object]:
    now = int(time.time())
    claims: dict[str, object] = {
        "sub": str(uuid.uuid4()),
        "sid": str(uuid.uuid4()),
        "role": "admin",
        "typ": "access",
        "iss": "shikshag",
        "aud": "shikshag-api",
        "iat": now,
        "exp": now + 600,
    }
    claims.update(overrides)
    return claims


@pytest.mark.parametrize(
    "token",
    [
        jwt.encode(_forge(), "some-other-secret-that-is-long-enough-000000", algorithm="HS256"),
        jwt.encode(_forge(exp=int(time.time()) - 3600), TEST_JWT_SECRET, algorithm="HS256"),
        jwt.encode(_forge(aud="someone-else"), TEST_JWT_SECRET, algorithm="HS256"),
        jwt.encode(_forge(iss="evil"), TEST_JWT_SECRET, algorithm="HS256"),
        jwt.encode(_forge(typ="refresh"), TEST_JWT_SECRET, algorithm="HS256"),
        jwt.encode(_forge(sid=None), TEST_JWT_SECRET, algorithm="HS256"),
        jwt.encode(_forge(), None, algorithm="none"),  # unsigned token
        "not-a-jwt",
    ],
)
def test_forged_or_invalid_access_tokens_are_rejected(
    tokens: AccessTokenService, token: str
) -> None:
    with pytest.raises(InvalidAccessTokenError):
        tokens.decode(token)


def test_tampered_payload_is_rejected(tokens: AccessTokenService) -> None:
    token, _ = tokens.issue(user_id=uuid.uuid4(), session_id=uuid.uuid4(), role="student")
    header, payload, signature = token.split(".")
    tampered = f"{header}.{payload[:-2]}xx.{signature}"
    with pytest.raises(InvalidAccessTokenError):
        tokens.decode(tampered)
