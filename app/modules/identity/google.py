"""Verification of Google Identity Services ID tokens (the frontend's GIS credential flow).

Checks: RS256 signature against Google's published keys, audience ∈ our client IDs, issuer,
expiry, and that Google has verified the email address. Only then is the token trusted.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import PyJWKClient

GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")

KeyResolver = Callable[[str], Any]  # raw JWT → verification key


class GoogleTokenError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class GoogleIdentity:
    subject: str
    email: str
    full_name: str | None
    picture: str | None


class GoogleTokenVerifier:
    def __init__(self, client_ids: list[str], key_resolver: KeyResolver) -> None:
        self._client_ids = client_ids
        self._resolve_key = key_resolver

    @property
    def enabled(self) -> bool:
        return bool(self._client_ids)

    def verify(self, token: str) -> GoogleIdentity:
        try:
            key = self._resolve_key(token)
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self._client_ids,
                issuer=GOOGLE_ISSUERS,
                leeway=30,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except (jwt.PyJWTError, ValueError) as exc:
            raise GoogleTokenError(f"invalid Google ID token: {type(exc).__name__}") from exc
        email = claims.get("email")
        verified = claims.get("email_verified")
        if not isinstance(email, str) or not email:
            raise GoogleTokenError("Google token has no email")
        # Only link or create accounts for addresses Google itself has verified (plan R14).
        if verified is not True and verified != "true":
            raise GoogleTokenError("Google has not verified this email address")
        return GoogleIdentity(
            subject=str(claims["sub"]),
            email=email.strip().lower(),
            full_name=claims.get("name") if isinstance(claims.get("name"), str) else None,
            picture=claims.get("picture") if isinstance(claims.get("picture"), str) else None,
        )

    async def verify_async(self, token: str) -> GoogleIdentity:
        # Key lookup may fetch Google's JWKS over HTTP (cached afterwards): keep it off the loop.
        return await asyncio.to_thread(self.verify, token)


def google_jwks_resolver(jwks_url: str) -> KeyResolver:
    client = PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=3600, timeout=5)

    def resolve(token: str) -> Any:
        return client.get_signing_key_from_jwt(token).key

    return resolve
