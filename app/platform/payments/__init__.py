"""Razorpay adapter: a thin HTTP client (`RazorpayGateway`) behind the `PaymentGateway`
protocol, and the two signature checks (payment verification, webhook authenticity)."""

from app.platform.payments.razorpay import (
    PaymentGateway,
    PaymentGatewayError,
    RazorpayGateway,
    verify_payment_signature,
    verify_webhook_signature,
)

__all__ = [
    "PaymentGateway",
    "PaymentGatewayError",
    "RazorpayGateway",
    "verify_payment_signature",
    "verify_webhook_signature",
]
