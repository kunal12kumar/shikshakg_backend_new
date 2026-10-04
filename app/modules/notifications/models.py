"""Push notifications: a student's devices, what they opted into, and the delivery queue/log.

`notification_deliveries` is both the durable queue of notifications still to send and the record
of what happened to each one. A unique `(dedupe_key, user_id)` makes every producer idempotent: an
outbox event redelivered, or a reminder job run twice, cannot notify a student twice.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin


class Platform(StrEnum):
    ANDROID = "android"
    IOS = "ios"
    WEB = "web"


class Category(StrEnum):
    EXAM_EVENTS = "exam_events"
    ANNOUNCEMENTS = "announcements"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    SKIPPED_PREFERENCE = "skipped_preference"
    SKIPPED_NO_DEVICE = "skipped_no_device"
    SKIPPED_CAP = "skipped_cap"
    SKIPPED_STALE = "skipped_stale"
    FAILED = "failed"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(e.value) for e in enum)})"


class PushDevice(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "push_devices"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    platform: Mapped[str] = mapped_column(String(10))
    token: Mapped[str] = mapped_column(String(4096), unique=True)
    app_version: Mapped[str | None] = mapped_column(String(40))
    registered_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    last_seen_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    disabled_at: Mapped[datetime | None]
    disabled_reason: Mapped[str | None] = mapped_column(String(40))

    __table_args__ = (
        CheckConstraint(_in("platform", Platform), name="platform_valid"),
        CheckConstraint(
            "(disabled_at IS NULL) = (disabled_reason IS NULL)", name="disabled_paired"
        ),
        # Query: a student's active devices (sending, and the per-student device limit).
        Index(
            "ix_push_devices_user_id_last_seen_at",
            "user_id",
            "last_seen_at",
            postgresql_where=text("disabled_at IS NULL"),
        ),
    )


class NotificationPreference(Base):
    """Opt-in per category. No row means off: nothing is sent until the student turns it on."""

    __tablename__ = "notification_preferences"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    category: Mapped[str] = mapped_column(String(20), primary_key=True)
    enabled: Mapped[bool]
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"))

    __table_args__ = (CheckConstraint(_in("category", Category), name="category_valid"),)


class NotificationDelivery(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "notification_deliveries"

    dedupe_key: Mapped[uuid.UUID]  # one per producing event or reminder
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    category: Mapped[str] = mapped_column(String(20))
    ref_id: Mapped[uuid.UUID]  # what it is about (the exam event, or the announcement); text is built at send time
    variant: Mapped[str] = mapped_column(String(10))  # new, changed, t7, t1, plan, announce
    status: Mapped[str] = mapped_column(
        String(20), server_default=text(f"'{DeliveryStatus.PENDING}'")
    )
    not_before: Mapped[datetime] = mapped_column(server_default=text("now()"))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    locked_until: Mapped[datetime | None]  # a worker's lease while it sends
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    sent_at: Mapped[datetime | None]
    detail: Mapped[str | None] = mapped_column(String(200))

    __table_args__ = (
        UniqueConstraint("dedupe_key", "user_id"),
        CheckConstraint(_in("category", Category), name="category_valid"),
        CheckConstraint(_in("status", DeliveryStatus), name="status_valid"),
        CheckConstraint(
            "variant IN ('new', 'changed', 't7', 't1', 'plan', 'announce')", name="variant_valid"
        ),
        CheckConstraint("(status = 'sent') = (sent_at IS NOT NULL)", name="sent_consistent"),
        # Query: the due notifications (the sender's claim).
        Index(
            "ix_notification_deliveries_due",
            "not_before",
            postgresql_where=text("status = 'pending'"),
        ),
        # Query: how many did this student receive today (the daily cap).
        Index(
            "ix_notification_deliveries_user_id_sent_at",
            "user_id",
            "sent_at",
            postgresql_where=text("status = 'sent'"),
        ),
    )


class InboxCategory(StrEnum):
    EXAM_EVENTS = "exam_events"
    ANNOUNCEMENT = "announcement"
    GENERAL = "general"


class InboxItem(UUIDPrimaryKeyMixin, Base):
    """What the bell shows. Unlike a push, an inbox row does not depend on opt-in or a device:
    it is the student's in-app copy of what was announced. `dedupe_key` (the producing event's
    key) makes every producer idempotent for the student, as it does for deliveries."""

    __tablename__ = "notification_inbox"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    category: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(String(500))
    deep_link: Mapped[str | None] = mapped_column(String(500))
    dedupe_key: Mapped[uuid.UUID]
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    read_at: Mapped[datetime | None]

    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key"),
        CheckConstraint(_in("category", InboxCategory), name="category_valid"),
        CheckConstraint(
            "deep_link IS NULL OR (deep_link LIKE '/%' AND deep_link NOT LIKE '//%')",
            name="deep_link_in_app",
        ),
        # Query: a student's inbox, newest first (ids are time-ordered).
        Index("ix_notification_inbox_user_id_id", "user_id", text("id DESC")),
        # Query: the bell's unread count.
        Index(
            "ix_notification_inbox_user_id_unread",
            "user_id",
            postgresql_where=text("read_at IS NULL"),
        ),
    )
