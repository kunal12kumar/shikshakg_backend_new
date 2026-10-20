"""Identity business logic (plan §8 rows 1-3, §9).

Every public method owns its transaction. Password hashing and Google key lookups happen before
a transaction opens, so no transaction waits on slow work. State changes are conditional UPDATEs
or `INSERT … ON CONFLICT`, so retries and concurrent requests cannot create duplicates.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.cooldown import acquire_cooldown
from app.core.errors import (
    AuthenticationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ServiceUnavailableError,
)
from app.core.ids import uuid7
from app.core.logging import get_logger
from app.core.security import AccessTokenService, PasswordService, digest_token, new_opaque_token
from app.core.time import utcnow
from app.modules.catalog.models import Exam, ExamStage
from app.modules.catalog.service import resolve_exam_stage
from app.modules.identity.google import GoogleIdentity, GoogleTokenError, GoogleTokenVerifier
from app.modules.identity.models import (
    AuthIdentity,
    AuthSession,
    AuthToken,
    PasswordCredential,
    RevokeReason,
    Role,
    TokenPurpose,
    User,
    UserConsent,
    UserExamGoal,
    UserStatus,
)
from app.modules.identity.revocation import SessionRevocations
from app.modules.identity.schemas import (
    ConsentDocumentOut,
    ConsentStatusOut,
    ExamGoalIn,
    ExamGoalOut,
    OnboardingIn,
    ProfileUpdateIn,
    RegisterIn,
    UserOut,
)
from app.platform.audit import record_admin_action
from app.platform.outbox import publish_event

log = get_logger(__name__)

MAX_EXAM_GOALS = 5
_EMAIL_COOLDOWN_SECONDS = 60


@dataclass(frozen=True, slots=True)
class RequestMeta:
    ip: str | None
    user_agent: str | None


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    user: UserOut


def to_user_out(user: User, *, has_password: bool) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        avatar_url=user.avatar_url,
        bio=user.bio,
        role=user.role,
        status=user.status,
        email_verified=user.email_verified_at is not None,
        has_password=has_password,
        preferred_language=user.preferred_language,
        timezone=user.timezone,
        daily_study_minutes=user.daily_study_minutes,
        onboarding_completed=user.onboarding_completed_at is not None,
        tour_completed=user.tour_completed_at is not None,
        created_at=user.created_at,
    )


def _invalid_link() -> BadRequestError:
    return BadRequestError(
        "This link is invalid or has expired. Request a new one.", code="invalid_or_expired_token"
    )


def _invalid_refresh() -> AuthenticationError:
    return AuthenticationError(
        "Your session has expired. Sign in again.", code="invalid_refresh_token"
    )


class IdentityService:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        passwords: PasswordService,
        access_tokens: AccessTokenService,
        google: GoogleTokenVerifier,
        revocations: SessionRevocations,
    ) -> None:
        self.settings = settings
        self._sessions = session_factory
        self._redis = redis
        self.passwords = passwords
        self.access_tokens = access_tokens
        self._google = google
        self.revocations = revocations
        self._refresh_ttl = timedelta(days=settings.REFRESH_TOKEN_TTL_DAYS)

    # ── helpers ──────────────────────────────────────────────────────────────────────────────

    async def _has_password(self, session: AsyncSession, user_id: uuid.UUID) -> bool:
        return await session.get(PasswordCredential, user_id) is not None

    async def _create_session(
        self,
        session: AsyncSession,
        user: User,
        meta: RequestMeta,
        *,
        family_id: uuid.UUID | None = None,
        has_password: bool,
    ) -> IssuedTokens:
        raw = new_opaque_token()
        now = utcnow()
        session_row = AuthSession(
            id=uuid7(),
            user_id=user.id,
            family_id=family_id or uuid7(),
            refresh_token_hash=digest_token(raw),
            user_agent=(meta.user_agent or "")[:512] or None,
            ip=meta.ip,
            last_used_at=now,
            expires_at=now + self._refresh_ttl,
        )
        session.add(session_row)
        await session.flush()
        access, _ = self.access_tokens.issue(
            user_id=user.id, session_id=session_row.id, role=user.role
        )
        return IssuedTokens(
            access_token=access,
            refresh_token=raw,
            expires_in=int(self.access_tokens.ttl.total_seconds()),
            user=to_user_out(user, has_password=has_password),
        )

    async def _record_consents(
        self, session: AsyncSession, user_id: uuid.UUID, ip: str | None
    ) -> None:
        for consent_type, version in (
            ("terms", self.settings.LEGAL_TERMS_VERSION),
            ("privacy", self.settings.LEGAL_PRIVACY_VERSION),
        ):
            session.add(
                UserConsent(
                    user_id=user_id,
                    consent_type=consent_type,
                    document_version=version,
                    method="checkbox",
                    ip=ip,
                )
            )

    async def consent_status(self, user_id: uuid.UUID) -> ConsentStatusOut:
        """Which version of the terms and privacy notice the person last accepted."""
        async with self._sessions() as session:
            return await self._consent_status(session, user_id)

    async def _consent_status(self, session: AsyncSession, user_id: uuid.UUID) -> ConsentStatusOut:
        current = {
            "terms": self.settings.LEGAL_TERMS_VERSION,
            "privacy": self.settings.LEGAL_PRIVACY_VERSION,
        }
        rows = (
            await session.execute(
                select(UserConsent.consent_type, UserConsent.document_version, UserConsent.granted_at)
                .where(
                    UserConsent.user_id == user_id,
                    UserConsent.consent_type.in_(current),
                    UserConsent.withdrawn_at.is_(None),
                )
                .order_by(UserConsent.granted_at)
            )
        ).all()
        last: dict[str, tuple[str, datetime]] = {kind: (version, at) for kind, version, at in rows}
        documents = {
            kind: ConsentDocumentOut(
                current_version=version,
                accepted_version=last[kind][0] if kind in last else None,
                accepted_at=last[kind][1] if kind in last else None,
                up_to_date=kind in last and last[kind][0] == version,
            )
            for kind, version in current.items()
        }
        return ConsentStatusOut(
            terms=documents["terms"],
            privacy=documents["privacy"],
            up_to_date=all(d.up_to_date for d in documents.values()),
        )

    async def record_consent(self, user_id: uuid.UUID, ip: str | None) -> ConsentStatusOut:
        """Record acceptance of the current terms and privacy notice. Safe to repeat: a version
        already accepted is not recorded twice."""
        async with self._sessions() as session, session.begin():
            user = await session.get(User, user_id, with_for_update=True)  # serialises repeats
            if user is None:
                raise NotFoundError()
            before = await self._consent_status(session, user_id)
            missing = [
                (kind, version)
                for kind, version, doc in (
                    ("terms", self.settings.LEGAL_TERMS_VERSION, before.terms),
                    ("privacy", self.settings.LEGAL_PRIVACY_VERSION, before.privacy),
                )
                if not doc.up_to_date
            ]
            for kind, version in missing:
                session.add(
                    UserConsent(
                        user_id=user_id,
                        consent_type=kind,
                        document_version=version,
                        method="checkbox",
                        ip=ip,
                    )
                )
            await session.flush()
            return await self._consent_status(session, user_id)

    async def _set_password(
        self, session: AsyncSession, user_id: uuid.UUID, password_hash: str
    ) -> None:
        now = utcnow()
        stmt = insert(PasswordCredential).values(
            user_id=user_id, password_hash=password_hash, password_changed_at=now
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[PasswordCredential.user_id],
                set_={"password_hash": stmt.excluded.password_hash, "password_changed_at": now},
            )
        )

    async def _revoke_user_sessions(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        reason: RevokeReason,
        *,
        keep: uuid.UUID | None = None,
    ) -> list[uuid.UUID]:
        conditions = [AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None)]
        if keep is not None:
            conditions.append(AuthSession.id != keep)
        result = await session.execute(
            update(AuthSession)
            .where(*conditions)
            .values(revoked_at=utcnow(), revoke_reason=reason.value)
            .returning(AuthSession.id)
        )
        return list(result.scalars())

    async def _consume_token(
        self, session: AsyncSession, raw: str, purpose: TokenPurpose
    ) -> uuid.UUID:
        user_id = (
            await session.execute(
                update(AuthToken)
                .where(
                    AuthToken.token_hash == digest_token(raw),
                    AuthToken.purpose == purpose.value,
                    AuthToken.consumed_at.is_(None),
                    AuthToken.revoked_at.is_(None),
                    AuthToken.expires_at > func.now(),
                )
                .values(consumed_at=func.now())
                .returning(AuthToken.user_id)
            )
        ).scalar_one_or_none()
        if user_id is None:
            raise _invalid_link()
        return user_id

    async def _request_email(
        self, session: AsyncSession, user_id: uuid.UUID, event_type: str
    ) -> None:
        # One email per user per minute, however many requests arrive (plan §8 row 1).
        if await acquire_cooldown(self._redis, f"{event_type}:{user_id}", _EMAIL_COOLDOWN_SECONDS):
            await publish_event(
                session,
                event_type=event_type,
                aggregate_type="user",
                aggregate_id=user_id,
                payload={"user_id": str(user_id)},
            )

    # ── registration and activation ──────────────────────────────────────────────────────────

    async def register(self, data: RegisterIn, meta: RequestMeta) -> None:
        """Always succeeds from the caller's point of view (no account enumeration)."""
        async with self._sessions() as session, session.begin():
            new_id = (
                await session.execute(
                    insert(User)
                    .values(id=uuid7(), email=data.email, full_name=data.full_name)
                    .on_conflict_do_nothing(index_elements=[User.email])
                    .returning(User.id)
                )
            ).scalar_one_or_none()
            if new_id is not None:
                if data.accept_terms:
                    await self._record_consents(session, new_id, meta.ip)
                await self._request_email(session, new_id, "identity.verification_email_requested")
                return
            existing = await session.scalar(select(User).where(User.email == data.email))
            if existing is not None and existing.status == UserStatus.PENDING_VERIFICATION:
                # They registered before but never activated: send a fresh link.
                await self._request_email(
                    session, existing.id, "identity.verification_email_requested"
                )

    async def resend_verification(self, email: str) -> None:
        async with self._sessions() as session, session.begin():
            user = await session.scalar(select(User).where(User.email == email))
            if user is not None and user.status == UserStatus.PENDING_VERIFICATION:
                await self._request_email(session, user.id, "identity.verification_email_requested")

    async def set_password(self, raw_token: str, password: str, meta: RequestMeta) -> IssuedTokens:
        password_hash = await self.passwords.hash_async(password)
        async with self._sessions() as session, session.begin():
            user_id = await self._consume_token(session, raw_token, TokenPurpose.VERIFY_EMAIL)
            user = await session.get(User, user_id, with_for_update=True)
            if user is None or user.status in (UserStatus.SUSPENDED, UserStatus.ANONYMIZED):
                raise PermissionDeniedError(
                    "This account can't be activated. Contact support.", code="account_unavailable"
                )
            await self._set_password(session, user.id, password_hash)
            now = utcnow()
            user.status = UserStatus.ACTIVE
            user.email_verified_at = user.email_verified_at or now
            user.last_login_at = now
            await session.flush()
            return await self._create_session(session, user, meta, has_password=True)

    # ── sign-in ──────────────────────────────────────────────────────────────────────────────

    async def login(self, email: str, password: str, meta: RequestMeta) -> IssuedTokens:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(User, PasswordCredential.password_hash)
                    .outerjoin(PasswordCredential, PasswordCredential.user_id == User.id)
                    .where(User.email == email)
                )
            ).first()
        user, password_hash = (row[0], row[1]) if row is not None else (None, None)
        # Always run Argon2 (against a dummy hash if needed) so timing doesn't reveal accounts.
        if not await self.passwords.verify_async(password_hash, password) or user is None:
            raise AuthenticationError("Incorrect email or password.", code="invalid_credentials")
        if user.status == UserStatus.SUSPENDED:
            raise PermissionDeniedError(
                "This account is suspended. Contact support.", code="account_suspended"
            )
        if user.status != UserStatus.ACTIVE:
            raise AuthenticationError("Incorrect email or password.", code="invalid_credentials")
        async with self._sessions() as session, session.begin():
            locked = await session.get(User, user.id, with_for_update=True)
            assert locked is not None  # noqa: S101 — users are never deleted
            if password_hash is not None and self.passwords.needs_rehash(password_hash):
                await self._set_password(
                    session, locked.id, await self.passwords.hash_async(password)
                )
            locked.last_login_at = utcnow()
            await session.flush()
            return await self._create_session(session, locked, meta, has_password=True)

    async def google_sign_in(
        self, id_token: str, accept_terms: bool | None, meta: RequestMeta
    ) -> IssuedTokens:
        if not self._google.enabled:
            raise ServiceUnavailableError(
                "Google sign-in isn't available right now.", code="google_signin_disabled"
            )
        try:
            identity = await self._google.verify_async(id_token)
        except GoogleTokenError as exc:
            log.info("auth.google_rejected", reason=str(exc))
            raise AuthenticationError(
                "Google sign-in failed. Please try again.", code="google_token_invalid"
            ) from exc

        for attempt in range(3):
            try:
                return await self._google_link_and_sign_in(identity, accept_terms, meta)
            except IntegrityError:
                # Lost a race with a concurrent first sign-in for the same person: retry and
                # find the row the other request created.
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    async def _google_link_and_sign_in(
        self, identity: GoogleIdentity, accept_terms: bool | None, meta: RequestMeta
    ) -> IssuedTokens:
        async with self._sessions() as session, session.begin():
            user = await session.scalar(
                select(User)
                .join(AuthIdentity, AuthIdentity.user_id == User.id)
                .where(
                    AuthIdentity.provider == "google",
                    AuthIdentity.provider_subject == identity.subject,
                )
                .with_for_update(of=User)
            )
            if user is None:
                user = await session.scalar(
                    select(User).where(User.email == identity.email).with_for_update()
                )
                if user is None:
                    now = utcnow()
                    new_id = (
                        await session.execute(
                            insert(User)
                            .values(
                                id=uuid7(),
                                email=identity.email,
                                full_name=(identity.full_name or identity.email.split("@")[0])[
                                    :120
                                ],
                                avatar_url=identity.picture,
                                status=UserStatus.ACTIVE.value,
                                email_verified_at=now,
                            )
                            .on_conflict_do_nothing(index_elements=[User.email])
                            .returning(User.id)
                        )
                    ).scalar_one_or_none()
                    if new_id is not None and accept_terms:
                        await self._record_consents(session, new_id, meta.ip)
                    # new_id is None when a concurrent first sign-in created the row: ON CONFLICT
                    # waited for it to commit, so this READ COMMITTED query now sees it.
                    user = await session.scalar(
                        select(User).where(User.email == identity.email).with_for_update()
                    )
                    assert user is not None  # noqa: S101
                await session.execute(
                    insert(AuthIdentity)
                    .values(
                        id=uuid7(),
                        user_id=user.id,
                        provider="google",
                        provider_subject=identity.subject,
                        email_at_link=identity.email,
                    )
                    .on_conflict_do_nothing()
                )
                linked_to = await session.scalar(
                    select(AuthIdentity.user_id).where(
                        AuthIdentity.provider == "google",
                        AuthIdentity.provider_subject == identity.subject,
                    )
                )
                if linked_to != user.id:
                    raise ConflictError(
                        "This email is already linked to a different Google account.",
                        code="google_account_conflict",
                    )
            if user.status == UserStatus.SUSPENDED:
                raise PermissionDeniedError(
                    "This account is suspended. Contact support.", code="account_suspended"
                )
            if user.status == UserStatus.ANONYMIZED:
                raise AuthenticationError(
                    "This account no longer exists.", code="account_unavailable"
                )
            now = utcnow()
            if user.status == UserStatus.PENDING_VERIFICATION:
                # Google has verified the address, which is what activation proves.
                user.status = UserStatus.ACTIVE
                user.email_verified_at = user.email_verified_at or now
            user.last_login_at = now
            await session.flush()
            has_password = await self._has_password(session, user.id)
            return await self._create_session(session, user, meta, has_password=has_password)

    # ── sessions ─────────────────────────────────────────────────────────────────────────────

    async def refresh(self, raw_refresh: str, meta: RequestMeta) -> IssuedTokens:
        token_hash = digest_token(raw_refresh)
        now = utcnow()
        reuse_revoked: list[uuid.UUID] | None = None
        async with self._sessions() as session, session.begin():
            rotated = (
                await session.execute(
                    update(AuthSession)
                    .where(
                        AuthSession.refresh_token_hash == token_hash,
                        AuthSession.revoked_at.is_(None),
                        AuthSession.expires_at > now,
                    )
                    .values(
                        revoked_at=now, revoke_reason=RevokeReason.ROTATED.value, last_used_at=now
                    )
                    .returning(AuthSession.user_id, AuthSession.family_id)
                )
            ).first()
            if rotated is not None:
                user_id, family_id = rotated
            else:
                old = await session.scalar(
                    select(AuthSession).where(AuthSession.refresh_token_hash == token_hash)
                )
                if (
                    old is None
                    or old.expires_at <= now
                    or old.revoke_reason != RevokeReason.ROTATED
                ):
                    raise _invalid_refresh()
                grace = timedelta(seconds=self.settings.REFRESH_REUSE_GRACE_SECONDS)
                assert old.revoked_at is not None  # noqa: S101 — guaranteed by the check constraint
                if old.revoked_at >= now - grace:
                    # Two tabs refreshed with the same token at once: allow a sibling session,
                    # but only while the family is still alive (not logged out or compromised).
                    alive = await session.scalar(
                        select(func.count())
                        .select_from(AuthSession)
                        .where(
                            AuthSession.family_id == old.family_id, AuthSession.revoked_at.is_(None)
                        )
                    )
                    if not alive:
                        raise _invalid_refresh()
                    user_id, family_id = old.user_id, old.family_id
                else:
                    # A rotated token came back long after rotation: assume it was stolen and
                    # end every session in the family (plan §8 row 3).
                    reuse_revoked = list(
                        (
                            await session.execute(
                                update(AuthSession)
                                .where(
                                    AuthSession.family_id == old.family_id,
                                    AuthSession.revoked_at.is_(None),
                                )
                                .values(
                                    revoked_at=now, revoke_reason=RevokeReason.REUSE_DETECTED.value
                                )
                                .returning(AuthSession.id)
                            )
                        ).scalars()
                    )
                    log.warning(
                        "auth.refresh_token_reuse_detected",
                        user_id=str(old.user_id),
                        family_id=str(old.family_id),
                        revoked_sessions=len(reuse_revoked),
                    )
            if reuse_revoked is None:
                user = await session.get(User, user_id)
                if user is None or user.status != UserStatus.ACTIVE:
                    raise _invalid_refresh()
                has_password = await self._has_password(session, user.id)
                issued = await self._create_session(
                    session, user, meta, family_id=family_id, has_password=has_password
                )
        if reuse_revoked is not None:
            await self.revocations.revoke(reuse_revoked)
            raise _invalid_refresh()
        return issued

    async def logout(
        self, user_id: uuid.UUID, session_id: uuid.UUID, raw_refresh: str | None
    ) -> None:
        async with self._sessions() as session, session.begin():
            conditions = [AuthSession.id == session_id]
            if raw_refresh:
                conditions = [
                    (AuthSession.id == session_id)
                    | (AuthSession.refresh_token_hash == digest_token(raw_refresh))
                ]
            revoked = list(
                (
                    await session.execute(
                        update(AuthSession)
                        .where(
                            *conditions,
                            AuthSession.user_id == user_id,
                            AuthSession.revoked_at.is_(None),
                        )
                        .values(revoked_at=utcnow(), revoke_reason=RevokeReason.LOGOUT.value)
                        .returning(AuthSession.id)
                    )
                ).scalars()
            )
        await self.revocations.revoke([*revoked, session_id])

    async def logout_all(self, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            revoked = await self._revoke_user_sessions(session, user_id, RevokeReason.LOGOUT_ALL)
        await self.revocations.revoke([*revoked, session_id])

    # ── passwords ────────────────────────────────────────────────────────────────────────────

    async def forgot_password(self, email: str) -> None:
        async with self._sessions() as session, session.begin():
            user = await session.scalar(select(User).where(User.email == email))
            if user is not None and user.status in (
                UserStatus.PENDING_VERIFICATION,
                UserStatus.ACTIVE,
            ):
                await self._request_email(session, user.id, "identity.password_reset_requested")

    async def reset_password(self, raw_token: str, new_password: str) -> None:
        password_hash = await self.passwords.hash_async(new_password)
        async with self._sessions() as session, session.begin():
            user_id = await self._consume_token(session, raw_token, TokenPurpose.RESET_PASSWORD)
            user = await session.get(User, user_id, with_for_update=True)
            if user is None or user.status in (UserStatus.SUSPENDED, UserStatus.ANONYMIZED):
                raise PermissionDeniedError(
                    "This account can't be reset. Contact support.", code="account_unavailable"
                )
            await self._set_password(session, user.id, password_hash)
            if user.status == UserStatus.PENDING_VERIFICATION:
                user.status = UserStatus.ACTIVE  # the reset link proves they own the email
            user.email_verified_at = user.email_verified_at or utcnow()
            revoked = await self._revoke_user_sessions(
                session, user.id, RevokeReason.PASSWORD_CHANGED
            )
        await self.revocations.revoke(revoked)

    async def change_password(
        self, user_id: uuid.UUID, session_id: uuid.UUID, current: str, new: str
    ) -> None:
        async with self._sessions() as session:
            credential = await session.get(PasswordCredential, user_id)
        if credential is None:
            raise ConflictError(
                "Your account doesn't have a password yet. Use 'Forgot password' to set one.",
                code="no_password_set",
            )
        # 400, not 401: a 401 would make the frontend treat the session as expired.
        if not await self.passwords.verify_async(credential.password_hash, current):
            raise BadRequestError(
                "Your current password is incorrect.", code="current_password_incorrect"
            )
        password_hash = await self.passwords.hash_async(new)
        async with self._sessions() as session, session.begin():
            await self._set_password(session, user_id, password_hash)
            revoked = await self._revoke_user_sessions(
                session, user_id, RevokeReason.PASSWORD_CHANGED, keep=session_id
            )
        await self.revocations.revoke(revoked)

    # ── profile, onboarding and exam goals ──────────────────────────────────────────────────

    async def get_profile(self, user_id: uuid.UUID) -> UserOut:
        async with self._sessions() as session:
            user = await session.get(User, user_id)
            if user is None:
                raise NotFoundError()
            return to_user_out(user, has_password=await self._has_password(session, user_id))

    async def update_profile(self, user_id: uuid.UUID, data: ProfileUpdateIn) -> UserOut:
        changes = data.model_dump(exclude_unset=True)
        # Required columns treat an explicit null as "no change"; optional ones clear.
        for required in ("full_name", "preferred_language", "timezone"):
            if changes.get(required, "") is None:
                changes.pop(required)
        async with self._sessions() as session, session.begin():
            user = await session.get(User, user_id, with_for_update=True)
            if user is None:
                raise NotFoundError()
            for field, value in changes.items():
                setattr(user, field, value)
            await session.flush()
            return to_user_out(user, has_password=await self._has_password(session, user_id))

    async def set_tour_completed(self, user_id: uuid.UUID, completed: bool) -> UserOut:
        async with self._sessions() as session, session.begin():
            user = await session.get(User, user_id, with_for_update=True)
            if user is None:
                raise NotFoundError()
            if completed:
                user.tour_completed_at = user.tour_completed_at or utcnow()
            else:
                user.tour_completed_at = None
            await session.flush()
            return to_user_out(user, has_password=await self._has_password(session, user_id))

    async def _goals(self, session: AsyncSession, user_id: uuid.UUID) -> list[ExamGoalOut]:
        rows = await session.execute(
            select(UserExamGoal, Exam.slug, Exam.name, ExamStage.slug, ExamStage.name)
            .join(Exam, Exam.id == UserExamGoal.exam_id)
            .outerjoin(ExamStage, ExamStage.id == UserExamGoal.exam_stage_id)
            .where(UserExamGoal.user_id == user_id)
            .order_by(UserExamGoal.is_primary.desc(), Exam.name)
        )
        return [
            ExamGoalOut(
                exam_slug=exam_slug,
                exam_name=exam_name,
                stage_slug=stage_slug,
                stage_name=stage_name,
                target_year=goal.target_year,
                preparation_level=goal.preparation_level,
                goal=goal.goal,
                is_primary=goal.is_primary,
            )
            for goal, exam_slug, exam_name, stage_slug, stage_name in rows
        ]

    async def list_goals(self, user_id: uuid.UUID) -> list[ExamGoalOut]:
        async with self._sessions() as session:
            return await self._goals(session, user_id)

    async def _upsert_goal(
        self, session: AsyncSession, user_id: uuid.UUID, exam_slug: str, data: ExamGoalIn
    ) -> None:
        exam, stage = await resolve_exam_stage(session, exam_slug, data.stage_slug)
        existing = await session.get(UserExamGoal, (user_id, exam.id))
        if existing is None:
            count = await session.scalar(
                select(func.count())
                .select_from(UserExamGoal)
                .where(UserExamGoal.user_id == user_id)
            )
            if (count or 0) >= MAX_EXAM_GOALS:
                raise ConflictError(
                    f"You can follow at most {MAX_EXAM_GOALS} exams. Remove one first.",
                    code="too_many_exam_goals",
                )
        if data.is_primary:
            await session.execute(
                update(UserExamGoal)
                .where(UserExamGoal.user_id == user_id, UserExamGoal.exam_id != exam.id)
                .values(is_primary=False)
            )
        values = {
            "exam_stage_id": stage.id if stage else None,
            "target_year": data.target_year,
            "preparation_level": data.preparation_level,
            "goal": data.goal,
            "is_primary": data.is_primary,
        }
        stmt = insert(UserExamGoal).values(user_id=user_id, exam_id=exam.id, **values)
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[UserExamGoal.user_id, UserExamGoal.exam_id], set_=values
            )
        )

    async def upsert_goal(
        self, user_id: uuid.UUID, exam_slug: str, data: ExamGoalIn
    ) -> list[ExamGoalOut]:
        async with self._sessions() as session, session.begin():
            # Serialise goal changes per user: "clear other primaries, then set this one" reads
            # and writes several rows (plan §6.3: FOR UPDATE only where read-decide-write).
            await session.get(User, user_id, with_for_update=True)
            await self._upsert_goal(session, user_id, exam_slug, data)
            return await self._goals(session, user_id)

    async def delete_goal(self, user_id: uuid.UUID, exam_slug: str) -> None:
        async with self._sessions() as session, session.begin():
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
            deleted = await session.execute(
                delete(UserExamGoal)
                .where(UserExamGoal.user_id == user_id, UserExamGoal.exam_id == exam_id)
                .returning(UserExamGoal.exam_id)
            )
            if deleted.first() is None:
                raise NotFoundError("You aren't following this exam.")

    async def complete_onboarding(
        self, user_id: uuid.UUID, data: OnboardingIn
    ) -> tuple[UserOut, list[ExamGoalOut]]:
        goal = ExamGoalIn(
            stage_slug=data.stage_slug,
            target_year=data.target_year,
            preparation_level=data.preparation_level,
            goal=data.goal,
            is_primary=True,
        )
        async with self._sessions() as session, session.begin():
            user = await session.get(User, user_id, with_for_update=True)
            if user is None:
                raise NotFoundError()
            await self._upsert_goal(session, user_id, data.exam_slug, goal)
            user.preferred_language = data.preferred_language
            user.daily_study_minutes = data.daily_study_minutes
            user.onboarding_completed_at = user.onboarding_completed_at or utcnow()
            await session.flush()
            return (
                to_user_out(user, has_password=await self._has_password(session, user_id)),
                await self._goals(session, user_id),
            )

    # ── operator actions (CLI) ───────────────────────────────────────────────────────────────

    async def grant_role(self, email: str, full_name: str, role: Role) -> tuple[uuid.UUID, bool]:
        """Promote an existing account, or create a pending one and send its activation email.
        Returns (user_id, created)."""
        email = email.strip().lower()
        async with self._sessions() as session, session.begin():
            user = await session.scalar(select(User).where(User.email == email).with_for_update())
            created = user is None
            if user is None:
                user = User(id=uuid7(), email=email, full_name=full_name, role=role.value)
                session.add(user)
                await session.flush()
                await publish_event(
                    session,
                    event_type="identity.verification_email_requested",
                    aggregate_type="user",
                    aggregate_id=user.id,
                    payload={"user_id": str(user.id)},
                )
                before = None
            else:
                before = {"role": user.role}
                user.role = role.value
            await record_admin_action(
                session,
                actor_user_id=None,
                action="user.role_granted",
                entity_type="user",
                entity_id=user.id,
                before=before,
                after={"role": role.value},
            )
            return user.id, created
