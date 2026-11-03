"""Bank-first AI practice tests (plan §12.5).

A student asks for N questions on a topic. In ONE transaction the API authorises the request,
debits the quota, and records the job (an `ai_generation_runs` row) and the test it will fill (a
`tests` row in `generating`), plus the outbox event that wakes a worker. It answers 202 with a
job id; nothing slow happens in the request.

The worker assembles the test from questions that are already vetted and published, never from
anything still waiting in review:
    1. published AI questions for the topic that this student has not seen recently;
    2. if short, published PYQs for the topic the student is allowed to study (same access rule
       as PYQ practice: full with an entitlement, free-preview papers otherwise).
A test with fewer questions than requested is still delivered (the shortfall is recorded); a job
that can find nothing fails and refunds the quota. A shortfall can also queue a background
bank-fill (generation into the review queue) so the next student finds more, subject to a policy
switch (off by default) and a per-topic cooldown.

Everything a worker does is idempotent: the job is claimed with a conditional update, the test is
finished with one conditional update, and quota refunds are keyed to the request.
"""

import random
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import String, and_, cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, NotFoundError
from app.core.ids import uuid7
from app.core.logging import get_logger
from app.core.time import utcnow
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.ai.models import AiGenerationRun, RunMode, RunStatus
from app.modules.ai.policy import EffectivePolicy, PolicyService
from app.modules.ai.quota import (
    QuotaService,
    QuotaStatus,
    charges_for,
    explain_charge,
    tutor_charge,
)
from app.modules.ai.schemas import PracticeJobOut, PracticeRequestIn, QuotaOut
from app.modules.assessments.models import (
    Test,
    TestQuestion,
    TestSection,
    TestStatus,
    TestType,
)
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import Topic
from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.identity.models import Role, User
from app.modules.questions.access import PyqAccess, pyq_access
from app.modules.questions.models import Question, QuestionStatus, QuestionTranslation, SourceType
from app.modules.questions.queries import PyqFilter, pyq_questions_query
from app.modules.questions.service import QuestionService
from app.platform.outbox import publish_event

log = get_logger(__name__)

PRACTICE_EVENT = "ai.practice_requested"
BANK_FILL_EVENT = "ai.bank_fill_requested"
_POOL_CAP = 500
_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}


class PracticeService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        policies: PolicyService,
        quota: QuotaService,
        seconds_per_question: int,
        correct_marks: Decimal,
        negative_marks: Decimal,
    ) -> None:
        self._sessions = session_factory
        self._policies = policies
        self._quota = quota
        self._seconds = seconds_per_question
        self._correct = correct_marks
        self._negative = negative_marks

    # ── request ──────────────────────────────────────────────────────────────────────────────

    async def request(
        self, user: User, data: PracticeRequestIn, idempotency_key: str
    ) -> PracticeJobOut:
        """Authorise, charge, and record the job atomically; a replay returns the same job."""
        try:
            return await self._request(user, data, idempotency_key)
        except IntegrityError as exc:
            if violation(exc).sqlstate != UNIQUE_VIOLATION:
                raise
            # A concurrent request with the same key committed first: return its job.
            async with self._sessions() as session:
                existing = await _run_by_key(session, user.id, idempotency_key)
                if existing is None:
                    raise
                return await _job_out(session, existing)

    async def _request(
        self, user: User, data: PracticeRequestIn, idempotency_key: str
    ) -> PracticeJobOut:
        async with self._sessions() as session, session.begin():
            existing = await _run_by_key(session, user.id, idempotency_key)
            if existing is not None:
                return await _job_out(session, existing)

            exam = await exam_by_slug(session, data.exam_slug)
            topic = await session.scalar(select(Topic).where(Topic.slug == data.topic_slug))
            if topic is None:
                raise BadRequestError("Unknown topic.", code="unknown_topic")
            policy = await self._policies.get_effective(exam.id, session=session)
            if data.count > policy.values.max_questions_per_request:
                raise BadRequestError(
                    f"You can ask for at most {policy.values.max_questions_per_request} "
                    "questions at a time.",
                    code="count_too_large",
                )
            has_access = user.role in _STAFF or await has_active_entitlement(
                session, user.id, exam.id, EntitlementType.TEST_SERIES_ACCESS
            )
            quota_key = f"{user.id}:{idempotency_key}"
            # Raises AiQuotaExceededError (429) and charges nothing when the quota is used up.
            await self._quota.debit(
                session,
                user.id,
                charges_for(policy.values, exam.id, has_exam_access=has_access),
                idempotency_key=quota_key,
                reference=idempotency_key,
            )
            run_id, test_id = uuid7(), uuid7()
            count = data.count
            session.add(
                Test(
                    id=test_id,
                    exam_id=exam.id,
                    owner_user_id=user.id,
                    test_type=TestType.AI_TOPIC,
                    title=f"AI practice: {topic.name}",
                    language_mode=data.language,
                    duration_seconds=count * self._seconds,
                    total_questions=count,
                    total_marks=self._correct * count,
                    marking_scheme={
                        "correct": str(self._correct),
                        "negative": str(self._negative),
                    },
                    selection_config={"kind": "ai_topic", "requested": count},
                    status=TestStatus.GENERATING,
                    created_by=user.id,
                )
            )
            session.add(
                AiGenerationRun(
                    id=run_id,
                    user_id=user.id,
                    exam_id=exam.id,
                    mode=RunMode.TOPIC.value,
                    status=RunStatus.PENDING.value,
                    idempotency_key=idempotency_key,
                    scope={
                        "test_id": str(test_id),
                        "topic_id": str(topic.id),
                        "subject_id": str(topic.subject_id),
                        "language": data.language,
                        "quota_key": quota_key,
                    },
                    requested_count=count,
                    policy_id=policy.policy_id,
                    policy_version=policy.version,
                    policy_snapshot=policy.snapshot(),
                )
            )
            await session.flush()
            await publish_event(
                session,
                event_type=PRACTICE_EVENT,
                aggregate_type="ai_run",
                aggregate_id=run_id,
                payload={"run_id": str(run_id)},
            )
            run = await session.get_one(AiGenerationRun, run_id)
            return await _job_out(session, run)

    # ── read ─────────────────────────────────────────────────────────────────────────────────

    async def get_job(self, user: User, run_id: uuid.UUID) -> PracticeJobOut:
        async with self._sessions() as session:
            run = await session.get(AiGenerationRun, run_id)
            if (
                run is None
                or run.user_id != user.id
                or run.mode not in (RunMode.TOPIC.value, RunMode.SOURCE.value)
            ):
                raise NotFoundError("Job not found.", code="job_not_found")
            return await _job_out(session, run)

    async def quota_status(self, user: User, exam_slug: str, kind: str = "practice") -> QuotaOut:
        async with self._sessions() as session:
            exam = await exam_by_slug(session, exam_slug)
            policy = await self._policies.get_effective(exam.id, session=session)
            has_access = user.role in _STAFF or await has_active_entitlement(
                session, user.id, exam.id, EntitlementType.TEST_SERIES_ACCESS
            )
            if kind == "explanations":
                charge = explain_charge(policy.values, has_exam_access=has_access)
                if charge is None:
                    return QuotaOut(
                        quota="explain_daily", used=0, limit=None, remaining=None, resets_at=None
                    )
                [status] = await self._quota.status(session, user.id, [charge])
                return QuotaOut(
                    quota="explain_daily",
                    used=status.used,
                    limit=status.limit,
                    remaining=status.remaining,
                    resets_at=status.resets_at,
                )
            if kind == "tutor":
                charge = tutor_charge(policy.values, exam.id, has_exam_access=has_access)
                [status] = await self._quota.status(session, user.id, [charge])
                return QuotaOut(
                    quota="tutor_daily",
                    used=status.used,
                    limit=status.limit,
                    remaining=status.remaining,
                    resets_at=status.resets_at,
                )
            charges = charges_for(policy.values, exam.id, has_exam_access=has_access)
            [status] = await self._quota.status(session, user.id, charges)
            return _quota_out(status, has_access)


def _quota_out(status: QuotaStatus, has_access: bool) -> QuotaOut:
    return QuotaOut(
        quota="exam_daily" if has_access else "free_monthly",
        used=status.used,
        limit=status.limit,
        remaining=status.remaining,
        resets_at=status.resets_at,
    )


async def _run_by_key(
    session: AsyncSession, user_id: uuid.UUID, idempotency_key: str
) -> AiGenerationRun | None:
    return await session.scalar(
        select(AiGenerationRun).where(
            AiGenerationRun.user_id == user_id,
            AiGenerationRun.idempotency_key == idempotency_key,
        )
    )


async def _job_out(session: AsyncSession, run: AiGenerationRun) -> PracticeJobOut:
    test_id = uuid.UUID(run.scope["test_id"]) if run.scope.get("test_id") else None
    test = await session.get(Test, test_id) if test_id else None
    return PracticeJobOut(
        job_id=run.id,
        status=run.status,
        test_id=test_id,
        test_status=test.status if test else None,
        requested=run.requested_count,
        selected=run.produced_count if run.status in ("succeeded", "partial") else None,
        error_code=run.error_code,
        created_at=run.created_at,
    )


# ── worker side ──────────────────────────────────────────────────────────────────────────────


async def run_practice_job(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    policies: PolicyService,
    quota: QuotaService,
    seconds_per_question: int,
    correct_marks: Decimal,
    negative_marks: Decimal,
    lease_seconds: int = 600,
) -> str:
    """Claim and finish one practice job. Returns "done", "failed" or "skipped" (someone else
    owns it or it is already finished). Safe to call any number of times."""
    now = utcnow()
    async with session_factory() as session, session.begin():
        claimed = await session.scalar(
            update(AiGenerationRun)
            .where(
                AiGenerationRun.id == run_id,
                AiGenerationRun.mode == RunMode.TOPIC.value,
                or_(
                    AiGenerationRun.status == RunStatus.PENDING.value,
                    and_(
                        AiGenerationRun.status == RunStatus.RUNNING.value,
                        AiGenerationRun.updated_at < now - timedelta(seconds=lease_seconds),
                    ),
                ),
            )
            .values(status=RunStatus.RUNNING.value, started_at=now)
            .returning(AiGenerationRun.id)
        )
    if claimed is None:
        return "skipped"
    try:
        async with session_factory() as session, session.begin():
            return await _assemble(
                session,
                run_id,
                policies,
                quota,
                seconds_per_question,
                correct_marks,
                negative_marks,
            )
    except Exception:
        log.exception("ai.practice_job_crashed", run_id=str(run_id))
        await _fail(session_factory, run_id, quota, "internal_error")
        return "failed"


async def _assemble(
    session: AsyncSession,
    run_id: uuid.UUID,
    policies: PolicyService,
    quota: QuotaService,
    seconds_per_question: int,
    correct_marks: Decimal,
    negative_marks: Decimal,
) -> str:
    run = await session.get_one(AiGenerationRun, run_id, with_for_update=True)
    if run.status != RunStatus.RUNNING.value or run.user_id is None:
        return "skipped"
    scope = run.scope
    test = await session.get_one(Test, uuid.UUID(scope["test_id"]), with_for_update=True)
    user = await session.get_one(User, run.user_id)
    exam_id, topic_id = run.exam_id, uuid.UUID(scope["topic_id"])
    language = scope["language"]
    policy = await policies.get_effective(exam_id, session=session)
    rng = random.Random(run_id.int)  # noqa: S311 - a reproducible shuffle, not a secret

    seen = await recently_seen(session, user.id, policy.values.practice_recent_days)
    ai_ids = await published_ai(session, exam_id, topic_id, language, run_id, seen)
    picked = ai_ids[: run.requested_count]
    pyq_fill: list[uuid.UUID] = []
    if len(picked) < run.requested_count:
        pyq_ids = await pyq_pool(session, user, exam_id, topic_id, language, seen | set(picked))
        pyq_fill = pyq_ids[: run.requested_count - len(picked)]
    selected = picked + pyq_fill
    gap = run.requested_count - len(selected)

    if not selected:
        await _mark_failed(session, run, test, quota, "no_questions_available")
        return "failed"

    rng.shuffle(selected)
    count = len(selected)
    section = TestSection(
        id=uuid7(),
        test_id=test.id,
        position=1,
        name="Practice",
        subject_id=uuid.UUID(scope["subject_id"]),
        question_count=count,
        correct_marks=correct_marks,
        negative_marks=negative_marks,
    )
    session.add(section)
    await session.flush()
    session.add_all(
        TestQuestion(
            test_id=test.id,
            position=index,
            question_id=question_id,
            section_id=section.id,
            marks=correct_marks,
            negative_marks=negative_marks,
        )
        for index, question_id in enumerate(selected, start=1)
    )
    await session.flush()

    bank_fill = gap > 0 and await _should_queue_bank_fill(session, run, policy)
    finished = await session.scalar(
        update(Test)
        .where(Test.id == test.id, Test.status == TestStatus.GENERATING)
        .values(
            status=TestStatus.READY,
            total_questions=count,
            duration_seconds=count * seconds_per_question,
            total_marks=correct_marks * count,
            selection_config={
                "kind": "ai_topic",
                "requested": run.requested_count,
                "selected": count,
                "ai_questions": len(picked),
                "pyq_fill": len(pyq_fill),
                "shortfall": gap,
                "run_id": str(run.id),
            },
        )
        .returning(Test.id)
    )
    if finished is None:  # someone else already finished or failed it
        return "skipped"
    run.status = RunStatus.SUCCEEDED.value if gap == 0 else RunStatus.PARTIAL.value
    run.produced_count = count
    run.finished_at = utcnow()
    run.scope = {
        **run.scope,
        "selected_ai": len(picked),
        "selected_pyq": len(pyq_fill),
        "bank_fill_requested": bank_fill,
    }
    if bank_fill:
        await publish_event(
            session,
            event_type=BANK_FILL_EVENT,
            aggregate_type="ai_run",
            aggregate_id=run.id,
            payload={"exam_id": str(exam_id), "topic_id": str(topic_id), "count": min(gap * 2, 10)},
        )
    return "done"


async def _mark_failed(
    session: AsyncSession, run: AiGenerationRun, test: Test, quota: QuotaService, code: str
) -> None:
    await session.execute(
        update(Test)
        .where(Test.id == test.id, Test.status == TestStatus.GENERATING)
        .values(status=TestStatus.FAILED)
    )
    run.status = RunStatus.FAILED.value
    run.error_code = code
    run.finished_at = utcnow()
    if run.user_id is not None:
        await quota.refund(
            session, run.user_id, idempotency_key=run.scope["quota_key"], reference=str(run.id)
        )


async def _fail(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    quota: QuotaService,
    code: str,
) -> None:
    async with session_factory() as session, session.begin():
        run = await session.get_one(AiGenerationRun, run_id, with_for_update=True)
        if run.status not in (RunStatus.RUNNING.value, RunStatus.PENDING.value):
            return
        test = await session.get_one(Test, uuid.UUID(run.scope["test_id"]), with_for_update=True)
        await _mark_failed(session, run, test, quota, code)


async def recently_seen(session: AsyncSession, user_id: uuid.UUID, days: int) -> set[uuid.UUID]:
    rows = await session.scalars(
        select(TestQuestion.question_id)
        .join(Test, Test.id == TestQuestion.test_id)
        .where(Test.owner_user_id == user_id, Test.created_at >= utcnow() - timedelta(days=days))
    )
    return set(rows)


def has_language(language: str) -> Any:
    if language == "bilingual":
        return True
    return (
        select(QuestionTranslation.question_id)
        .where(
            QuestionTranslation.question_id == Question.id,
            QuestionTranslation.language == language,
        )
        .exists()
    )


async def published_ai(
    session: AsyncSession,
    exam_id: uuid.UUID,
    topic_id: uuid.UUID,
    language: str,
    run_id: uuid.UUID,
    seen: set[uuid.UUID],
) -> list[uuid.UUID]:
    stmt = (
        select(Question.id)
        .where(
            Question.exam_id == exam_id,
            Question.topic_id == topic_id,
            Question.source_type == SourceType.AI_GENERATED,
            Question.status == QuestionStatus.PUBLISHED,
            has_language(language),
        )
        .order_by(func.md5(cast(Question.id, String) + str(run_id)))
        .limit(_POOL_CAP)
    )
    return [q for q in await session.scalars(stmt) if q not in seen]


async def pyq_pool(
    session: AsyncSession,
    user: User,
    exam_id: uuid.UUID,
    topic_id: uuid.UUID,
    language: str,
    exclude: set[uuid.UUID],
) -> list[uuid.UUID]:
    access = await pyq_access(session, user, exam_id)
    base = PyqFilter(
        exam_id=exam_id,
        shared=await QuestionService.shared_scopes(session, exam_id),
        topic_id=topic_id,
        free_preview_only=access is not PyqAccess.FULL,
    )
    rows = (await session.execute(pyq_questions_query(base, after=None, limit=_POOL_CAP))).all()
    ids = [row.id for row in rows if row.id not in exclude]
    if not ids or language == "bilingual":
        return ids
    have = set(
        await session.scalars(
            select(QuestionTranslation.question_id).where(
                QuestionTranslation.question_id.in_(ids), QuestionTranslation.language == language
            )
        )
    )
    return [i for i in ids if i in have]


async def _should_queue_bank_fill(
    session: AsyncSession, run: AiGenerationRun, policy: EffectivePolicy
) -> bool:
    values = policy.values
    if not values.bank_fill_enabled:
        return False
    since: datetime = utcnow() - timedelta(hours=values.bank_fill_cooldown_hours)
    recent = await session.scalar(
        select(func.count())
        .select_from(AiGenerationRun)
        .where(
            AiGenerationRun.exam_id == run.exam_id,
            AiGenerationRun.created_at >= since,
            AiGenerationRun.id != run.id,
            AiGenerationRun.scope["topic_id"].astext == run.scope["topic_id"],
            AiGenerationRun.scope["bank_fill_requested"].astext == "true",
        )
    )
    return not recent


async def stale_practice_job_ids(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    pending_after_seconds: int = 120,
    lease_seconds: int = 600,
    limit: int = 100,
) -> list[uuid.UUID]:
    """Jobs whose wake-up message was lost or whose worker died: re-dispatch them."""
    now = utcnow()
    async with session_factory() as session:
        rows = await session.scalars(
            select(AiGenerationRun.id)
            .where(
                AiGenerationRun.mode == RunMode.TOPIC.value,
                or_(
                    and_(
                        AiGenerationRun.status == RunStatus.PENDING.value,
                        AiGenerationRun.created_at < now - timedelta(seconds=pending_after_seconds),
                    ),
                    and_(
                        AiGenerationRun.status == RunStatus.RUNNING.value,
                        AiGenerationRun.updated_at < now - timedelta(seconds=lease_seconds),
                    ),
                ),
            )
            .order_by(AiGenerationRun.created_at)
            .limit(limit)
        )
        return list(rows)


__all__ = [
    "BANK_FILL_EVENT",
    "PRACTICE_EVENT",
    "PracticeService",
    "run_practice_job",
    "stale_practice_job_ids",
]
