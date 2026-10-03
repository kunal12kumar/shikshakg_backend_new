"""Creating, reading, ticking off and verifying a student's study plan."""

import hashlib
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.logging import get_logger
from app.core.time import utcnow
from app.modules.ai.quota import IST
from app.modules.analytics.mastery import MasteryParams, score_stored
from app.modules.analytics.models import MistakeBookEntry, MistakeStatus, UserTopicMastery
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import Exam
from app.modules.catalog.prerequisites import all_edges, topic_refs
from app.modules.examevents.models import EventKind, EventStatus, ExamEvent
from app.modules.identity.models import User
from app.modules.readiness.inputs import syllabus_weights
from app.modules.studyplan import plan as planner
from app.modules.studyplan.models import (
    ACTIVE,
    SOURCE_OFFICIAL,
    SOURCE_REQUEST,
    SUPERSEDED,
    StudyPlan,
    StudyPlanTaskDone,
)

log = get_logger(__name__)
DEFAULT_DAILY_MINUTES = 90
MAX_DAYS_AHEAD = 730
DISCLAIMER = (
    "This schedule is a suggestion built from your own practice and the exam date you gave. "
    "It is not a guarantee about your result."
)


class TaskOut(BaseModel):
    key: str
    kind: str
    topic_id: uuid.UUID | None
    topic_name: str | None
    minutes: int
    done: bool


class DayOut(BaseModel):
    day: date
    phase: str
    tasks: list[TaskOut]


class ProgressOut(BaseModel):
    done_tasks: int
    total_tasks: int
    done_minutes: int
    total_minutes: int
    pct: Decimal


class OfficialDateOut(BaseModel):
    """The exam's next published exam date, with where it came from."""

    event_id: uuid.UUID
    title: str
    exam_date: date
    certainty: str  # tentative or confirmed
    source_url: str
    source_checked_at: datetime


class ExamDateSuggestionOut(BaseModel):
    exam_slug: str
    official: OfficialDateOut | None
    note: str


class PlanOut(BaseModel):
    plan_id: uuid.UUID
    exam_slug: str
    status: str
    exam_date: date
    exam_date_source: str  # request: the student gave it; official: taken from the exam's dates
    exam_date_certainty: str | None  # for an official date, how sure it was when the plan was made
    official_exam_date: OfficialDateOut | None  # the exam's next official date right now
    official_date_differs: bool  # true when that is not the date this plan was built for
    start_date: date
    daily_minutes: int
    algorithm_version: int
    summary: dict[str, Any]
    progress: ProgressOut
    today: list[TaskOut]
    days: list[DayOut]
    reused: bool = False
    disclaimer: str = DISCLAIMER


class TickOut(BaseModel):
    plan_id: uuid.UUID
    task_key: str
    done: bool
    progress: ProgressOut


class VerifyOut(BaseModel):
    plan_id: uuid.UUID
    reproducible: bool
    algorithm_version: int


class StudyPlanService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        mastery_params: MasteryParams,
        params: planner.PlanParams | None = None,
    ) -> None:
        self._sessions = session_factory
        self._mastery = mastery_params
        self._params = params or planner.PlanParams()

    async def create(
        self,
        user: User,
        exam_slug: str,
        exam_date: date | None,
        daily_minutes: int | None,
        idempotency_key: str,
    ) -> PlanOut:
        now = utcnow()
        today = now.astimezone(IST).date()
        if exam_date is not None:
            _check_exam_date(exam_date, today)
        async with self._sessions() as session, session.begin():
            exam = await exam_by_slug(session, exam_slug)
            digest = hashlib.sha256(f"study-plan:{user.id}:{exam.id}".encode()).digest()
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:k)"),
                {"k": int.from_bytes(digest[:8], "big", signed=True)},
            )
            same_key = await session.scalar(
                select(StudyPlan).where(
                    StudyPlan.user_id == user.id, StudyPlan.idempotency_key == idempotency_key
                )
            )
            if same_key is not None:
                if same_key.exam_id != exam.id:
                    raise ConflictError(
                        "That Idempotency-Key was already used for a different exam.",
                        code="idempotency_key_reused",
                    )
                return await self._out(session, exam_slug, same_key, today, reused=True)

            source, event = SOURCE_REQUEST, None
            if exam_date is None:
                event = await official_exam_date(session, exam.id, today)
                if event is None:
                    raise BadRequestError(
                        "No official exam date is published for this exam yet. "
                        "Send the exam date you are preparing for.",
                        code="exam_date_required",
                    )
                exam_date, source = event.starts_on, SOURCE_OFFICIAL
                _check_exam_date(exam_date, today)

            inputs = await self._inputs(
                session,
                user,
                exam.id,
                today,
                exam_date,
                daily_minutes or user.daily_study_minutes or DEFAULT_DAILY_MINUTES,
                now,
            )
            built = planner.build_plan(inputs, self._params)
            await session.execute(
                update(StudyPlan)
                .where(
                    StudyPlan.user_id == user.id,
                    StudyPlan.exam_id == exam.id,
                    StudyPlan.status == ACTIVE,
                )
                .values(status=SUPERSEDED)
            )
            row = StudyPlan(
                id=uuid.uuid4(),
                user_id=user.id,
                exam_id=exam.id,
                status=ACTIVE,
                exam_date=exam_date,
                start_date=today,
                daily_minutes=inputs.daily_minutes,
                algorithm_version=planner.ALGORITHM_VERSION,
                params=self._params.to_json(),
                inputs=inputs.to_json(),
                plan=built.to_json(),
                idempotency_key=idempotency_key,
                exam_date_source=source,
                exam_event_id=event.id if event is not None else None,
                exam_date_certainty=event.certainty if event is not None else None,
            )
            session.add(row)
            await session.flush()
            await session.refresh(row)
            out = await self._out(session, exam_slug, row, today, reused=False)
        log.info(
            "studyplan.created",
            user_id=str(user.id),
            exam=exam_slug,
            plan_id=str(row.id),
            days=len(built.days),
            topics=len(built.summary["topics"]),
            warnings=built.summary["warnings"],
        )
        return out

    async def suggested_exam_date(self, exam_slug: str) -> ExamDateSuggestionOut:
        """The date a plan would use if the student does not send one."""
        today = utcnow().astimezone(IST).date()
        async with self._sessions() as session:
            exam = await exam_by_slug(session, exam_slug)
            event = await official_exam_date(session, exam.id, today)
        return ExamDateSuggestionOut(
            exam_slug=exam_slug,
            official=_official_out(event),
            note=_SUGGESTION_NOTE,
        )

    async def current(self, user: User, exam_slug: str) -> PlanOut:
        today = utcnow().astimezone(IST).date()
        async with self._sessions() as session:
            exam = await exam_by_slug(session, exam_slug)
            row = await session.scalar(
                select(StudyPlan).where(
                    StudyPlan.user_id == user.id,
                    StudyPlan.exam_id == exam.id,
                    StudyPlan.status == ACTIVE,
                )
            )
            if row is None:
                raise NotFoundError(
                    "You have no active study plan for this exam.", code="no_active_plan"
                )
            return await self._out(session, exam_slug, row, today, reused=False)

    async def get(self, user: User, plan_id: uuid.UUID) -> PlanOut:
        today = utcnow().astimezone(IST).date()
        async with self._sessions() as session:
            row = await self._owned(session, user, plan_id)
            slug = await _slug(session, row.exam_id)
            return await self._out(session, slug, row, today, reused=False)

    async def tick(self, user: User, plan_id: uuid.UUID, task_key: str, done: bool) -> TickOut:
        async with self._sessions() as session, session.begin():
            row = await self._owned(session, user, plan_id)
            if task_key not in _task_minutes(row.plan):
                raise NotFoundError("That task is not in this plan.", code="task_not_found")
            if done:
                await session.execute(
                    pg_insert(StudyPlanTaskDone)
                    .values(plan_id=plan_id, task_key=task_key)
                    .on_conflict_do_nothing(index_elements=["plan_id", "task_key"])
                )
            else:
                await session.execute(
                    delete(StudyPlanTaskDone).where(
                        StudyPlanTaskDone.plan_id == plan_id, StudyPlanTaskDone.task_key == task_key
                    )
                )
            ticked = await _done_keys(session, plan_id)
            return TickOut(
                plan_id=plan_id,
                task_key=task_key,
                done=task_key in ticked,
                progress=_progress(row.plan, ticked),
            )

    async def verify(self, user: User, plan_id: uuid.UUID) -> VerifyOut:
        """Re-run the planner on the stored inputs and parameters; does it give the stored plan?"""
        async with self._sessions() as session:
            row = await self._owned(session, user, plan_id)
        rebuilt = planner.build_plan(
            planner.PlanInputs.from_json(row.inputs), planner.PlanParams.from_json(row.params)
        ).to_json()
        return VerifyOut(
            plan_id=row.id,
            reproducible=rebuilt == row.plan,
            algorithm_version=row.algorithm_version,
        )

    # ── internals ────────────────────────────────────────────────────────────────────────────

    @staticmethod
    async def _owned(session: AsyncSession, user: User, plan_id: uuid.UUID) -> StudyPlan:
        row = await session.get(StudyPlan, plan_id)
        if row is None or row.user_id != user.id:
            raise NotFoundError("Study plan not found.", code="plan_not_found")
        return row

    async def _inputs(
        self,
        session: AsyncSession,
        user: User,
        exam_id: uuid.UUID,
        today: date,
        exam_date: date,
        daily_minutes: int,
        now: datetime,
    ) -> planner.PlanInputs:
        weights = await syllabus_weights(session, exam_id)
        mastery = {
            row.topic_id: score_stored(row, now, self._mastery).mastery_pct
            for row in await session.scalars(
                select(UserTopicMastery).where(
                    UserTopicMastery.user_id == user.id, UserTopicMastery.exam_id == exam_id
                )
            )
        }
        edges = await all_edges(session)
        open_mistakes = await session.scalar(
            select(func.count()).where(
                MistakeBookEntry.user_id == user.id,
                MistakeBookEntry.exam_id == exam_id,
                MistakeBookEntry.status == MistakeStatus.OPEN,
            )
        )
        topic_ids = set(weights)
        return planner.PlanInputs(
            start_date=today.isoformat(),
            exam_date=exam_date.isoformat(),
            daily_minutes=daily_minutes,
            topics=tuple(
                planner.TopicIn(str(t), weights[t], mastery.get(t))
                for t in sorted(weights, key=str)
            ),
            edges=tuple(
                sorted((str(a), str(b)) for a, b in edges if a in topic_ids and b in topic_ids)
            ),
            open_mistakes=open_mistakes or 0,
        )

    async def _out(
        self, session: AsyncSession, exam_slug: str, row: StudyPlan, today: date, *, reused: bool
    ) -> PlanOut:
        ticked = await _done_keys(session, row.id)
        ids = {
            uuid.UUID(t["topic_id"])
            for d in row.plan["days"]
            for t in d["tasks"]
            if t["topic_id"] is not None
        }
        refs = await topic_refs(session, ids)
        official = await official_exam_date(session, row.exam_id, today)
        days = [
            DayOut(
                day=date.fromisoformat(d["day"]),
                phase=d["phase"],
                tasks=[
                    TaskOut(
                        key=t["key"],
                        kind=t["kind"],
                        topic_id=None if t["topic_id"] is None else uuid.UUID(t["topic_id"]),
                        topic_name=None
                        if t["topic_id"] is None
                        else refs[uuid.UUID(t["topic_id"])].topic_name
                        if uuid.UUID(t["topic_id"]) in refs
                        else None,
                        minutes=t["minutes"],
                        done=t["key"] in ticked,
                    )
                    for t in d["tasks"]
                ],
            )
            for d in row.plan["days"]
        ]
        return PlanOut(
            plan_id=row.id,
            exam_slug=exam_slug,
            status=row.status,
            exam_date=row.exam_date,
            exam_date_source=row.exam_date_source,
            exam_date_certainty=row.exam_date_certainty,
            official_exam_date=_official_out(official),
            official_date_differs=official is not None and official.starts_on != row.exam_date,
            start_date=row.start_date,
            daily_minutes=row.daily_minutes,
            algorithm_version=row.algorithm_version,
            summary=row.plan["summary"],
            progress=_progress(row.plan, ticked),
            today=next((d.tasks for d in days if d.day == today), []),
            days=days,
            reused=reused,
        )


_SUGGESTION_NOTE = (
    "This is the exam's next published exam date. If the exam has several stages on "
    "different dates, send the date of the stage you are preparing for."
)


def _check_exam_date(exam_date: date, today: date) -> None:
    if not today < exam_date <= today + timedelta(days=MAX_DAYS_AHEAD):
        raise BadRequestError(
            f"The exam date must be after today and within {MAX_DAYS_AHEAD} days.",
            code="invalid_exam_date",
        )


async def official_exam_date(
    session: AsyncSession, exam_id: uuid.UUID, today: date
) -> ExamEvent | None:
    """The exam's soonest published exam date after today that is not cancelled."""
    return await session.scalar(
        select(ExamEvent)
        .where(
            ExamEvent.exam_id == exam_id,
            ExamEvent.kind == EventKind.EXAM_DATE.value,
            ExamEvent.status == EventStatus.PUBLISHED.value,
            ExamEvent.certainty != "cancelled",
            ExamEvent.starts_on > today,
        )
        .order_by(ExamEvent.starts_on, ExamEvent.id)
        .limit(1)
    )


def _official_out(event: ExamEvent | None) -> OfficialDateOut | None:
    if event is None:
        return None
    return OfficialDateOut(
        event_id=event.id,
        title=event.title,
        exam_date=event.starts_on,
        certainty=event.certainty,
        source_url=event.source_url,
        source_checked_at=event.source_checked_at,
    )


async def _slug(session: AsyncSession, exam_id: uuid.UUID) -> str:
    slug = await session.scalar(select(Exam.slug).where(Exam.id == exam_id))
    return slug or ""


async def _done_keys(session: AsyncSession, plan_id: uuid.UUID) -> set[str]:
    return set(
        await session.scalars(
            select(StudyPlanTaskDone.task_key).where(StudyPlanTaskDone.plan_id == plan_id)
        )
    )


def _task_minutes(plan: dict[str, Any]) -> dict[str, int]:
    return {t["key"]: t["minutes"] for d in plan["days"] for t in d["tasks"]}


def _progress(plan: dict[str, Any], ticked: set[str]) -> ProgressOut:
    minutes = _task_minutes(plan)
    total = sum(minutes.values())
    done = sum(m for k, m in minutes.items() if k in ticked)
    return ProgressOut(
        done_tasks=sum(1 for k in minutes if k in ticked),
        total_tasks=len(minutes),
        done_minutes=done,
        total_minutes=total,
        pct=(Decimal(done) * 100 / Decimal(total)).quantize(Decimal("0.1"))
        if total
        else Decimal(0),
    )
