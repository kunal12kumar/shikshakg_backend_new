"""Short-lived signed file URLs: `/api/v1/files/{token}` where the token carries the storage key
and an expiry, authenticated with HMAC-SHA256. A token can't be edited to reach another file."""

import base64
import hashlib
import hmac
import json
import time


class InvalidFileTokenError(Exception):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class FileUrlSigner:
    def __init__(self, secret: str, *, ttl_seconds: int) -> None:
        # A key of its own, derived from the app secret: a leaked file token says nothing about
        # access tokens and vice versa.
        self._key = hmac.new(secret.encode(), b"shikshag.file-urls.v1", hashlib.sha256).digest()
        self.ttl_seconds = ttl_seconds

    def sign(
        self, storage_key: str, *, now: float | None = None, ttl_seconds: int | None = None
    ) -> str:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        expires = int((now if now is not None else time.time()) + ttl)
        payload = _b64(json.dumps({"k": storage_key, "e": expires}, separators=(",", ":")).encode())
        mac = _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())
        return f"{payload}.{mac}"

    def verify(self, token: str, *, now: float | None = None) -> str:
        try:
            payload, mac = token.split(".", 1)
            expected = _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(mac, expected):
                raise InvalidFileTokenError("bad signature")
            data = json.loads(_unb64(payload))
        except (ValueError, UnicodeDecodeError) as exc:
            raise InvalidFileTokenError("malformed token") from exc
        if not isinstance(data, dict) or not isinstance(data.get("k"), str):
            raise InvalidFileTokenError("malformed token")
        if int(data.get("e", 0)) < (now if now is not None else time.time()):
            raise InvalidFileTokenError("expired")
        return str(data["k"])
