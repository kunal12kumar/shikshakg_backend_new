import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin


class Role(StrEnum):
    STUDENT = "student"
    CONTENT_EDITOR = "content_editor"
    ADMIN = "admin"


class UserStatus(StrEnum):
    PENDING_VERIFICATION = "pending_verification"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    ANONYMIZED = "anonymized"


class TokenPurpose(StrEnum):
    VERIFY_EMAIL = "verify_email"
    RESET_PASSWORD = "reset_password"  # noqa: S105 — an enum value, not a password


class RevokeReason(StrEnum):
    ROTATED = "rotated"
    LOGOUT = "logout"
    LOGOUT_ALL = "logout_all"
    PASSWORD_CHANGED = "password_changed"  # noqa: S105 — an enum value
    REUSE_DETECTED = "reuse_detected"


class PreparationLevel(StrEnum):
    BEGINNER = "beginner"
    INTERMEDIATE = "intermediate"
    ADVANCED = "advanced"


def _in(column: str, enum: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(member.value) for member in enum)})"


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(320), unique=True)
    email_verified_at: Mapped[datetime | None]
    full_name: Mapped[str] = mapped_column(String(120))
    avatar_url: Mapped[str | None] = mapped_column(String(1024))
    phone: Mapped[str | None] = mapped_column(String(20))
    bio: Mapped[str | None] = mapped_column(String(500))
    role: Mapped[str] = mapped_column(String(20), server_default=text(f"'{Role.STUDENT}'"))
    status: Mapped[str] = mapped_column(
        String(30), server_default=text(f"'{UserStatus.PENDING_VERIFICATION}'")
    )
    preferred_language: Mapped[str] = mapped_column(String(5), server_default=text("'en'"))
    timezone: Mapped[str] = mapped_column(String(64), server_default=text("'Asia/Kolkata'"))
    daily_study_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    onboarding_completed_at: Mapped[datetime | None]
    tour_completed_at: Mapped[datetime | None]
    last_login_at: Mapped[datetime | None]
    anonymized_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        CheckConstraint(_in("role", Role), name="role_valid"),
        CheckConstraint(_in("status", UserStatus), name="status_valid"),
        CheckConstraint("preferred_language IN ('en', 'hi')", name="language_valid"),
        CheckConstraint(
            "daily_study_minutes IS NULL OR daily_study_minutes BETWEEN 0 AND 1440",
            name="daily_study_minutes_range",
        ),
        # An active account has always proved it owns its email address.
        CheckConstraint(
            "status <> 'active' OR email_verified_at IS NOT NULL", name="active_requires_verified"
        ),
        Index("uq_users_phone", "phone", unique=True, postgresql_where=text("phone IS NOT NULL")),
        # Query: staff searching people by part of an email or name (ILIKE '%text%').
        Index("ix_users_email_trgm", "email", postgresql_using="gin", postgresql_ops={"email": "gin_trgm_ops"}),
        Index(
            "ix_users_full_name_trgm",
            "full_name",
            postgresql_using="gin",
            postgresql_ops={"full_name": "gin_trgm_ops"},
        ),
    )


class PasswordCredential(TimestampMixin, Base):
    """Absent for accounts that only sign in with Google."""

    __tablename__ = "password_credentials"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True
    )
    password_hash: Mapped[str] = mapped_column(Text)
    password_changed_at: Mapped[datetime]


class AuthIdentity(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "auth_identities"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    provider: Mapped[str] = mapped_column(String(20))
    provider_subject: Mapped[str] = mapped_column(String(255))
    email_at_link: Mapped[str] = mapped_column(String(320))

    __table_args__ = (
        UniqueConstraint("provider", "provider_subject"),
        UniqueConstraint("user_id", "provider"),  # one Google account per Shikshag account
        CheckConstraint("provider IN ('google')", name="provider_valid"),
    )


class AuthSession(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One row per refresh token. Rotation creates a new row in the same family; the old row
    is revoked with reason 'rotated'. The id is the `sid` claim of access tokens."""

    __tablename__ = "auth_sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    family_id: Mapped[uuid.UUID]
    refresh_token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    user_agent: Mapped[str | None] = mapped_column(String(512))
    ip: Mapped[str | None] = mapped_column(String(45))
    last_used_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    revoke_reason: Mapped[str | None] = mapped_column(String(30))

    __table_args__ = (
        CheckConstraint(
            f"revoke_reason IS NULL OR {_in('revoke_reason', RevokeReason)}",
            name="revoke_reason_valid",
        ),
        CheckConstraint(
            "(revoked_at IS NULL) = (revoke_reason IS NULL)", name="revocation_consistent"
        ),
        Index(
            "ix_auth_sessions_user_id_active",
            "user_id",
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index("ix_auth_sessions_family_id", "family_id"),
    )


class AuthToken(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Single-use email tokens (verification, password reset). Only the digest is stored."""

    __tablename__ = "auth_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    purpose: Mapped[str] = mapped_column(String(30))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    expires_at: Mapped[datetime]
    consumed_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]  # superseded by a newer token of the same purpose
    source_event_id: Mapped[uuid.UUID | None]

    __table_args__ = (
        CheckConstraint(_in("purpose", TokenPurpose), name="purpose_valid"),
        Index(
            "ix_auth_tokens_user_id_purpose_open",
            "user_id",
            "purpose",
            postgresql_where=text("consumed_at IS NULL AND revoked_at IS NULL"),
        ),
    )


class UserExamGoal(TimestampMixin, Base):
    __tablename__ = "user_exam_goals"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True
    )
    exam_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="RESTRICT"), primary_key=True
    )
    exam_stage_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("exam_stages.id", ondelete="RESTRICT")
    )
    target_year: Mapped[int] = mapped_column(SmallInteger)
    preparation_level: Mapped[str] = mapped_column(String(20))
    goal: Mapped[str | None] = mapped_column(String(500))
    is_primary: Mapped[bool] = mapped_column(server_default=text("false"))

    __table_args__ = (
        CheckConstraint("target_year BETWEEN 2024 AND 2100", name="target_year_range"),
        CheckConstraint(_in("preparation_level", PreparationLevel), name="preparation_level_valid"),
        Index(
            "uq_user_exam_goals_one_primary",
            "user_id",
            unique=True,
            postgresql_where=text("is_primary"),
        ),
        Index("ix_user_exam_goals_exam_id", "exam_id"),
    )


class UserConsent(UUIDPrimaryKeyMixin, Base):
    """DPDP consent records. Stored only when the client explicitly sent acceptance."""

    __tablename__ = "user_consents"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    consent_type: Mapped[str] = mapped_column(String(20))
    document_version: Mapped[str] = mapped_column(String(20))
    method: Mapped[str] = mapped_column(String(20))
    granted_at: Mapped[datetime] = mapped_column(server_default=text("now()"))
    withdrawn_at: Mapped[datetime | None]
    ip: Mapped[str | None] = mapped_column(String(45))

    __table_args__ = (
        CheckConstraint("consent_type IN ('terms', 'privacy', 'marketing')", name="type_valid"),
        CheckConstraint("method IN ('checkbox')", name="method_valid"),
    )
