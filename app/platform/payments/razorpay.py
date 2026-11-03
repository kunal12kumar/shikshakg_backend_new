"""Razorpay: a thin synchronous HTTP client (Basic Auth over `key_id:key_secret`, called from
async services via `asyncio.to_thread`, the same pattern as the Bedrock client) plus the two
HMAC checks that make the purchase flow trustworthy.

`verify_payment_signature` covers the client's fast-path callback after checkout.
`verify_webhook_signature` covers the authoritative server-to-server webhook, computed over the
**raw** request body — never the re-serialized JSON, which can byte-differ from what was signed.
Both compare with `hmac.compare_digest` (constant-time).
"""

import hmac
from hashlib import sha256
from typing import Any, Protocol

import httpx

from app.core.config import Settings

_BASE_URL = "https://api.razorpay.com/v1"
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class PaymentGatewayError(Exception):
    """A Razorpay call failed or returned something unusable."""

    def __init__(self, message: str, *, status_code: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class PaymentGateway(Protocol):
    def create_order(
        self, *, amount_paise: int, currency: str, receipt: str, notes: dict[str, str]
    ) -> dict[str, Any]: ...

    def fetch_payment(self, payment_id: str) -> dict[str, Any]: ...

    def fetch_order_payments(self, order_id: str) -> list[dict[str, Any]]: ...

    def create_refund(
        self, payment_id: str, *, amount_paise: int | None, notes: dict[str, str]
    ) -> dict[str, Any]: ...


class RazorpayGateway:
    def __init__(self, settings: Settings, *, client: httpx.Client | None = None) -> None:
        self.key_id = settings.RAZORPAY_KEY_ID or ""
        secret = settings.RAZORPAY_KEY_SECRET
        self._key_secret = secret.get_secret_value() if secret else ""
        self._client = client or httpx.Client(
            base_url=_BASE_URL, auth=(self.key_id, self._key_secret), timeout=_TIMEOUT
        )

    def _request(self, method: str, path: str, *, json: dict[str, Any] | None = None) -> Any:
        try:
            response = self._client.request(method, path, json=json)
        except httpx.HTTPError as exc:
            raise PaymentGatewayError(f"razorpay request failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise PaymentGatewayError(
                f"razorpay returned {response.status_code}",
                status_code=response.status_code,
                body=_safe_json(response),
            )
        return response.json()

    def create_order(
        self, *, amount_paise: int, currency: str, receipt: str, notes: dict[str, str]
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "amount": amount_paise,
            "currency": currency,
            "receipt": receipt,
            "notes": notes,
            "payment_capture": 1,  # auto-capture: payment.captured is the success signal
        }
        result: dict[str, Any] = self._request("POST", "/orders", json=body)
        return result

    def fetch_payment(self, payment_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request("GET", f"/payments/{payment_id}")
        return result

    def fetch_order_payments(self, order_id: str) -> list[dict[str, Any]]:
        result = self._request("GET", f"/orders/{order_id}/payments")
        items = result.get("items", []) if isinstance(result, dict) else []
        return list(items)

    def create_refund(
        self, payment_id: str, *, amount_paise: int | None, notes: dict[str, str]
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"notes": notes}
        if amount_paise is not None:
            body["amount"] = amount_paise
        result: dict[str, Any] = self._request("POST", f"/payments/{payment_id}/refund", json=body)
        return result


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def verify_payment_signature(
    *, razorpay_order_id: str, razorpay_payment_id: str, razorpay_signature: str, key_secret: str
) -> bool:
    """The checkout callback's own signature: HMAC-SHA256("order_id|payment_id", key_secret)."""
    message = f"{razorpay_order_id}|{razorpay_payment_id}".encode()
    expected = hmac.new(key_secret.encode(), message, sha256).hexdigest()
    return hmac.compare_digest(expected, razorpay_signature)


def verify_webhook_signature(*, raw_body: bytes, signature: str, secret: str) -> bool:
    """The webhook's own signature: HMAC-SHA256(raw request body, webhook secret)."""
    expected = hmac.new(secret.encode(), raw_body, sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
