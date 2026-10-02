"""Adaptive practice (plan §12, AI_ADAPTIVE): a test aimed at what this student most needs.

Built synchronously from the vetted question bank in ONE transaction, the same sources and the same
access rule as bank-first AI practice (published AI questions, then PYQs the student may study),
and charged the same quota unit. Nothing is generated, so there is no job to wait for:

    1. up to 30 % of the places go to overdue mistakes, most overdue first (revision);
    2. the rest are split across the student's highest-priority topics, where priority is
       (1 - mastery) x the exam's weight for the topic (see `adaptive_plan`);
    3. within a topic, questions closest to "one step harder than the student's level" come first;
    4. a topic that cannot fill its places hands the shortfall to the next topics down the ranking.

The reasoning (mastery, weight, priority, level, target difficulty, planned and picked counts per
topic) is stored on the test and returned, so "why these questions?" always has an answer.
"""

import hashlib
import random
import uuid
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.time import utcnow
from app.modules.ai.policy import PolicyService
from app.modules.ai.practice import has_language, published_ai, pyq_pool, recently_seen
from app.modules.ai.quota import QuotaService, charges_for
from app.modules.analytics import adaptive_plan as plan
from app.modules.analytics.mastery import MasteryParams, score_stored
from app.modules.analytics.models import (
    MistakeBookEntry,
    MistakeStatus,
    QuestionStat,
    UserTopicMastery,
)
from app.modules.assessments.models import Test, TestQuestion, TestSection, TestStatus, TestType
from app.modules.assessments.service import exam_by_slug
from app.modules.catalog.models import ExamStage, ExamSyllabusTopic, Topic
from app.modules.catalog.prerequisites import all_edges
from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.identity.models import Role, User
from app.modules.questions.models import Question, QuestionStatus

_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}
_UNPRACTISED_MASTERY = Decimal(50)  # the prior, for a syllabus topic with no answers yet


class AdaptiveTopicOut(BaseModel):
    topic_id: uuid.UUID
    topic_name: str
    mastery_pct: Decimal
    weightage: Decimal | None
    priority: Decimal
    level: str
    target_difficulty: str
    planned: int
    selected: int
    # Set when this topic is here because a weaker topic that builds on it needs it first.
    foundation_for: uuid.UUID | None = None


class AdaptivePracticeOut(BaseModel):
    """Start an attempt with `POST /tests/{test_id}/attempts`."""

    test_id: uuid.UUID
    title: str
    language: str
    requested: int
    selected: int
    shortfall: int
    due_included: int
    duration_seconds: int
    reused: bool
    topics: list[AdaptiveTopicOut]


class AdaptivePracticeService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        policies: PolicyService,
        quota: QuotaService,
        mastery_params: MasteryParams,
        seconds_per_question: int,
        correct_marks: Decimal,
        negative_marks: Decimal,
    ) -> None:
        self._sessions = session_factory
        self._policies = policies
        self._quota = quota
        self._params = mastery_params
        self._seconds = seconds_per_question
        self._correct = correct_marks
        self._negative = negative_marks

    async def create(
        self,
        user: User,
        *,
        exam_slug: str,
        count: int,
        language: str,
        idempotency_key: str,
    ) -> AdaptivePracticeOut:
        async with self._sessions() as session, session.begin():
            digest = hashlib.sha256(f"adaptive:{user.id}:{idempotency_key}".encode()).digest()
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:k)"),
                {"k": int.from_bytes(digest[:8], "big", signed=True)},
            )
            exam = await exam_by_slug(session, exam_slug)
            existing = await session.scalar(
                select(Test).where(
                    Test.owner_user_id == user.id,
                    Test.test_type == TestType.AI_ADAPTIVE,
                    Test.selection_config["idempotency_key"].astext == idempotency_key,
                )
            )
            if existing is not None:
                if existing.exam_id != exam.id:
                    raise ConflictError(
                        "That Idempotency-Key was already used for a different exam.",
                        code="idempotency_key_reused",
                    )
                return self._replay(existing)

            policy = await self._policies.get_effective(exam.id, session=session)
            if count > policy.values.max_questions_per_request:
                raise BadRequestError(
                    f"You can ask for at most {policy.values.max_questions_per_request} "
                    "questions at a time.",
                    code="count_too_large",
                )
            has_access = user.role in _STAFF or await has_active_entitlement(
                session, user.id, exam.id, EntitlementType.TEST_SERIES_ACCESS
            )
            # Same unit as an AI practice request. Raises (charging nothing) when it is used up,
            # and is rolled back with everything else if no question can be found below.
            await self._quota.debit(
                session,
                user.id,
                charges_for(policy.values, exam.id, has_exam_access=has_access),
                idempotency_key=f"adaptive:{user.id}:{idempotency_key}",
                reference=idempotency_key,
            )

            now = utcnow()
            test_id = uuid7()
            rng = random.Random(test_id.int)  # noqa: S311 - a reproducible shuffle, not a secret
            seen = await recently_seen(session, user.id, policy.values.practice_recent_days)

            due_ids = await self._due_mistakes(session, user.id, exam.id, language, now, count)
            due_picked = due_ids[: plan.due_slots(count, len(due_ids))]

            names, topics = await self._topics(session, user.id, exam.id, now)
            plans = plan.plan_topics(count - len(due_picked), topics)
            # Weak topics hand part of their places to their weak foundations (9.3).
            plans, boosted = plan.with_foundations(plans, topics, await all_edges(session))
            open_mistakes = set(
                await session.scalars(
                    select(MistakeBookEntry.question_id).where(
                        MistakeBookEntry.user_id == user.id,
                        MistakeBookEntry.exam_id == exam.id,
                        MistakeBookEntry.status == MistakeStatus.OPEN,
                    )
                )
            )
            chosen: list[uuid.UUID] = list(due_picked)
            taken = set(chosen)
            got: dict[uuid.UUID, int] = {}
            ranking = [p.topic_id for p in plans]

            async def fill(topic_id: uuid.UUID, want: int, target: str) -> int:
                pool = await self._pool(
                    session,
                    user,
                    exam.id,
                    topic_id,
                    language,
                    test_id,
                    exclude=seen | open_mistakes | taken,
                    target=target,
                )
                picked = pool[:want]
                chosen.extend(picked)
                taken.update(picked)
                return len(picked)

            for p in plans:
                if p.allocated:
                    got[p.topic_id] = await fill(p.topic_id, p.allocated, p.target_difficulty)
            # Shortfall: offer the unmet places to every topic in priority order.
            if len(chosen) < count:
                scored = plan.priorities(topics)
                rest = sorted(scored, key=lambda k: (-scored[k], str(k)))
                by_id = {t.topic_id: t for t in topics}
                for topic_id in rest:
                    if len(chosen) >= count:
                        break
                    level = plan.current_level(by_id[topic_id].mastery_pct)
                    got[topic_id] = got.get(topic_id, 0) + await fill(
                        topic_id, count - len(chosen), plan.target_difficulty(level)
                    )
                    if topic_id not in ranking:
                        ranking.append(topic_id)

            if not chosen:
                raise NotFoundError(
                    "There are no suitable questions for this exam yet.",
                    code="no_questions_available",
                )
            rng.shuffle(chosen)
            n = len(chosen)
            planned = {p.topic_id: p for p in plans}
            by_id = {t.topic_id: t for t in topics}
            scored = plan.priorities(topics)
            rationale = []
            for topic_id in ranking:
                if got.get(topic_id, 0) == 0 and topic_id not in planned:
                    continue
                topic_plan = planned.get(topic_id)
                level = plan.current_level(by_id[topic_id].mastery_pct)
                rationale.append(
                    AdaptiveTopicOut(
                        topic_id=topic_id,
                        topic_name=names.get(topic_id, ""),
                        mastery_pct=by_id[topic_id].mastery_pct,
                        weightage=by_id[topic_id].weightage,
                        priority=scored[topic_id],
                        level=level,
                        target_difficulty=plan.target_difficulty(level),
                        planned=topic_plan.allocated if topic_plan else 0,
                        selected=got.get(topic_id, 0),
                        foundation_for=boosted.get(topic_id),
                    )
                )
            test = Test(
                id=test_id,
                exam_id=exam.id,
                owner_user_id=user.id,
                test_type=TestType.AI_ADAPTIVE,
                title="Adaptive practice",
                language_mode=language,
                duration_seconds=n * self._seconds,
                total_questions=n,
                total_marks=self._correct * n,
                marking_scheme={"correct": str(self._correct), "negative": str(self._negative)},
                selection_config={
                    "kind": "ai_adaptive",
                    "algorithm_version": plan.ALGORITHM_VERSION,
                    "idempotency_key": idempotency_key,
                    "requested": count,
                    "selected": n,
                    "due_included": len(due_picked),
                    "topics": [t.model_dump(mode="json") for t in rationale],
                },
                status=TestStatus.READY,
                created_by=user.id,
            )
            session.add(test)
            await session.flush()
            section = TestSection(
                id=uuid7(),
                test_id=test.id,
                position=1,
                name="Adaptive",
                subject_id=None,
                question_count=n,
                correct_marks=self._correct,
                negative_marks=self._negative,
            )
            session.add(section)
            await session.flush()
            session.add_all(
                TestQuestion(
                    test_id=test.id,
                    position=index,
                    question_id=question_id,
                    section_id=section.id,
                    marks=self._correct,
                    negative_marks=self._negative,
                )
                for index, question_id in enumerate(chosen, start=1)
            )
            await session.flush()
            return AdaptivePracticeOut(
                test_id=test.id,
                title=test.title,
                language=language,
                requested=count,
                selected=n,
                shortfall=count - n,
                due_included=len(due_picked),
                duration_seconds=test.duration_seconds,
                reused=False,
                topics=rationale,
            )

    # ── pieces ───────────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _replay(test: Test) -> AdaptivePracticeOut:
        cfg: dict[str, Any] = test.selection_config
        return AdaptivePracticeOut(
            test_id=test.id,
            title=test.title,
            language=test.language_mode,
            requested=int(cfg.get("requested", test.total_questions)),
            selected=test.total_questions,
            shortfall=int(cfg.get("requested", test.total_questions)) - test.total_questions,
            due_included=int(cfg.get("due_included", 0)),
            duration_seconds=test.duration_seconds,
            reused=True,
            topics=[AdaptiveTopicOut.model_validate(t) for t in cfg.get("topics", [])],
        )

    async def _topics(
        self, session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID, now: Any
    ) -> tuple[dict[uuid.UUID, str], list[plan.TopicInput]]:
        """Every syllabus topic of the exam plus any topic the student has practised, each with
        today's mastery (the 50 % prior when never practised) and the exam's weight."""
        weight_rows = await session.execute(
            select(ExamSyllabusTopic.topic_id, func.sum(ExamSyllabusTopic.weightage))
            .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
            .where(ExamStage.exam_id == exam_id)
            .group_by(ExamSyllabusTopic.topic_id)
        )
        weights: dict[uuid.UUID, Decimal | None] = dict(weight_rows.all())
        mastery: dict[uuid.UUID, Decimal] = {}
        for row in await session.scalars(
            select(UserTopicMastery).where(
                UserTopicMastery.user_id == user_id, UserTopicMastery.exam_id == exam_id
            )
        ):
            mastery[row.topic_id] = score_stored(row, now, self._params).mastery_pct
        topic_ids = set(weights) | set(mastery)
        names = dict(
            (
                await session.execute(select(Topic.id, Topic.name).where(Topic.id.in_(topic_ids)))
            ).all()
        )
        return names, [
            plan.TopicInput(
                topic_id=topic_id,
                mastery_pct=mastery.get(topic_id, _UNPRACTISED_MASTERY),
                weightage=weights.get(topic_id),
            )
            for topic_id in sorted(topic_ids, key=str)
        ]

    @staticmethod
    async def _due_mistakes(
        session: AsyncSession,
        user_id: uuid.UUID,
        exam_id: uuid.UUID,
        language: str,
        now: Any,
        limit: int,
    ) -> list[uuid.UUID]:
        query = (
            select(MistakeBookEntry.question_id)
            .join(Question, Question.id == MistakeBookEntry.question_id)
            .where(
                MistakeBookEntry.user_id == user_id,
                MistakeBookEntry.exam_id == exam_id,
                MistakeBookEntry.status == MistakeStatus.OPEN,
                MistakeBookEntry.next_review_at <= now,
                Question.status == QuestionStatus.PUBLISHED,
                has_language(language),
            )
            .order_by(
                MistakeBookEntry.next_review_at,
                MistakeBookEntry.wrong_count.desc(),
                MistakeBookEntry.question_id,
            )
            .limit(limit)
        )
        return list(await session.scalars(query))

    @staticmethod
    async def _pool(
        session: AsyncSession,
        user: User,
        exam_id: uuid.UUID,
        topic_id: uuid.UUID,
        language: str,
        test_id: uuid.UUID,
        *,
        exclude: set[uuid.UUID],
        target: str,
    ) -> list[uuid.UUID]:
        """Allowed, vetted questions for the topic, nearest the target difficulty first. Published
        AI questions before PYQs inside each distance, in the helpers' own stable order."""
        ai = await published_ai(session, exam_id, topic_id, language, test_id, exclude)
        pyq = await pyq_pool(session, user, exam_id, topic_id, language, exclude | set(ai))
        ordered = [*ai, *pyq]
        if not ordered:
            return []
        rows = (
            await session.execute(
                select(
                    Question.id,
                    Question.difficulty,
                    # the measured rate counts only once enough students have answered
                    case(
                        (QuestionStat.empirical_difficulty.is_not(None), QuestionStat.correct_rate),
                        else_=None,
                    ),
                    func.coalesce(QuestionStat.suspicious, False),
                )
                .join(QuestionStat, QuestionStat.question_id == Question.id, isouter=True)
                .where(Question.id.in_(ordered))
            )
        ).all()
        info = {r[0]: (r[1], r[2], bool(r[3])) for r in rows}
        return plan.order_pool(
            [
                plan.PoolItem(q, *info.get(q, ("", None, False)), position=i)
                for i, q in enumerate(ordered)
            ],
            target,
        )
