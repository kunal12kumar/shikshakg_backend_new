from dataclasses import dataclass
from typing import Protocol

import httpx

from app.core.config import Settings
from app.core.logging import get_logger

log = get_logger(__name__)

RESEND_ENDPOINT = "https://api.resend.com/emails"


@dataclass(frozen=True, slots=True)
class EmailMessage:
    to: str
    subject: str
    text: str
    html: str


class TransientEmailError(Exception):
    """Worth retrying: provider throttling, 5xx or network trouble."""


class PermanentEmailError(Exception):
    """Retrying cannot help (e.g. the provider rejected the address or the request)."""


class EmailSender(Protocol):
    async def send(self, message: EmailMessage) -> None: ...


class ConsoleEmailSender:
    """Local development and tests: writes the message to the log instead of sending it.
    Settings refuse this provider in deployed environments because messages contain
    account links."""

    async def send(self, message: EmailMessage) -> None:
        log.info("email.console", to=message.to, subject=message.subject, body=message.text)


class ResendEmailSender:
    def __init__(
        self,
        *,
        api_key: str,
        from_address: str,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,  # tests inject a mock transport
    ) -> None:
        self._api_key = api_key
        self._from = from_address
        self._timeout = timeout_seconds
        self._transport = transport

    async def send(self, message: EmailMessage) -> None:
        payload = {
            "from": self._from,
            "to": [message.to],
            "subject": message.subject,
            "text": message.text,
            "html": message.html,
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(
                    RESEND_ENDPOINT,
                    json=payload,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
        except httpx.HTTPError as exc:
            raise TransientEmailError(f"network error: {type(exc).__name__}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise TransientEmailError(f"provider status {response.status_code}")
        if response.status_code >= 400:
            raise PermanentEmailError(f"provider rejected the message: {response.status_code}")
        log.info("email.sent", provider="resend", subject=message.subject)


def create_email_sender(settings: Settings) -> EmailSender:
    if settings.EMAIL_PROVIDER == "resend":
        if settings.RESEND_API_KEY is None:
            raise RuntimeError("RESEND_API_KEY is required when EMAIL_PROVIDER=resend")
        return ResendEmailSender(
            api_key=settings.RESEND_API_KEY.get_secret_value(),
            from_address=f"{settings.NOTIFICATION_FROM_NAME} <{settings.NOTIFICATION_FROM_EMAIL}>",
        )
    return ConsoleEmailSender()
