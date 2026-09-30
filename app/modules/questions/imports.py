"""JSON question import (spec §16 format): staged, leased, resumable, idempotent.

Upload: the file is validated for shape only, then every record is staged as a
`question_import_items` row in the same transaction as the job and its outbox event. Nothing
is lost if the broker is down, and a double-clicked upload returns the running job
(partial unique index on the file hash).

Processing (ingest worker): a run leases the job with a conditional UPDATE (plan §8 #13) and
works through pending items in batches, one transaction per batch and one SAVEPOINT per
record, so one bad record never sinks its neighbours. A run stops cleanly at its time budget
and re-queues itself. A crashed run's lease expires and the sweeper picks the job up again.
Items already processed are never redone.

Idempotency: a PYQ is identified by (paper, question number), anything else by its
`question_id`. Importing the same file again reports every record `unchanged`. The Hindi and
English records of one question merge into one question with two translations; they must agree
on the answer key and classification or the later record fails with a precise error.
Published questions are never changed by an import (edit them in the admin editor).
"""

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError
from app.core.ids import uuid7
from app.core.logging import get_logger
from app.db.errors import violation
from app.db.retry import retry_on_transient
from app.modules.catalog.models import Exam, ExamStage, Subject, Subtopic, Topic
from app.modules.questions.models import (
    ExamPaper,
    ImportItemStatus,
    ImportSource,
    ImportStatus,
    Question,
    QuestionImportItem,
    QuestionImportJob,
    QuestionStatus,
    QuestionTranslation,
    SourceType,
)
from app.modules.questions.validation import (
    ContentError,
    ParsedRecord,
    content_hash,
    parse_import_record,
)
from app.platform.audit import record_admin_action
from app.platform.outbox import publish_event

log = get_logger(__name__)

IMPORT_REQUESTED_EVENT = "questions.import_requested"
_EXTERNAL_ID_MAX = 128

RunOutcome = Literal["completed", "partial", "skipped", "lost_lease", "failed"]


@dataclass(frozen=True, slots=True)
class ImportOptions:
    publish: bool = False
    create_missing_taxonomy: bool = False

    def as_dict(self) -> dict[str, bool]:
        return {"publish": self.publish, "create_missing_taxonomy": self.create_missing_taxonomy}


@dataclass(frozen=True, slots=True)
class ImportLimits:
    max_bytes: int
    max_records: int


@dataclass(frozen=True, slots=True)
class CreatedJob:
    job_id: uuid.UUID
    deduplicated: bool


def parse_import_file(body: bytes, limits: ImportLimits) -> list[Any]:
    """Shape-check an uploaded file. Individual records are validated later, one by one, so
    the report can say exactly which record is wrong."""
    if len(body) > limits.max_bytes:
        raise BadRequestError(
            f"The file is larger than {limits.max_bytes // (1024 * 1024)} MB. Split it up.",
            code="file_too_large",
        )
    try:
        document = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BadRequestError("The file isn't valid UTF-8 JSON.", code="invalid_json") from exc
    records = document.get("questions") if isinstance(document, dict) else document
    if not isinstance(records, list):
        raise BadRequestError(
            'Upload a JSON array of questions, or an object with a "questions" array.',
            code="invalid_import_shape",
        )
    if not records:
        raise BadRequestError("The file has no questions.", code="empty_import")
    if len(records) > limits.max_records:
        raise BadRequestError(
            f"The file has more than {limits.max_records} questions. Split it up.",
            code="too_many_records",
        )
    return records


def _external_id_of(record: Any) -> str | None:
    value = record.get("question_id") if isinstance(record, dict) else None
    if not isinstance(value, str):
        return None
    return value.strip()[:_EXTERNAL_ID_MAX] or None


async def create_import_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    actor: uuid.UUID,
    filename: str,
    body: bytes,
    options: ImportOptions,
    limits: ImportLimits,
) -> CreatedJob:
    records = parse_import_file(body, limits)
    digest = hashlib.sha256(body).digest()
    async with session_factory() as session, session.begin():
        job_id = await session.scalar(
            insert(QuestionImportJob)
            .values(
                id=uuid7(),
                source=ImportSource.JSON,
                filename=filename[:255],
                file_sha256=digest,
                file_size=len(body),
                options=options.as_dict(),
                total_records=len(records),
                created_by=actor,
            )
            .on_conflict_do_nothing(
                index_elements=[QuestionImportJob.file_sha256],
                index_where=QuestionImportJob.status.in_(
                    [ImportStatus.PENDING, ImportStatus.PROCESSING]
                ),
            )
            .returning(QuestionImportJob.id)
        )
        if job_id is None:
            running = await session.scalar(
                select(QuestionImportJob.id).where(
                    QuestionImportJob.file_sha256 == digest,
                    QuestionImportJob.status.in_([ImportStatus.PENDING, ImportStatus.PROCESSING]),
                )
            )
            if running is not None:
                return CreatedJob(job_id=running, deduplicated=True)
            raise BadRequestError("Upload the file again.", code="import_race")  # pragma: no cover
        await session.execute(
            insert(QuestionImportItem),
            [
                {
                    "import_job_id": job_id,
                    "record_index": index,
                    "external_id": _external_id_of(record),
                    "payload": record,
                }
                for index, record in enumerate(records)
            ],
        )
        await record_admin_action(
            session,
            actor_user_id=actor,
            action="questions.import_created",
            entity_type="question_import_job",
            entity_id=job_id,
            after={"filename": filename, "records": len(records), **options.as_dict()},
        )
        await publish_event(
            session,
            event_type=IMPORT_REQUESTED_EVENT,
            aggregate_type="question_import_job",
            aggregate_id=job_id,
            payload={"job_id": str(job_id)},
        )
    return CreatedJob(job_id=job_id, deduplicated=False)


async def request_resume(session: AsyncSession, job_id: uuid.UUID) -> None:
    """Queue another processing run for an unfinished job (manual resume)."""
    await publish_event(
        session,
        event_type=IMPORT_REQUESTED_EVENT,
        aggregate_type="question_import_job",
        aggregate_id=job_id,
        payload={"job_id": str(job_id), "resume": True},
    )


# ── reference resolution ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Paper:
    id: uuid.UUID
    exam_id: uuid.UUID
    exam_stage_id: uuid.UUID
    year: int
    is_partial: bool


@dataclass(slots=True)
class _Refs:
    """Per-batch lookup cache. Entries learned inside a record's SAVEPOINT are kept pending
    until that savepoint is released, so a rolled-back record can't leave behind ids of rows
    that no longer exist."""

    session: AsyncSession
    create_taxonomy: bool
    actor: uuid.UUID | None
    committed: dict[tuple[Any, ...], Any] = field(default_factory=dict)
    pending: dict[tuple[Any, ...], Any] = field(default_factory=dict)

    def _get(self, key: tuple[Any, ...]) -> Any:
        return self.pending.get(key, self.committed.get(key))

    def _put(self, key: tuple[Any, ...], value: Any) -> Any:
        self.pending[key] = value
        return value

    def release(self) -> None:
        self.committed.update(self.pending)
        self.pending.clear()

    def discard(self) -> None:
        self.pending.clear()

    async def exam(self, slug: str) -> uuid.UUID:
        key = ("exam", slug)
        if (cached := self._get(key)) is not None:
            return cached  # type: ignore[no-any-return]
        exam_id = await self.session.scalar(select(Exam.id).where(Exam.slug == slug))
        if exam_id is None:
            raise ContentError(
                "unknown_exam", "No exam with this id exists in the catalog.", {"exam": slug}
            )
        return self._put(key, exam_id)  # type: ignore[no-any-return]

    async def stage(
        self, exam_id: uuid.UUID, slug: str | None, *, required: bool
    ) -> uuid.UUID | None:
        key = ("stage", exam_id, slug)
        if (cached := self._get(key)) is not None:
            return cached  # type: ignore[no-any-return]
        if slug is not None:
            stage_id = await self.session.scalar(
                select(ExamStage.id).where(ExamStage.exam_id == exam_id, ExamStage.slug == slug)
            )
            if stage_id is None:
                raise ContentError(
                    "unknown_stage", "This exam has no such stage.", {"exam_stage": slug}
                )
            return self._put(key, stage_id)  # type: ignore[no-any-return]
        if not required:
            return None
        stages = (
            await self.session.scalars(select(ExamStage.id).where(ExamStage.exam_id == exam_id))
        ).all()
        if len(stages) != 1:
            raise ContentError(
                "stage_required", "This exam has several stages: set metadata.exam_stage."
            )
        return self._put(key, stages[0])  # type: ignore[no-any-return]

    async def _get_or_create(
        self,
        model: type[Subject] | type[Topic] | type[Subtopic],
        match: dict[str, Any],
        name: str | None,
        code: str,
        label: str,
    ) -> uuid.UUID:
        key = (model.__tablename__, *match.values())
        if (cached := self._get(key)) is not None:
            return cached  # type: ignore[no-any-return]
        conditions = [getattr(model, column) == value for column, value in match.items()]
        found = await self.session.scalar(select(model.id).where(*conditions))
        if found is None and self.create_taxonomy:
            slug = match["slug"]
            await self.session.execute(
                insert(model)
                .values(id=uuid7(), name=name or slug.replace("-", " ").title(), **match)
                .on_conflict_do_nothing()
            )
            found = await self.session.scalar(select(model.id).where(*conditions))
        if found is None:
            raise ContentError(
                code,
                f"No {label} with this id exists (or turn on create_missing_taxonomy).",
                {label: match["slug"]},
            )
        return self._put(key, found)  # type: ignore[no-any-return]

    async def subject(self, slug: str, name: str | None) -> uuid.UUID:
        return await self._get_or_create(
            Subject, {"slug": slug}, name, "unknown_subject", "subject"
        )

    async def topic(self, subject_id: uuid.UUID, slug: str, name: str | None) -> uuid.UUID:
        return await self._get_or_create(
            Topic, {"subject_id": subject_id, "slug": slug}, name, "unknown_topic", "topic"
        )

    async def subtopic(self, topic_id: uuid.UUID, slug: str, name: str | None) -> uuid.UUID:
        return await self._get_or_create(
            Subtopic, {"topic_id": topic_id, "slug": slug}, name, "unknown_subtopic", "subtopic"
        )

    async def paper(
        self, record: ParsedRecord, exam_id: uuid.UUID, stage_id: uuid.UUID
    ) -> tuple[_Paper, list[dict[str, Any]]]:
        code, year = record.paper_code, record.year
        if code is None or year is None:  # pragma: no cover — parse_import_record guarantees both
            raise ContentError("pyq_fields_missing", "A PYQ needs its paper and year.")
        key = ("paper", code)
        paper: _Paper | None = self._get(key)
        warnings: list[dict[str, Any]] = []
        if paper is None:
            exam_name = await self.session.scalar(select(Exam.name).where(Exam.id == exam_id))
            await self.session.execute(
                insert(ExamPaper)
                .values(
                    id=uuid7(),
                    exam_id=exam_id,
                    exam_stage_id=stage_id,
                    paper_code=code,
                    year=year,
                    exam_date=record.exam_date,
                    shift=record.shift,
                    title=record.paper_title or f"{exam_name} {year} ({code})",
                    is_partial=record.paper_is_partial,
                    created_by=self.actor,
                )
                .on_conflict_do_nothing(index_elements=[ExamPaper.paper_code])
            )
            row = (
                await self.session.execute(
                    select(
                        ExamPaper.id,
                        ExamPaper.exam_id,
                        ExamPaper.exam_stage_id,
                        ExamPaper.year,
                        ExamPaper.exam_date,
                        ExamPaper.is_partial,
                    ).where(ExamPaper.paper_code == code)
                )
            ).one()
            paper = _Paper(row.id, row.exam_id, row.exam_stage_id, row.year, row.is_partial)
            if record.exam_date is not None and row.exam_date not in (None, record.exam_date):
                warnings.append({"code": "paper_date_mismatch", "paper_date": str(row.exam_date)})
            self._put(key, paper)
        if (paper.exam_id, paper.exam_stage_id, paper.year) != (exam_id, stage_id, year):
            raise ContentError(
                "paper_mismatch",
                "This paper id already belongs to a different exam, stage or year.",
                {"paper_id": code},
            )
        if record.question_number is None and not paper.is_partial:
            raise ContentError(
                "question_number_required",
                "This paper is complete, so its questions need their number.",
                {"paper_id": code},
            )
        return paper, warnings


# ── applying one record ──────────────────────────────────────────────────────────────────────

_NEUTRAL_FIELDS = (
    "exam_id",
    "exam_stage_id",
    "subject_id",
    "topic_id",
    "subtopic_id",
    "difficulty",
    "question_type",
    "pattern",
    "source_reference",
)
_QUESTION_COLUMNS = (
    Question.id,
    Question.external_id,
    Question.source_type,
    Question.status,
    Question.correct_options,
    *(getattr(Question, name) for name in _NEUTRAL_FIELDS),
)


@dataclass(frozen=True, slots=True)
class _JobContext:
    job_id: uuid.UUID
    options: ImportOptions
    actor: uuid.UUID | None


@dataclass(slots=True)
class _Applied:
    status: ImportItemStatus
    question_id: uuid.UUID
    warnings: list[dict[str, Any]]


async def _find_question(
    session: AsyncSession, record: ParsedRecord, paper_id: uuid.UUID | None
) -> Any:
    query = select(*_QUESTION_COLUMNS).with_for_update()
    if paper_id is not None and record.question_number is not None:
        query = query.where(
            Question.paper_id == paper_id, Question.question_number == record.question_number
        )
    else:
        query = query.where(Question.external_id == record.external_id)
    return (await session.execute(query)).one_or_none()


async def _touched_earlier_in_job(
    session: AsyncSession, ctx: _JobContext, question_id: uuid.UUID, record_index: int
) -> bool:
    return bool(
        await session.scalar(
            select(
                select(QuestionImportItem.record_index)
                .where(
                    QuestionImportItem.question_id == question_id,
                    QuestionImportItem.import_job_id == ctx.job_id,
                    QuestionImportItem.record_index != record_index,
                    QuestionImportItem.status != ImportItemStatus.FAILED,
                )
                .exists()
            )
        )
    )


async def _possible_duplicates(
    session: AsyncSession, exam_id: uuid.UUID, question_id: uuid.UUID, digest: bytes
) -> list[str]:
    rows = await session.scalars(
        select(QuestionTranslation.question_id)
        .join(Question, Question.id == QuestionTranslation.question_id)
        .where(
            QuestionTranslation.content_hash == digest,
            Question.exam_id == exam_id,
            QuestionTranslation.question_id != question_id,
        )
        .distinct()
        .limit(3)
    )
    return [str(value) for value in rows]


async def _apply_record(
    session: AsyncSession,
    ctx: _JobContext,
    refs: _Refs,
    record_index: int,
    record: ParsedRecord,
) -> _Applied:
    warnings = list(record.warnings)
    is_pyq = record.source_type == SourceType.PYQ
    exam_id = await refs.exam(record.exam_slug)
    stage_id = await refs.stage(exam_id, record.stage_slug, required=is_pyq)
    subject_id = await refs.subject(record.subject_slug, record.subject_name)
    topic_id = (
        await refs.topic(subject_id, record.topic_slug, record.topic_name)
        if record.topic_slug
        else None
    )
    subtopic_id = (
        await refs.subtopic(topic_id, record.subtopic_slug, record.subtopic_name)
        if record.subtopic_slug and topic_id is not None
        else None
    )
    paper_id: uuid.UUID | None = None
    paper_partial: bool | None = None
    if is_pyq:
        assert stage_id is not None  # noqa: S101 — required above
        paper, paper_warnings = await refs.paper(record, exam_id, stage_id)
        paper_id, paper_partial = paper.id, paper.is_partial
        warnings.extend(paper_warnings)

    neutral: dict[str, Any] = {
        "exam_id": exam_id,
        "exam_stage_id": stage_id,
        "subject_id": subject_id,
        "topic_id": topic_id,
        "subtopic_id": subtopic_id,
        "difficulty": record.difficulty.value,
        "question_type": record.question_type.value,
        "pattern": record.pattern.value,
        "source_reference": record.source_reference,
    }
    publish_now = ctx.options.publish and topic_id is not None
    if ctx.options.publish and topic_id is None:
        warnings.append({"code": "left_in_review_unclassified"})

    existing = await _find_question(session, record, paper_id)
    created = changed = False
    if existing is None:
        external_id = record.external_id
        if external_id is not None and await session.scalar(
            select(Question.id).where(Question.external_id == external_id)
        ):
            if not is_pyq:  # pragma: no cover — found by external id above
                raise ContentError("external_id_conflict", "This question_id is already used.")
            warnings.append({"code": "external_id_in_use", "question_id": external_id})
            external_id = None
        new_id = await session.scalar(
            insert(Question)
            .values(
                id=uuid7(),
                external_id=external_id,
                source_type=record.source_type.value,
                paper_id=paper_id,
                paper_is_partial=paper_partial,
                question_number=record.question_number if is_pyq else None,
                year=record.year if is_pyq else None,
                correct_options=record.correct_options,
                status=QuestionStatus.PUBLISHED if publish_now else QuestionStatus.IN_REVIEW,
                published_at=func.now() if publish_now else None,
                reviewed_by=ctx.actor if publish_now else None,
                reviewed_at=func.now() if publish_now else None,
                created_by=ctx.actor,
                **neutral,
            )
            .on_conflict_do_nothing()
            .returning(Question.id)
        )
        if new_id is not None:
            question_id, created = new_id, True
            status = QuestionStatus.PUBLISHED if publish_now else QuestionStatus.IN_REVIEW
        else:  # created concurrently by another import: continue as an existing question
            existing = await _find_question(session, record, paper_id)
            if existing is None:
                raise ContentError(
                    "external_id_conflict", "This question_id is already used by another question."
                )
    if existing is not None:
        question_id, status = existing.id, QuestionStatus(existing.status)
        if existing.source_type != record.source_type.value:
            raise ContentError(
                "source_type_mismatch",
                "This question_id belongs to a question with a different source type.",
                {"existing": existing.source_type},
            )
        if list(existing.correct_options) != record.correct_options:
            raise ContentError(
                "answer_key_mismatch",
                "This record's answer differs from the stored answer key. Fix the file, or "
                "change the key in the question editor.",
                {"stored": list(existing.correct_options), "record": record.correct_options},
            )
        differing = sorted(
            name for name in _NEUTRAL_FIELDS if getattr(existing, name) != neutral[name]
        )
        touched = await _touched_earlier_in_job(session, ctx, question_id, record_index)
        if differing and touched:
            raise ContentError(
                "metadata_mismatch",
                "An earlier record in this file describes the same question differently.",
                {"fields": differing},
            )
        if differing and status == QuestionStatus.PUBLISHED:
            raise ContentError(
                "published_question_changed",
                "This question is published; edit it in the question editor instead.",
                {"fields": differing},
            )
        values: dict[str, Any] = {name: neutral[name] for name in differing}
        if publish_now and status in (QuestionStatus.DRAFT, QuestionStatus.IN_REVIEW):
            values |= {
                "status": QuestionStatus.PUBLISHED,
                "published_at": func.now(),
                "reviewed_by": ctx.actor,
                "reviewed_at": func.now(),
            }
        if values:
            await session.execute(
                update(Question)
                .where(Question.id == question_id)
                .values(**values, version=Question.version + 1)
            )
            changed = True

    # Option keys must match across the question's translations.
    other_keys: list[str] = list(
        await session.scalars(
            select(func.jsonb_object_keys(QuestionTranslation.options))
            .where(
                QuestionTranslation.question_id == question_id,
                QuestionTranslation.language != record.language.value,
            )
            .distinct()
        )
    )
    if other_keys and sorted(other_keys) != sorted(record.options):
        raise ContentError(
            "option_keys_mismatch",
            "The other language of this question has a different set of options.",
            {"stored": sorted(other_keys), "record": sorted(record.options)},
        )

    digest = content_hash(record.stem, record.options)
    translation = (
        await session.execute(
            select(
                QuestionTranslation.stem,
                QuestionTranslation.options,
                QuestionTranslation.explanation,
            ).where(
                QuestionTranslation.question_id == question_id,
                QuestionTranslation.language == record.language.value,
            )
        )
    ).one_or_none()
    content = {"stem": record.stem, "options": record.options, "explanation": record.explanation}
    translation_changed = False
    if translation is None:
        await session.execute(
            insert(QuestionTranslation).values(
                question_id=question_id,
                language=record.language.value,
                content_hash=digest,
                **content,
            )
        )
        translation_changed = True
    elif (translation.stem, translation.options, translation.explanation) != (
        record.stem,
        record.options,
        record.explanation,
    ):
        if not created and await _touched_earlier_in_job(session, ctx, question_id, record_index):
            raise ContentError(
                "conflicting_duplicate_record",
                "An earlier record in this file has different text for this question and language.",
            )
        if status == QuestionStatus.PUBLISHED:
            raise ContentError(
                "published_question_changed",
                "This question is published; edit it in the question editor instead.",
                {"fields": ["translation"]},
            )
        await session.execute(
            update(QuestionTranslation)
            .where(
                QuestionTranslation.question_id == question_id,
                QuestionTranslation.language == record.language.value,
            )
            .values(content_hash=digest, **content)
        )
        translation_changed = True
    if translation_changed:
        if not created and not changed:
            await session.execute(
                update(Question)
                .where(Question.id == question_id)
                .values(version=Question.version + 1)
            )
        duplicates = await _possible_duplicates(session, exam_id, question_id, digest)
        if duplicates:
            warnings.append({"code": "possible_duplicate", "question_ids": duplicates})

    if created:
        outcome = ImportItemStatus.CREATED
    elif changed or translation_changed:
        outcome = ImportItemStatus.UPDATED
    else:
        outcome = ImportItemStatus.UNCHANGED
    return _Applied(status=outcome, question_id=question_id, warnings=warnings)


# ── running a job ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RunSettings:
    batch_size: int = 200
    lease_seconds: int = 300
    time_budget_seconds: float = 240.0
    max_runs: int = 20


async def _claim(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    token: uuid.UUID,
    settings: RunSettings,
) -> Any:
    lease_free = or_(
        QuestionImportJob.locked_until.is_(None), QuestionImportJob.locked_until < func.now()
    )
    async with session_factory() as session, session.begin():
        return (
            await session.execute(
                update(QuestionImportJob)
                .where(
                    QuestionImportJob.id == job_id,
                    or_(
                        QuestionImportJob.status == ImportStatus.PENDING,
                        and_(QuestionImportJob.status == ImportStatus.PROCESSING, lease_free),
                    ),
                )
                .values(
                    status=ImportStatus.PROCESSING,
                    lease_token=token,
                    locked_until=func.now() + timedelta(seconds=settings.lease_seconds),
                    runs=QuestionImportJob.runs + 1,
                    started_at=func.coalesce(QuestionImportJob.started_at, func.now()),
                )
                .returning(
                    QuestionImportJob.options, QuestionImportJob.created_by, QuestionImportJob.runs
                )
            )
        ).one_or_none()


async def _finish(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    token: uuid.UUID,
    *,
    status: ImportStatus,
    error: dict[str, Any] | None = None,
) -> bool:
    async with session_factory() as session, session.begin():
        counts = dict(
            (
                await session.execute(
                    select(QuestionImportItem.status, func.count())
                    .where(QuestionImportItem.import_job_id == job_id)
                    .group_by(QuestionImportItem.status)
                )
            ).all()
        )
        finished = await session.scalar(
            update(QuestionImportJob)
            .where(QuestionImportJob.id == job_id, QuestionImportJob.lease_token == token)
            .values(
                status=status,
                error=error,
                created_count=counts.get(ImportItemStatus.CREATED, 0),
                updated_count=counts.get(ImportItemStatus.UPDATED, 0),
                unchanged_count=counts.get(ImportItemStatus.UNCHANGED, 0),
                failed_count=counts.get(ImportItemStatus.FAILED, 0),
                finished_at=func.now(),
                locked_until=None,
                lease_token=None,
            )
            .returning(QuestionImportJob.id)
        )
    return finished is not None


async def _release(
    session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID, token: uuid.UUID
) -> None:
    """Give the lease back early so the follow-up run can start at once."""
    async with session_factory() as session, session.begin():
        await session.execute(
            update(QuestionImportJob)
            .where(QuestionImportJob.id == job_id, QuestionImportJob.lease_token == token)
            .values(locked_until=None)
        )


async def _process_item(session: AsyncSession, ctx: _JobContext, refs: _Refs, item: Any) -> None:
    """Apply one staged record and record its outcome on the item row straight away, so later
    records in the same batch can see it (the same-file consistency checks rely on that)."""
    error: dict[str, Any] | None = None
    applied: _Applied | None = None
    warnings: list[dict[str, Any]] = []
    try:
        record = parse_import_record(item.payload)
        warnings = record.warnings
        async with session.begin_nested():
            applied = await _apply_record(session, ctx, refs, item.record_index, record)
        refs.release()
    except ContentError as exc:
        refs.discard()
        error = {"code": exc.code, "message": exc.message, "details": exc.details}
    except (IntegrityError, DataError) as exc:
        refs.discard()
        v = violation(exc) if isinstance(exc, IntegrityError) else None
        error = {
            "code": "constraint_violation" if v else "invalid_value",
            "message": "The database rejected this record.",
            "details": {"constraint": v.constraint} if v else None,
        }
    await session.execute(
        update(QuestionImportItem)
        .where(
            QuestionImportItem.import_job_id == ctx.job_id,
            QuestionImportItem.record_index == item.record_index,
            QuestionImportItem.status == ImportItemStatus.PENDING,
        )
        .values(
            status=applied.status if applied else ImportItemStatus.FAILED,
            question_id=applied.question_id if applied else None,
            warnings=applied.warnings if applied else warnings,
            error=error,
            processed_at=func.now(),
        )
    )


async def run_import_job(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    settings: RunSettings | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> RunOutcome:
    settings = settings or RunSettings()
    token = uuid7()
    claimed = await _claim(session_factory, job_id, token, settings)
    if claimed is None:
        return "skipped"  # finished, or another run holds a live lease
    if claimed.runs > settings.max_runs:
        await _finish(
            session_factory,
            job_id,
            token,
            status=ImportStatus.FAILED,
            error={"code": "too_many_runs", "message": "The import kept failing; check the logs."},
        )
        return "failed"
    stored = claimed.options
    ctx = _JobContext(
        job_id=job_id,
        options=ImportOptions(
            publish=bool(stored.get("publish")),
            create_missing_taxonomy=bool(stored.get("create_missing_taxonomy")),
        ),
        actor=claimed.created_by,
    )
    try:
        outcome = await _run_batches(session_factory, ctx, token, settings, clock)
    except BaseException:
        # Let the retry (or the next sweep) start at once instead of waiting out the lease.
        await _release(session_factory, job_id, token)
        raise
    if outcome == "completed":
        await _finish(session_factory, job_id, token, status=ImportStatus.COMPLETED)
        log.info("questions.import_completed", job_id=str(job_id))
    return outcome


class _LeaseLostError(Exception):
    pass


def _lock_order(item: Any) -> tuple[str, int, str, int]:
    """Process a batch in a global key order (paper, question number, question id), not file
    order, so concurrent imports of overlapping files take row locks in the same order and
    can't deadlock each other. Records of the same question keep their file order."""
    payload = item.payload if isinstance(item.payload, dict) else {}
    meta = payload.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    paper = str(meta.get("paper_id") or "").strip().upper()
    number = meta.get("question_number")
    number = number if isinstance(number, int) and not isinstance(number, bool) else 0
    external = "" if paper else str(payload.get("question_id") or "")
    return (paper, number, external, item.record_index)


@retry_on_transient(attempts=5)
async def _run_one_batch(
    session_factory: async_sessionmaker[AsyncSession],
    ctx: _JobContext,
    token: uuid.UUID,
    settings: RunSettings,
    last_index: int,
) -> int | None:
    """One batch in one transaction. Returns the last record index processed, or None when
    nothing is pending. A deadlock or serialization failure rolls the whole batch back (its
    items stay pending), so retrying it is safe."""
    async with session_factory() as session, session.begin():
        still_ours = await session.scalar(
            update(QuestionImportJob)
            .where(
                QuestionImportJob.id == ctx.job_id,
                QuestionImportJob.lease_token == token,
                QuestionImportJob.status == ImportStatus.PROCESSING,
            )
            .values(locked_until=func.now() + timedelta(seconds=settings.lease_seconds))
            .returning(QuestionImportJob.id)
        )
        if still_ours is None:
            raise _LeaseLostError
        items = (
            await session.execute(
                select(QuestionImportItem.record_index, QuestionImportItem.payload)
                .where(
                    QuestionImportItem.import_job_id == ctx.job_id,
                    QuestionImportItem.status == ImportItemStatus.PENDING,
                    QuestionImportItem.record_index > last_index,
                )
                .order_by(QuestionImportItem.record_index)
                .limit(settings.batch_size)
            )
        ).all()
        if not items:
            return None
        refs = _Refs(session, create_taxonomy=ctx.options.create_missing_taxonomy, actor=ctx.actor)
        for item in sorted(items, key=_lock_order):
            await _process_item(session, ctx, refs, item)
        return int(items[-1].record_index)


async def _run_batches(
    session_factory: async_sessionmaker[AsyncSession],
    ctx: _JobContext,
    token: uuid.UUID,
    settings: RunSettings,
    clock: Callable[[], float],
) -> RunOutcome:
    started = clock()
    last_index = -1
    while True:
        if clock() - started > settings.time_budget_seconds:
            await _release(session_factory, ctx.job_id, token)
            return "partial"
        try:
            processed = await _run_one_batch(session_factory, ctx, token, settings, last_index)
        except _LeaseLostError:
            log.warning("questions.import_lease_lost", job_id=str(ctx.job_id))
            return "lost_lease"
        if processed is None:
            return "completed"
        last_index = processed


async def stale_job_ids(
    session_factory: async_sessionmaker[AsyncSession], limit: int = 50
) -> list[uuid.UUID]:
    """Unfinished jobs nobody is working on: never started (lost message) or lease expired."""
    async with session_factory() as session:
        rows = await session.scalars(
            select(QuestionImportJob.id)
            .where(
                QuestionImportJob.status.in_([ImportStatus.PENDING, ImportStatus.PROCESSING]),
                or_(
                    and_(
                        QuestionImportJob.status == ImportStatus.PENDING,
                        QuestionImportJob.created_at < func.now() - timedelta(minutes=2),
                    ),
                    and_(
                        QuestionImportJob.status == ImportStatus.PROCESSING,
                        or_(
                            QuestionImportJob.locked_until.is_(None),
                            QuestionImportJob.locked_until < func.now(),
                        ),
                    ),
                ),
            )
            .order_by(QuestionImportJob.id)
            .limit(limit)
        )
        return list(rows)
