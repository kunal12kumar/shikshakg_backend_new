"""Push delivery behind one small interface, so the notification logic never knows the provider.

`FcmPushSender` speaks Firebase Cloud Messaging HTTP v1: it signs a short-lived JWT with the service
account's private key, exchanges it for an access token (cached until shortly before it expires),
and posts one message per device token. It was written from Google's published protocol and tested
against a mock transport; it has not been run against the real service.
"""

import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import jwt

from app.core.config import Settings
from app.core.logging import get_logger

log = get_logger(__name__)

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
_TOKEN_LIFETIME_SECONDS = 3600
_REFRESH_MARGIN_SECONDS = 60


@dataclass(frozen=True, slots=True)
class PushMessage:
    token: str
    title: str
    body: str
    data: dict[str, str] = field(default_factory=dict)  # strings only; never personal data


class TransientPushError(Exception):
    """Worth retrying later: throttling, provider outage, network trouble, auth refresh."""


class PermanentPushError(Exception):
    """Retrying the same message cannot help (the request itself was rejected)."""


class InvalidTokenError(Exception):
    """The device token is no longer valid (app uninstalled, token rotated): disable the device."""


class PushSender(Protocol):
    async def send(self, message: PushMessage) -> None: ...


class ConsolePushSender:
    """Local development and tests: logs the notification, never the device token."""

    def __init__(self) -> None:
        self.sent: list[PushMessage] = []

    async def send(self, message: PushMessage) -> None:
        self.sent.append(message)
        log.info("push.console", title=message.title, body=message.body, data=message.data)


class UnavailablePushSender:
    """Stands in when the push credentials cannot be loaded (for example a key file that is not
    mounted into the container). Workers keep running; `process_due` sees this sender and leaves
    notifications waiting instead of failing them."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def send(self, message: PushMessage) -> None:
        raise TransientPushError(f"push is unavailable: {self.reason}")


class FcmPushSender:
    def __init__(
        self,
        service_account: dict[str, Any],
        *,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,  # tests inject a mock transport
    ) -> None:
        self._project = str(service_account["project_id"])
        self._email = str(service_account["client_email"])
        self._key = str(service_account["private_key"])
        self._token_uri = str(
            service_account.get("token_uri", "https://oauth2.googleapis.com/token")
        )
        self._timeout = timeout_seconds
        self._transport = transport
        self._access_token: str | None = None
        self._expires_at = 0.0

    async def send(self, message: PushMessage) -> None:
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            token = await self._token(client)
            response = await self._post(client, token, message)
            if response.status_code == 401:  # token revoked early: refresh once, then retry once
                self._access_token = None
                token = await self._token(client)
                response = await self._post(client, token, message)
        self._raise_for(response)
        log.info("push.sent", provider="fcm")

    async def _post(
        self, client: httpx.AsyncClient, access_token: str, message: PushMessage
    ) -> httpx.Response:
        payload = {
            "message": {
                "token": message.token,
                "notification": {"title": message.title, "body": message.body},
                "data": message.data,
            }
        }
        try:
            return await client.post(
                FCM_SEND_URL.format(project=self._project),
                json=payload,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.HTTPError as exc:
            raise TransientPushError(f"network error: {type(exc).__name__}") from exc

    async def _token(self, client: httpx.AsyncClient) -> str:
        now = time.time()
        if self._access_token and now < self._expires_at - _REFRESH_MARGIN_SECONDS:
            return self._access_token
        assertion = jwt.encode(
            {
                "iss": self._email,
                "scope": FCM_SCOPE,
                "aud": self._token_uri,
                "iat": int(now),
                "exp": int(now) + _TOKEN_LIFETIME_SECONDS,
            },
            self._key,
            algorithm="RS256",
        )
        try:
            response = await client.post(
                self._token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
            )
        except httpx.HTTPError as exc:
            raise TransientPushError(f"token request failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            # Bad credentials will not fix themselves, but they are an operator problem, not a
            # reason to drop notifications: keep them waiting.
            raise TransientPushError(f"token endpoint status {response.status_code}")
        body = response.json()
        self._access_token = str(body["access_token"])
        self._expires_at = now + float(body.get("expires_in", _TOKEN_LIFETIME_SECONDS))
        return self._access_token

    @staticmethod
    def _raise_for(response: httpx.Response) -> None:
        if response.status_code < 300:
            return
        code = _error_code(response)
        if response.status_code == 404 or code == "UNREGISTERED":
            raise InvalidTokenError("device token is not registered")
        if response.status_code in (401, 403, 429) or response.status_code >= 500:
            raise TransientPushError(f"provider status {response.status_code} {code}")
        raise PermanentPushError(f"provider rejected the message: {response.status_code} {code}")


def _error_code(response: httpx.Response) -> str:
    """FCM's machine-readable reason (for example UNREGISTERED), when the body has one."""
    try:
        error = response.json().get("error", {})
        for detail in error.get("details", []):
            if "errorCode" in detail:
                return str(detail["errorCode"])
        return str(error.get("status", ""))
    except (ValueError, AttributeError):
        return ""


def create_push_sender_safely(settings: Settings) -> PushSender:
    """`create_push_sender`, but a missing or broken credential becomes an
    `UnavailablePushSender` and a loud log line, so one bad setting cannot stop every worker task
    (emails, the outbox relay, payments) from running."""
    try:
        return create_push_sender(settings)
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        log.error("push.sender_unavailable", reason=reason)
        return UnavailablePushSender(reason)


def create_push_sender(settings: Settings) -> PushSender:
    if settings.PUSH_PROVIDER == "fcm":
        if settings.FCM_SERVICE_ACCOUNT_JSON is not None:
            raw = settings.FCM_SERVICE_ACCOUNT_JSON.get_secret_value()
        elif settings.FCM_SERVICE_ACCOUNT_FILE is not None:
            raw = settings.FCM_SERVICE_ACCOUNT_FILE.read_text(encoding="utf-8")
        else:
            raise RuntimeError(
                "FCM_SERVICE_ACCOUNT_JSON or FCM_SERVICE_ACCOUNT_FILE is required "
                "when PUSH_PROVIDER=fcm"
            )
        return FcmPushSender(json.loads(raw))
    return ConsolePushSender()
