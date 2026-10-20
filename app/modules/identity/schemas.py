"""Request/response DTOs. Field names match what the existing frontend sends (plan D1)."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.security import WeakPasswordError, check_password_policy


def _normalize_email(value: str) -> str:
    return value.strip().lower()


def _validated_password(value: str) -> str:
    try:
        check_password_policy(value)
    except WeakPasswordError as exc:
        raise ValueError(str(exc)) from exc
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


# ── Auth requests ─────────────────────────────────────────────────────────────────────────────


class RegisterIn(BaseModel):
    # extra="ignore": the current frontend also sends `role`, which is never trusted.
    model_config = ConfigDict(extra="ignore")

    full_name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    accept_terms: bool | None = None

    @field_validator("full_name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Enter your name.")
        return cleaned

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("accept_terms")
    @classmethod
    def _terms(cls, value: bool | None) -> bool | None:
        if value is False:
            raise ValueError("Accept the Terms of Service and Privacy Policy to continue.")
        return value


class EmailIn(_Strict):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return _normalize_email(value)


class LoginIn(_Strict):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        return _normalize_email(value)


class SetPasswordIn(_Strict):
    token: str = Field(min_length=10, max_length=256)
    password: str

    @field_validator("password")
    @classmethod
    def _policy(cls, value: str) -> str:
        return _validated_password(value)


class ResetPasswordIn(_Strict):
    token: str = Field(min_length=10, max_length=256)
    new_password: str  # the frontend's reset form sends `new_password`

    @field_validator("new_password")
    @classmethod
    def _policy(cls, value: str) -> str:
        return _validated_password(value)


class ChangePasswordIn(_Strict):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _policy(cls, value: str) -> str:
        return _validated_password(value)


class GoogleIn(_Strict):
    id_token: str = Field(min_length=20, max_length=8192)
    accept_terms: bool | None = None


class RefreshIn(_Strict):
    refresh_token: str = Field(min_length=10, max_length=256)


class LogoutIn(_Strict):
    refresh_token: str | None = Field(default=None, min_length=10, max_length=256)


# ── Responses ─────────────────────────────────────────────────────────────────────────────────


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    avatar_url: str | None
    bio: str | None
    role: str
    status: str
    email_verified: bool
    has_password: bool
    preferred_language: str
    timezone: str
    daily_study_minutes: int | None
    onboarding_completed: bool
    tour_completed: bool
    created_at: datetime


class ConsentIn(BaseModel):
    """Acceptance of the current terms and privacy notice, sent by someone who had no chance to
    tick the box at sign-up (for example a new Google account)."""

    model_config = ConfigDict(extra="forbid")

    accept_terms: bool

    @field_validator("accept_terms")
    @classmethod
    def _must_accept(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Accepting the terms is required.")
        return value


class ConsentDocumentOut(BaseModel):
    current_version: str
    accepted_version: str | None
    accepted_at: datetime | None
    up_to_date: bool


class ConsentStatusOut(BaseModel):
    terms: ConsentDocumentOut
    privacy: ConsentDocumentOut
    up_to_date: bool


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 — the OAuth token type
    expires_in: int
    user: UserOut


class RefreshOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 — the OAuth token type
    expires_in: int


class MessageOut(BaseModel):
    message: str


# ── Profile, onboarding and exam goals ────────────────────────────────────────────────────────

Language = Literal["en", "hi"]
PreparationLevel = Literal["beginner", "intermediate", "advanced"]


class ProfileUpdateIn(_Strict):
    full_name: str | None = Field(default=None, min_length=1, max_length=120)
    bio: str | None = Field(default=None, max_length=500)
    preferred_language: Language | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    daily_study_minutes: int | None = Field(default=None, ge=0, le=1440)

    @field_validator("full_name")
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Enter your name.")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from zoneinfo import available_timezones  # imported lazily: builds a large set

        if value not in available_timezones():
            raise ValueError("Unknown time zone. Use an IANA name such as Asia/Kolkata.")
        return value


class TourIn(_Strict):
    """Mark the website's guided tour as seen (true) or ask to see it again (false)."""

    completed: bool


class ExamGoalIn(_Strict):
    stage_slug: str | None = Field(default=None, max_length=64)
    target_year: int = Field(ge=2024, le=2100)
    preparation_level: PreparationLevel
    goal: str | None = Field(default=None, max_length=500)
    is_primary: bool = False


class OnboardingIn(_Strict):
    preferred_language: Language
    daily_study_minutes: int = Field(ge=0, le=1440)
    exam_slug: str = Field(min_length=1, max_length=64)
    stage_slug: str | None = Field(default=None, max_length=64)
    target_year: int = Field(ge=2024, le=2100)
    preparation_level: PreparationLevel
    goal: str | None = Field(default=None, max_length=500)


class ExamGoalOut(BaseModel):
    exam_slug: str
    exam_name: str
    stage_slug: str | None
    stage_name: str | None
    target_year: int
    preparation_level: str
    goal: str | None
    is_primary: bool


class OnboardingOut(BaseModel):
    user: UserOut
    exam_goals: list[ExamGoalOut]
