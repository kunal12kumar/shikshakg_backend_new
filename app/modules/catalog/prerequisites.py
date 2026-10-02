"""Topic prerequisites: staff edit them, students and the planner read them.

Edits replace one topic's whole prerequisite list under a single advisory lock, so two staff
members editing at once cannot together close a cycle that neither would alone (a cycle check
cannot be a database constraint). Reads are plain catalogue data.
"""

import hashlib
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.modules.catalog import graph
from app.modules.catalog.models import (
    Exam,
    ExamStage,
    ExamSyllabusTopic,
    Subject,
    Topic,
    TopicPrerequisite,
)
from app.modules.identity.dependencies import CurrentUserDep, StaffDep
from app.platform.audit import record_admin_action

MAX_PREREQUISITES = 10
_LOCK = int.from_bytes(hashlib.sha256(b"topic-prerequisite-graph").digest()[:8], "big", signed=True)


class TopicRefOut(BaseModel):
    topic_id: uuid.UUID
    topic_name: str
    subject_name: str


class PrerequisitesOut(BaseModel):
    topic: TopicRefOut
    prerequisites: list[TopicRefOut]  # direct, by name
    unlocks: list[TopicRefOut]  # topics that list this one directly
    learning_order: list[TopicRefOut]  # all direct and indirect prerequisites, foundations first


class PrerequisitesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prerequisite_ids: list[uuid.UUID] = Field(max_length=MAX_PREREQUISITES)


class GraphEdgeOut(BaseModel):
    prerequisite_id: uuid.UUID
    topic_id: uuid.UUID


class ExamGraphOut(BaseModel):
    exam_slug: str
    topics: list[TopicRefOut]  # the exam's syllabus topics, prerequisites before dependents
    edges: list[GraphEdgeOut]  # only edges whose two ends are both in the syllabus


class PrerequisiteService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    # ── reads ────────────────────────────────────────────────────────────────────────────────

    async def for_topic(self, topic_id: uuid.UUID) -> PrerequisitesOut:
        async with self._sessions() as session:
            edges = await all_edges(session)
            refs = await topic_refs(session, _ids(edges) | {topic_id})
            if topic_id not in refs:
                raise NotFoundError("Topic not found.", code="topic_not_found")
        text_edges = [(str(a), str(b)) for a, b in edges]
        me = str(topic_id)
        depths = graph.prerequisite_depths(me, text_edges)
        order = graph.topological_order([me, *depths], text_edges)
        direct = sorted(
            (a for a, b in text_edges if b == me), key=lambda i: refs[uuid.UUID(i)].topic_name
        )
        unlocks = sorted(
            (b for a, b in text_edges if a == me), key=lambda i: refs[uuid.UUID(i)].topic_name
        )
        return PrerequisitesOut(
            topic=refs[topic_id],
            prerequisites=[refs[uuid.UUID(i)] for i in direct],
            unlocks=[refs[uuid.UUID(i)] for i in unlocks],
            learning_order=[refs[uuid.UUID(i)] for i in order if i != me],
        )

    async def for_exam(self, exam_slug: str) -> ExamGraphOut:
        async with self._sessions() as session:
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
            if exam_id is None:
                raise NotFoundError("Exam not found.", code="exam_not_found")
            topic_ids = set(
                await session.scalars(
                    select(ExamSyllabusTopic.topic_id)
                    .join(ExamStage, ExamStage.id == ExamSyllabusTopic.exam_stage_id)
                    .where(ExamStage.exam_id == exam_id)
                    .distinct()
                )
            )
            edges = [
                (a, b) for a, b in await all_edges(session) if a in topic_ids and b in topic_ids
            ]
            refs = await topic_refs(session, topic_ids)
        order = graph.topological_order(
            [str(t) for t in topic_ids], [(str(a), str(b)) for a, b in edges]
        )
        return ExamGraphOut(
            exam_slug=exam_slug,
            topics=[refs[uuid.UUID(i)] for i in order],
            edges=[GraphEdgeOut(prerequisite_id=a, topic_id=b) for a, b in sorted(edges, key=str)],
        )

    # ── the edit ─────────────────────────────────────────────────────────────────────────────

    async def replace(
        self, actor: uuid.UUID, topic_id: uuid.UUID, prerequisite_ids: list[uuid.UUID]
    ) -> PrerequisitesOut:
        wanted = list(dict.fromkeys(prerequisite_ids))  # drop duplicates, keep order
        async with self._sessions() as session, session.begin():
            await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK})
            if await session.get(Topic, topic_id) is None:
                raise NotFoundError("Topic not found.", code="topic_not_found")
            if topic_id in wanted:
                raise BadRequestError(
                    "A topic cannot be its own prerequisite.", code="self_prerequisite"
                )
            known = set(await session.scalars(select(Topic.id).where(Topic.id.in_(wanted))))
            missing = [str(i) for i in wanted if i not in known]
            if missing:
                raise BadRequestError(
                    "Some prerequisite topics do not exist.",
                    code="unknown_topic",
                    details={"topic_ids": missing},
                )
            before = [(a, b) for a, b in await all_edges(session)]
            others = [(str(a), str(b)) for a, b in before if b != topic_id]
            added = [(str(p), str(topic_id)) for p in wanted]
            cycle = graph.would_create_cycle(others, added)
            if cycle is not None:
                raise ConflictError(
                    "That would make topics depend on each other in a circle.",
                    code="prerequisite_cycle",
                    details={"cycle": cycle},
                )
            await session.execute(
                delete(TopicPrerequisite).where(TopicPrerequisite.topic_id == topic_id)
            )
            session.add_all(
                TopicPrerequisite(topic_id=topic_id, prerequisite_topic_id=p, created_by=actor)
                for p in wanted
            )
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="catalog.topic_prerequisites_replaced",
                entity_type="topic",
                entity_id=topic_id,
                before={"prerequisite_ids": sorted(str(a) for a, b in before if b == topic_id)},
                after={"prerequisite_ids": sorted(str(p) for p in wanted)},
            )
        return await self.for_topic(topic_id)

    async def edges_for(self, session: AsyncSession) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """All edges as (prerequisite, topic), for the planner and adaptive practice."""
        return await all_edges(session)


async def all_edges(session: AsyncSession) -> list[tuple[uuid.UUID, uuid.UUID]]:
    rows = await session.execute(
        select(TopicPrerequisite.prerequisite_topic_id, TopicPrerequisite.topic_id)
    )
    return [(a, b) for a, b in rows.all()]


def _ids(edges: list[tuple[uuid.UUID, uuid.UUID]]) -> set[uuid.UUID]:
    return {x for edge in edges for x in edge}


async def topic_refs(session: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, TopicRefOut]:
    if not ids:
        return {}
    rows = await session.execute(
        select(Topic.id, Topic.name, Subject.name)
        .join(Subject, Subject.id == Topic.subject_id)
        .where(Topic.id.in_(ids))
    )
    return {i: TopicRefOut(topic_id=i, topic_name=n, subject_name=s) for i, n, s in rows.all()}


# ── routes ───────────────────────────────────────────────────────────────────────────────────

router = APIRouter(tags=["topic-prerequisites"])
admin_router = APIRouter(prefix="/admin", tags=["admin: topic prerequisites"])


def get_prerequisites(request: Request) -> PrerequisiteService:
    service: PrerequisiteService = request.app.state.prerequisites
    return service


PrerequisitesDep = Annotated[PrerequisiteService, Depends(get_prerequisites)]


@router.get("/topics/{topic_id}/prerequisites")
async def topic_prerequisites(
    topic_id: uuid.UUID, _user: CurrentUserDep, service: PrerequisitesDep
) -> PrerequisitesOut:
    """What to learn before this topic (direct and, in order, indirect) and what it unlocks."""
    return await service.for_topic(topic_id)


@router.get("/exams/{exam_slug}/topic-graph")
async def exam_topic_graph(
    exam_slug: str, _user: CurrentUserDep, service: PrerequisitesDep
) -> ExamGraphOut:
    """The exam's syllabus topics in learning order, with the prerequisite edges between them."""
    return await service.for_exam(exam_slug)


@admin_router.put("/topics/{topic_id}/prerequisites")
async def replace_prerequisites(
    topic_id: uuid.UUID, data: PrerequisitesIn, staff: StaffDep, service: PrerequisitesDep
) -> PrerequisitesOut:
    """Replace the topic's whole prerequisite list (empty clears it). Refused with 409
    `prerequisite_cycle` if it would make topics depend on each other in a circle."""
    return await service.replace(staff.id, topic_id, data.prerequisite_ids)
