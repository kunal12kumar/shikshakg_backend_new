"""Starter PYQ-sharing data (idempotent): printed-source aliases for PDF extraction and the
"Bihar exams" pool (owner decision, Phase 2b). A pool's members and subjects are only seeded when
the pool is first created, so an admin's later changes are never undone by re-seeding."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.ids import uuid7
from app.modules.catalog.models import Exam, ExamStage, Subject
from app.modules.questions.models import ExamSourceAlias, PyqPool, PyqPoolExam, PyqPoolSubject

# (printed alias, exam slug, stage slug). Deliberately conservative: "BPSC" is left out because
# compilation books cite many BPSC recruitments (ASO, LDC, …) that are not the BPSC CCE exam.
ALIASES = [
    ("BSSC", "bssc", "written"),
    ("CSBC", "bihar-police", "written"),
]
POOL = (
    "bihar-exams",
    "Bihar exams",
    "General-studies PYQs shared by Bihar state exams.",
    ["bpsc", "bssc", "bihar-police"],
    ["history", "polity", "geography", "economics", "general-science", "current-affairs"],
)


@dataclass(slots=True)
class SharingSeedReport:
    aliases: int = 0
    pools: int = 0


async def seed_pyq_sharing(session_factory: async_sessionmaker[AsyncSession]) -> SharingSeedReport:
    report = SharingSeedReport()
    async with session_factory() as session, session.begin():
        for alias, exam_slug, stage_slug in ALIASES:
            exam_id = await session.scalar(select(Exam.id).where(Exam.slug == exam_slug))
            if exam_id is None:
                continue
            stage_id = await session.scalar(
                select(ExamStage.id).where(
                    ExamStage.exam_id == exam_id, ExamStage.slug == stage_slug
                )
            )
            inserted = await session.scalar(
                insert(ExamSourceAlias)
                .values(id=uuid7(), alias=alias, exam_id=exam_id, exam_stage_id=stage_id)
                .on_conflict_do_nothing(index_elements=[ExamSourceAlias.alias])
                .returning(ExamSourceAlias.id)
            )
            report.aliases += inserted is not None
        report.pools += await _seed_pool(session)
    return report


async def _seed_pool(session: AsyncSession) -> int:
    slug, name, description, exam_slugs, subject_slugs = POOL
    pool_id = await session.scalar(
        insert(PyqPool)
        .values(id=uuid7(), slug=slug, name=name, description=description)
        .on_conflict_do_nothing(index_elements=[PyqPool.slug])
        .returning(PyqPool.id)
    )
    if pool_id is None:
        return 0
    exams = (await session.scalars(select(Exam.id).where(Exam.slug.in_(exam_slugs)))).all()
    subjects = (
        await session.scalars(select(Subject.id).where(Subject.slug.in_(subject_slugs)))
    ).all()
    session.add_all(PyqPoolExam(pool_id=pool_id, exam_id=e) for e in exams)
    session.add_all(PyqPoolSubject(pool_id=pool_id, subject_id=s) for s in subjects)
    await session.flush()
    return 1
