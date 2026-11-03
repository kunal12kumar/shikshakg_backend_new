"""The AI tutor (phase 20a): a chat about exam preparation, one session per topic of study.

Safety, in the order a message meets it:

* Only the student's own session is readable or writable (another student's is "not found").
* The student's text is length-limited and handed to the model only inside fenced tags, together
  with the earlier turns, so it is data and never part of the instructions.
* Each reply costs one unit of a daily tutor quota, charged before the model is called under an
  idempotency key, and given back if no reply is stored (provider down, or a reply refused).
* The reply is checked before it is stored: no link, HTML or markdown link, not empty, not too
  long. A refused reply is not stored and the student is not charged; the session counts it so
  staff can find conversations worth reading.
* Staff can read any conversation only as administrators, and each read is written to the action
  log.
"""

import asyncio
import re
import uuid
from datetime import datetime
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, ExternalServiceError, NotFoundError
from app.core.logging import get_logger
from app.core.pagination import PageParams, build_page, decode_cursor
from app.core.time import utcnow
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.ai.checks import unsafe_markup
from app.modules.ai.policy import PolicyService
from app.modules.ai.quota import QuotaService, tutor_charge
from app.modules.aitutor.models import TutorMessage, TutorSession
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import Exam
from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.identity.models import Role, User
from app.platform.audit import record_admin_action
from app.platform.llm.bedrock import BedrockClient, LLMError
from app.platform.llm.costs import estimate_cost_usd
from app.platform.llm.prompts import Prompt, load_prompt
from app.platform.llm.semaphore import DistributedSemaphore

log = get_logger(__name__)

MAX_SESSIONS = 50  # per student; delete one to start another
MAX_MESSAGES = 100  # per session, both sides
MAX_QUESTION_CHARS = 1000
MAX_REPLY_CHARS = 2400
DEFAULT_TITLE = "New chat"
_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}
_LANGUAGE_NAMES = {"hi": "Hindi (Devanagari script)", "en": "English"}
# Fence markers a student could type to close the fence early; they are neutralised in the text.
_FENCE = re.compile(r"</?\s*(conversation|student_message|tutor_message)\s*>", re.I)


class CreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_slug: str = Field(min_length=1, max_length=64)
    title: str | None = Field(default=None, max_length=80)

    @field_validator("title")
    @classmethod
    def _title(cls, value: str | None) -> str | None:
        value = " ".join((value or "").split())
        return value or None


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Write a question first.")
        return value


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: uuid.UUID
    was_helpful: bool


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=200)


class SessionOut(BaseModel):
    id: uuid.UUID
    title: str
    exam_slug: str
    created_at: datetime
    message_count: int


class MessageOut(BaseModel):
    id: uuid.UUID
    role: str
    text: str
    created_at: datetime
    was_helpful: bool | None = None


class SessionDetailOut(SessionOut):
    messages: list[MessageOut]


def sanitize(text: str) -> str:
    """Stop a message from closing the fence it is placed in."""
    return _FENCE.sub("", text)


def validate_reply(text: str) -> str | None:
    """None when the reply may be shown, else the reason it may not."""
    if not text.strip():
        return "the reply is empty"
    if len(text) > MAX_REPLY_CHARS:
        return "the reply is too long"
    return unsafe_markup(text)


class TutorService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        bedrock: BedrockClient | None = None,
        model_id: str,
        semaphore: DistributedSemaphore | None = None,
        policies: PolicyService,
        quota: QuotaService,
        prompt: Prompt | None = None,
        temperature: float = 0.4,
    ) -> None:
        self._sessions = session_factory
        self._bedrock = bedrock
        self._model_id = model_id
        self._semaphore = semaphore
        self._policies = policies
        self._quota = quota
        self._prompt = prompt
        self._temperature = temperature

    # ── a student's own conversations ───────────────────────────────────────────────────────

    async def create(self, user: User, data: CreateIn) -> SessionOut:
        async with self._sessions() as session, session.begin():
            exam = await exam_by_slug(session, data.exam_slug)
            # Serialise one student's creates so the cap cannot be passed by a double click.
            await session.execute(select(User.id).where(User.id == user.id).with_for_update())
            count = await session.scalar(
                select(func.count()).select_from(TutorSession).where(TutorSession.user_id == user.id)
            )
            if (count or 0) >= MAX_SESSIONS:
                raise ConflictError(
                    "You have a lot of chats. Delete one to start a new one.",
                    code="too_many_sessions",
                )
            row = TutorSession(
                user_id=user.id, exam_id=exam.id, title=data.title or DEFAULT_TITLE
            )
            session.add(row)
            await session.flush()
            await session.refresh(row)
            return _session_out(row, exam.slug)

    async def list_sessions(self, user: User) -> list[SessionOut]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(TutorSession, Exam.slug)
                    .join(Exam, Exam.id == TutorSession.exam_id)
                    .where(TutorSession.user_id == user.id)
                    .order_by(TutorSession.id.desc())
                    .limit(MAX_SESSIONS)
                )
            ).all()
        return [_session_out(s, slug) for s, slug in rows]

    async def get(self, user: User, session_id: uuid.UUID) -> SessionDetailOut:
        async with self._sessions() as session:
            row, slug = await _own(session, user, session_id)
            messages = await _messages(session, session_id)
            return SessionDetailOut(
                **_session_out(row, slug).model_dump(), messages=[_message_out(m) for m in messages]
            )

    async def delete(self, user: User, session_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            await _own(session, user, session_id)
            await session.execute(delete(TutorSession).where(TutorSession.id == session_id))

    async def feedback(self, user: User, session_id: uuid.UUID, data: FeedbackIn) -> None:
        async with self._sessions() as session, session.begin():
            await _own(session, user, session_id)
            message = await session.scalar(
                select(TutorMessage).where(
                    TutorMessage.id == data.message_id, TutorMessage.session_id == session_id
                )
            )
            if message is None:
                raise NotFoundError("Message not found.", code="message_not_found")
            if message.role != "tutor":
                raise ConflictError(
                    "Only the tutor's replies can be rated.", code="not_a_tutor_message"
                )
            message.was_helpful = data.was_helpful

    async def quota(self, user: User, exam_slug: str) -> dict[str, Any]:
        async with self._sessions() as session:
            exam = await exam_by_slug(session, exam_slug)
            charge = await self._charge_for(session, user, exam.id)
            [status] = await self._quota.status(session, user.id, [charge])
        return _quota_out(status.remaining, status.limit, status.resets_at)

    # ── a turn ──────────────────────────────────────────────────────────────────────────────

    async def send(
        self, user: User, session_id: uuid.UUID, data: MessageIn, idempotency_key: str | None
    ) -> dict[str, Any]:
        async with self._sessions() as session:
            row, slug = await _own(session, user, session_id)
            if idempotency_key:
                done = await _stored_turn(session, session_id, idempotency_key)
                if done is not None:
                    return await self._turn_out(session, user, row.exam_id, *done)
            if row.message_count >= MAX_MESSAGES:
                raise ConflictError(
                    "This chat is full. Start a new chat to keep going.", code="session_full"
                )
            policy = await self._policies.get_effective(row.exam_id, session=session)
            history = await _recent(session, session_id, policy.values.tutor_history_messages)
            title, exam_id = row.title, row.exam_id

        # A fresh key per attempt: a retried turn is answered from what was stored (above), so the
        # client's key must not decide whether this attempt is charged after an earlier refund.
        key = f"tutor:{session_id}:{uuid.uuid4()}"
        await self._charge(user, exam_id, key)
        try:
            reply, usage = await self._ask(user, slug, history, data.text, policy.values)
        except (LLMError, ExternalServiceError) as exc:
            await self._refund(user, key)
            log.warning("ai.tutor_failed", error=type(exc).__name__, session_id=str(session_id))
            raise ExternalServiceError(
                "The tutor could not answer right now. You were not charged. Please try again.",
                code="tutor_unavailable",
            ) from exc
        problem = validate_reply(reply)
        if problem is not None:
            await self._refund(user, key)
            await self._count_blocked(session_id)
            log.warning("ai.tutor_reply_refused", reason=problem, session_id=str(session_id))
            raise ExternalServiceError(
                "The tutor could not give a safe answer to that. You were not charged. "
                "Try asking it in a different way.",
                code="tutor_reply_blocked",
            )
        try:
            async with self._sessions() as session, session.begin():
                student = TutorMessage(
                    session_id=session_id,
                    role="student",
                    text=data.text,
                    idempotency_key=idempotency_key,
                )
                session.add(student)
                await session.flush()
                tutor = TutorMessage(
                    session_id=session_id,
                    role="tutor",
                    text=reply.strip(),
                    model=self._model_id,
                    input_tokens=usage[0],
                    output_tokens=usage[1],
                )
                session.add(tutor)
                await session.flush()
                values: dict[str, Any] = {"message_count": TutorSession.message_count + 2}
                if title == DEFAULT_TITLE:
                    values["title"] = _title_from(data.text)
                await session.execute(
                    update(TutorSession).where(TutorSession.id == session_id).values(**values)
                )
                await session.refresh(student)
                await session.refresh(tutor)
                result = (_message_out(student), _message_out(tutor))
        except IntegrityError as exc:
            if violation(exc).sqlstate != UNIQUE_VIOLATION or not idempotency_key:
                raise
            # The same turn was saved by a concurrent retry; hand back that one.
            await self._refund(user, key)
            async with self._sessions() as session:
                done = await _stored_turn(session, session_id, idempotency_key)
                if done is None:
                    raise
                return await self._turn_out(session, user, exam_id, *done)
        log.info(
            "ai.tutor_reply",
            session_id=str(session_id),
            model=self._model_id,
            input_tokens=usage[0],
            output_tokens=usage[1],
            cost_usd=str(
                estimate_cost_usd(self._model_id, input_tokens=usage[0], output_tokens=usage[1])
            ),
        )
        async with self._sessions() as session:
            quota = await self._quota_for(session, user, exam_id)
        return {
            "student": result[0].model_dump(mode="json"),
            "tutor": result[1].model_dump(mode="json"),
            "quota": quota,
        }

    # ── staff (administrators only; the routes enforce it) ─────────────────────────────────

    async def admin_list(
        self,
        page: PageParams,
        *,
        flagged: bool | None,
        thumbs_down: bool | None,
        reviewed: bool | None,
        exam_slug: str | None,
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        down = exists().where(
            TutorMessage.session_id == TutorSession.id, TutorMessage.was_helpful.is_(False)
        )
        query = (
            select(TutorSession, Exam.slug, User.email)
            .join(Exam, Exam.id == TutorSession.exam_id)
            .join(User, User.id == TutorSession.user_id)
            .order_by(TutorSession.id.desc())
            .limit(page.limit + 1)
        )
        if flagged is not None:
            query = query.where(
                TutorSession.blocked_replies > 0 if flagged else TutorSession.blocked_replies == 0
            )
        if thumbs_down is not None:
            query = query.where(down if thumbs_down else ~down)
        if reviewed is not None:
            query = query.where(
                TutorSession.reviewed_at.is_not(None) if reviewed else TutorSession.reviewed_at.is_(None)
            )
        if exam_slug is not None:
            query = query.where(Exam.slug == exam_slug)
        if after is not None:
            query = query.where(TutorSession.id < after)
        async with self._sessions() as session:
            rows = (await session.execute(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda r: (r[0].id,)
            )
            ids = [r[0].id for r in items]
            downs = dict(
                (
                    await session.execute(
                        select(TutorMessage.session_id, func.count())
                        .where(TutorMessage.session_id.in_(ids), TutorMessage.was_helpful.is_(False))
                        .group_by(TutorMessage.session_id)
                    )
                ).all()
            )
            reviewers = await _emails(session, [r[0].reviewed_by for r in items])
        out = [
            _admin_out(s, slug, email, downs.get(s.id, 0), reviewers.get(s.reviewed_by))
            for s, slug, email in items
        ]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def admin_get(self, staff: User, session_id: uuid.UUID) -> dict[str, Any]:
        """Reading a student's conversation is itself recorded."""
        async with self._sessions() as session, session.begin():
            found = await session.execute(
                select(TutorSession, Exam.slug, User.email)
                .join(Exam, Exam.id == TutorSession.exam_id)
                .join(User, User.id == TutorSession.user_id)
                .where(TutorSession.id == session_id)
            )
            row = found.first()
            if row is None:
                raise NotFoundError("Conversation not found.", code="session_not_found")
            s, slug, email = row
            messages = await _messages(session, session_id)
            downs = sum(1 for m in messages if m.was_helpful is False)
            reviewers = await _emails(session, [s.reviewed_by])
            await record_admin_action(
                session,
                actor_user_id=staff.id,
                action="ai_tutor.session_viewed",
                entity_type="ai_tutor_session",
                entity_id=session_id,
            )
            out = _admin_out(s, slug, email, downs, reviewers.get(s.reviewed_by))
            out["messages"] = [_message_out(m).model_dump(mode="json") for m in messages]
            return out

    async def admin_review(self, staff: User, session_id: uuid.UUID, data: ReviewIn) -> dict[str, Any]:
        async with self._sessions() as session, session.begin():
            s = await session.get(TutorSession, session_id, with_for_update=True)
            if s is None:
                raise NotFoundError("Conversation not found.", code="session_not_found")
            s.reviewed_at = utcnow()
            s.reviewed_by = staff.id
            await record_admin_action(
                session,
                actor_user_id=staff.id,
                action="ai_tutor.session_reviewed",
                entity_type="ai_tutor_session",
                entity_id=session_id,
                after={"note": data.note},
            )
            return {"id": str(s.id), "reviewed_at": s.reviewed_at.isoformat(), "reviewed_by": staff.email}

    # ── internals ───────────────────────────────────────────────────────────────────────────

    async def _charge_for(self, session: AsyncSession, user: User, exam_id: uuid.UUID) -> Any:
        policy = await self._policies.get_effective(exam_id, session=session)
        has_access = user.role in _STAFF or await has_active_entitlement(
            session, user.id, exam_id, EntitlementType.TEST_SERIES_ACCESS
        )
        return tutor_charge(policy.values, exam_id, has_exam_access=has_access)

    async def _quota_for(self, session: AsyncSession, user: User, exam_id: uuid.UUID) -> dict[str, Any]:
        charge = await self._charge_for(session, user, exam_id)
        [status] = await self._quota.status(session, user.id, [charge])
        return _quota_out(status.remaining, status.limit, status.resets_at)

    async def _turn_out(
        self,
        session: AsyncSession,
        user: User,
        exam_id: uuid.UUID,
        student: TutorMessage,
        tutor: TutorMessage,
    ) -> dict[str, Any]:
        return {
            "student": _message_out(student).model_dump(mode="json"),
            "tutor": _message_out(tutor).model_dump(mode="json"),
            "quota": await self._quota_for(session, user, exam_id),
        }

    async def _charge(self, user: User, exam_id: uuid.UUID, key: str) -> None:
        async with self._sessions() as session, session.begin():
            charge = await self._charge_for(session, user, exam_id)
            await self._quota.debit(session, user.id, [charge], idempotency_key=key)

    async def _refund(self, user: User, key: str) -> None:
        async with self._sessions() as session, session.begin():
            await self._quota.refund(session, user.id, idempotency_key=key)

    async def _count_blocked(self, session_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(TutorSession)
                .where(TutorSession.id == session_id)
                .values(blocked_replies=TutorSession.blocked_replies + 1)
            )

    def _prompt_obj(self) -> Prompt:
        if self._prompt is None:
            self._prompt = load_prompt("tutor")
        return self._prompt

    async def _ask(
        self, user: User, exam_slug: str, history: list[TutorMessage], text: str, values: Any
    ) -> tuple[str, tuple[int, int]]:
        if self._bedrock is None:
            raise LLMError("no model client configured")
        client = self._bedrock
        prompt = self._prompt_obj()
        user_text = _user_prompt(user.preferred_language, exam_slug, history, text)
        max_tokens = values.tutor_max_output_tokens

        def call() -> tuple[str, tuple[int, int]]:
            result = client.converse_text(
                model_id=self._model_id,
                system=prompt.text,
                user_text=user_text,
                max_tokens=max_tokens,
                temperature=self._temperature,
            )
            return result.text, (result.usage.input_tokens, result.usage.output_tokens)

        if self._semaphore is None:
            return await asyncio.to_thread(call)
        async with self._semaphore.slot():
            return await asyncio.to_thread(call)


def _user_prompt(language: str, exam_slug: str, history: list[TutorMessage], text: str) -> str:
    turns = "\n".join(
        f"<{'student_message' if m.role == 'student' else 'tutor_message'}>"
        f"{sanitize(m.text)}</{'student_message' if m.role == 'student' else 'tutor_message'}>"
        for m in history
    )
    return (
        f"Language to write in: {_LANGUAGE_NAMES.get(language, language)}\n"
        f"The student is preparing for the exam: {exam_slug}\n\n"
        f"<conversation>\n{turns}\n</conversation>\n\n"
        f"<student_message>{sanitize(text)}</student_message>"
    )


def _title_from(text: str) -> str:
    one_line = " ".join(text.split())
    return one_line[:48].rstrip() or DEFAULT_TITLE


def _session_out(row: TutorSession, exam_slug: str) -> SessionOut:
    return SessionOut(
        id=row.id,
        title=row.title,
        exam_slug=exam_slug,
        created_at=row.created_at,
        message_count=row.message_count,
    )


def _message_out(m: TutorMessage) -> MessageOut:
    return MessageOut(
        id=m.id, role=m.role, text=m.text, created_at=m.created_at, was_helpful=m.was_helpful
    )


def _quota_out(remaining: int, limit: int, resets_at: datetime) -> dict[str, Any]:
    return {"remaining": remaining, "limit": limit, "resets_at": resets_at.isoformat()}


def _admin_out(
    s: TutorSession, exam_slug: str, email: str, downs: int, reviewer: str | None
) -> dict[str, Any]:
    return {
        "id": str(s.id),
        "user_email": email,
        "exam_slug": exam_slug,
        "title": s.title,
        "message_count": s.message_count,
        "blocked_replies": s.blocked_replies,
        "thumbs_down": downs,
        "created_at": s.created_at.isoformat(),
        "reviewed_at": s.reviewed_at.isoformat() if s.reviewed_at else None,
        "reviewed_by": reviewer,
    }


async def _own(
    session: AsyncSession, user: User, session_id: uuid.UUID
) -> tuple[TutorSession, str]:
    found = await session.execute(
        select(TutorSession, Exam.slug)
        .join(Exam, Exam.id == TutorSession.exam_id)
        .where(TutorSession.id == session_id, TutorSession.user_id == user.id)
    )
    row = found.first()
    if row is None:  # also another student's: its existence is not revealed
        raise NotFoundError("We could not find that conversation.", code="session_not_found")
    return row[0], row[1]


async def _messages(session: AsyncSession, session_id: uuid.UUID) -> list[TutorMessage]:
    return list(
        await session.scalars(
            select(TutorMessage).where(TutorMessage.session_id == session_id).order_by(TutorMessage.id)
        )
    )


async def _recent(session: AsyncSession, session_id: uuid.UUID, count: int) -> list[TutorMessage]:
    rows = list(
        await session.scalars(
            select(TutorMessage)
            .where(TutorMessage.session_id == session_id)
            .order_by(TutorMessage.id.desc())
            .limit(count)
        )
    )
    return rows[::-1]


async def _stored_turn(
    session: AsyncSession, session_id: uuid.UUID, key: str
) -> tuple[TutorMessage, TutorMessage] | None:
    student = await session.scalar(
        select(TutorMessage).where(
            TutorMessage.session_id == session_id, TutorMessage.idempotency_key == key
        )
    )
    if student is None:
        return None
    tutor = await session.scalar(
        select(TutorMessage)
        .where(
            TutorMessage.session_id == session_id,
            TutorMessage.role == "tutor",
            TutorMessage.id > student.id,
        )
        .order_by(TutorMessage.id)
        .limit(1)
    )
    return (student, tutor) if tutor is not None else None


async def _emails(session: AsyncSession, ids: list[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    wanted = {i for i in ids if i is not None}
    if not wanted:
        return {}
    rows = await session.execute(select(User.id, User.email).where(User.id.in_(wanted)))
    return {i: e for i, e in rows.all()}
