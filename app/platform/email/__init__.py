"""Transactional email delivery. Callers send from outbox consumers, never inside a request
transaction (plan §6.3)."""

from app.platform.email.sender import (
    ConsoleEmailSender,
    EmailMessage,
    EmailSender,
    PermanentEmailError,
    ResendEmailSender,
    TransientEmailError,
    create_email_sender,
)

__all__ = [
    "ConsoleEmailSender",
    "EmailMessage",
    "EmailSender",
    "PermanentEmailError",
    "ResendEmailSender",
    "TransientEmailError",
    "create_email_sender",
]
