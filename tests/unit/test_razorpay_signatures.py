"""HMAC signature verification for the checkout callback and the webhook (plan §11.2)."""

import hashlib
import hmac

from app.platform.payments import verify_payment_signature, verify_webhook_signature


def test_verify_payment_signature_accepts_a_valid_signature() -> None:
    secret = "whsec_test"
    order_id, payment_id = "order_abc", "pay_xyz"
    message = f"{order_id}|{payment_id}".encode()
    signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    assert verify_payment_signature(
        razorpay_order_id=order_id,
        razorpay_payment_id=payment_id,
        razorpay_signature=signature,
        key_secret=secret,
    )


def test_verify_payment_signature_rejects_a_tampered_signature() -> None:
    secret = "whsec_test"
    signature = hmac.new(b"whsec_test", b"order_abc|pay_xyz", hashlib.sha256).hexdigest()
    assert not verify_payment_signature(
        razorpay_order_id="order_abc",
        razorpay_payment_id="pay_other",  # tampered payment id
        razorpay_signature=signature,
        key_secret=secret,
    )


def test_verify_payment_signature_rejects_wrong_secret() -> None:
    signature = hmac.new(b"whsec_real", b"order_abc|pay_xyz", hashlib.sha256).hexdigest()
    assert not verify_payment_signature(
        razorpay_order_id="order_abc",
        razorpay_payment_id="pay_xyz",
        razorpay_signature=signature,
        key_secret="whsec_wrong",
    )


def test_verify_webhook_signature_accepts_a_valid_signature() -> None:
    secret = "whsec_hook"
    body = b'{"event": "payment.captured"}'
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert verify_webhook_signature(raw_body=body, signature=signature, secret=secret)


def test_verify_webhook_signature_rejects_a_modified_body() -> None:
    secret = "whsec_hook"
    signature = hmac.new(
        secret.encode(), b'{"event": "payment.captured"}', hashlib.sha256
    ).hexdigest()
    tampered = b'{"event": "payment.failed"}'
    assert not verify_webhook_signature(raw_body=tampered, signature=signature, secret=secret)
