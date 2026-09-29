"""Password hashing, access tokens (JWT) and opaque single-use tokens.

* Passwords: Argon2id with OWASP parameters. Hashing is CPU- and memory-heavy, so async code
  calls the `*_async` helpers, which run it in a worker thread off the event loop.
* Access tokens: short-lived HS256 JWTs with a session id (`sid`) so a session can be revoked.
* Refresh / email tokens: 256-bit random strings. Only their SHA-256 digest is stored, so a
  database leak does not hand out usable tokens.
"""

import asyncio
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import Settings
from app.core.time import utcnow

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128  # bounds hashing cost; long passphrases still fit

# The most common passwords seen in breaches. Not a substitute for a breach database, but it
# stops the worst choices outright.
_COMMON_PASSWORDS = frozenset(
    {
        "12345678",
        "123456789",
        "1234567890",
        "password",
        "password1",
        "password123",
        "qwerty123",
        "qwertyuiop",
        "11111111",
        "00000000",
        "iloveyou",
        "abcd1234",
        "admin123",
        "welcome1",
        "welcome123",
        "letmein1",
        "sunshine",
        "princess",
        "football",
        "baseball",
        "1q2w3e4r",
        "asdfghjk",
        "zaq12wsx",
        "india123",
        "india@123",
        "shikshag",
        "shikshag123",
        "test1234",
        "changeme",
        "passw0rd",
    }
)


class WeakPasswordError(ValueError):
    pass


def check_password_policy(password: str) -> None:
    """Raise WeakPasswordError with a user-facing reason if the password is not acceptable."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise WeakPasswordError(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise WeakPasswordError(f"Use at most {MAX_PASSWORD_LENGTH} characters.")
    if not password.strip():
        raise WeakPasswordError("The password can't be only spaces.")
    if password.lower() in _COMMON_PASSWORDS:
        raise WeakPasswordError("This password is too common. Choose something harder to guess.")


class PasswordService:
    def __init__(self, settings: Settings) -> None:
        self._hasher = PasswordHasher(
            time_cost=settings.ARGON2_TIME_COST,
            memory_cost=settings.ARGON2_MEMORY_KIB,
            parallelism=settings.ARGON2_PARALLELISM,
        )
        # Verified against when the account doesn't exist, so a login for an unknown email
        # takes as long as one for a real account (no user enumeration through timing).
        self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(16))

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, password_hash: str | None, password: str) -> bool:
        try:
            return self._hasher.verify(password_hash or self._dummy_hash, password) and (
                password_hash is not None
            )
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def needs_rehash(self, password_hash: str) -> bool:
        return self._hasher.check_needs_rehash(password_hash)

    async def hash_async(self, password: str) -> str:
        return await asyncio.to_thread(self.hash, password)

    async def verify_async(self, password_hash: str | None, password: str) -> bool:
        return await asyncio.to_thread(self.verify, password_hash, password)


def new_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def digest_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class InvalidAccessTokenError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class AccessClaims:
    user_id: uuid.UUID
    session_id: uuid.UUID
    role: str
    expires_at: datetime


_JWT_ALGORITHM = "HS256"
_LEEWAY_SECONDS = 10


class AccessTokenService:
    def __init__(self, settings: Settings) -> None:
        self._secret = settings.JWT_SECRET_KEY.get_secret_value()
        self._issuer = settings.JWT_ISSUER
        self._audience = settings.JWT_AUDIENCE
        self.ttl = timedelta(minutes=settings.ACCESS_TOKEN_TTL_MINUTES)

    def issue(
        self, *, user_id: uuid.UUID, session_id: uuid.UUID, role: str
    ) -> tuple[str, datetime]:
        now = utcnow()
        expires_at = now + self.ttl
        payload = {
            "sub": str(user_id),
            "sid": str(session_id),
            "role": role,
            "typ": "access",
            "iss": self._issuer,
            "aud": self._audience,
            "iat": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
        }
        return jwt.encode(payload, self._secret, algorithm=_JWT_ALGORITHM), expires_at

    def decode(self, token: str) -> AccessClaims:
        try:
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=[_JWT_ALGORITHM],  # pinned: never trust the token's own "alg"
                audience=self._audience,
                issuer=self._issuer,
                leeway=_LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "sub", "sid", "iss", "aud"]},
            )
            if payload.get("typ") != "access":
                raise InvalidAccessTokenError("not an access token")
            return AccessClaims(
                user_id=uuid.UUID(payload["sub"]),
                session_id=uuid.UUID(payload["sid"]),
                role=str(payload.get("role", "")),
                expires_at=datetime.fromtimestamp(payload["exp"], tz=utcnow().tzinfo),
            )
        except (jwt.PyJWTError, ValueError, KeyError) as exc:
            raise InvalidAccessTokenError(str(exc)) from exc
