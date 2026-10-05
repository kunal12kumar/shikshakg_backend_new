"""Staff curation around the question bank (Phase 2b): shared PYQ pools, printed-source aliases
for PDF extraction, and question images. Every write is audited in its transaction."""

import io
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.db.errors import UNIQUE_VIOLATION, violation
from app.modules.assessments.content_cache import AttemptContentCache
from app.modules.catalog.models import Exam, ExamStage, Subject
from app.modules.catalog.service import resolve_exam_stage
from app.modules.questions.models import (
    ExamSourceAlias,
    MediaPlacement,
    PyqPool,
    PyqPoolExam,
    PyqPoolSubject,
    Question,
    QuestionMedia,
)
from app.modules.questions.schemas import (
    AliasCreateIn,
    AliasOut,
    MediaAdminOut,
    PoolCreateIn,
    PoolExamsIn,
    PoolOut,
    PoolSubjectsIn,
    PoolUpdateIn,
    RefOut,
)
from app.platform.audit import record_admin_action
from app.platform.storage import ObjectStorage

_IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
_MAX_PIXELS = 40_000_000  # refuse decompression bombs before decoding


class CurationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: ObjectStorage,
        media_url: Callable[[str], str],
        content_cache: AttemptContentCache | None = None,
    ) -> None:
        self._sessions = session_factory
        self._storage = storage
        self._media_url = media_url
        self._content_cache = content_cache

    async def _write[T](
        self, work: Callable[[AsyncSession], Awaitable[T]], duplicate: str = "That already exists."
    ) -> T:
        try:
            async with self._sessions() as session, session.begin():
                return await work(session)
        except IntegrityError as exc:
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(duplicate, code="duplicate") from exc
            raise

    async def _retire_cached_content(self) -> None:
        if self._content_cache is not None:
            await self._content_cache.invalidate_all()

    # ── pools ────────────────────────────────────────────────────────────────────────────────

    @staticmethod
    async def _pool(session: AsyncSession, slug: str) -> PyqPool:
        pool = await session.scalar(select(PyqPool).where(PyqPool.slug == slug))
        if pool is None:
            raise NotFoundError("Pool not found.", code="pool_not_found")
        return pool

    @staticmethod
    async def _pool_out(session: AsyncSession, pool: PyqPool) -> PoolOut:
        exams = (
            await session.execute(
                select(Exam.slug, Exam.name)
                .join(PyqPoolExam, PyqPoolExam.exam_id == Exam.id)
                .where(PyqPoolExam.pool_id == pool.id)
                .order_by(Exam.name)
            )
        ).all()
        subjects = (
            await session.execute(
                select(Subject.slug, Subject.name)
                .join(PyqPoolSubject, PyqPoolSubject.subject_id == Subject.id)
                .where(PyqPoolSubject.pool_id == pool.id)
                .order_by(Subject.name)
            )
        ).all()
        return PoolOut(
            slug=pool.slug,
            name=pool.name,
            description=pool.description,
            is_active=pool.is_active,
            exams=[RefOut(slug=e.slug, name=e.name) for e in exams],
            subjects=[RefOut(slug=s.slug, name=s.name) for s in subjects],
        )

    async def list_pools(self) -> list[PoolOut]:
        async with self._sessions() as session:
            pools = (await session.scalars(select(PyqPool).order_by(PyqPool.name))).all()
            return [await self._pool_out(session, pool) for pool in pools]

    async def create_pool(self, actor: uuid.UUID, data: PoolCreateIn) -> PoolOut:
        async def work(session: AsyncSession) -> PoolOut:
            pool = PyqPool(id=uuid7(), **data.model_dump())
            session.add(pool)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.pool_created",
                entity_type="pyq_pool",
                entity_id=pool.id,
                after=data.model_dump(),
            )
            await session.refresh(pool)
            return await self._pool_out(session, pool)

        return await self._write(work, "A pool with this slug already exists.")

    async def update_pool(self, actor: uuid.UUID, slug: str, data: PoolUpdateIn) -> PoolOut:
        changes = data.model_dump(exclude_unset=True)
        if not changes:
            raise BadRequestError("Nothing to change.", code="empty_update")

        async def work(session: AsyncSession) -> PoolOut:
            pool = await self._pool(session, slug)
            for key, value in changes.items():
                setattr(pool, key, value)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.pool_updated",
                entity_type="pyq_pool",
                entity_id=pool.id,
                after=changes,
            )
            await session.refresh(pool)
            return await self._pool_out(session, pool)

        return await self._write(work)

    async def set_pool_exams(self, actor: uuid.UUID, slug: str, data: PoolExamsIn) -> PoolOut:
        slugs = sorted(set(data.exam_slugs))

        async def work(session: AsyncSession) -> PoolOut:
            pool = await self._pool(session, slug)
            ids = dict(
                (
                    await session.execute(select(Exam.slug, Exam.id).where(Exam.slug.in_(slugs)))
                ).all()
            )
            missing = [s for s in slugs if s not in ids]
            if missing:
                raise NotFoundError(
                    "Some exams don't exist.", code="exam_not_found", details={"exams": missing}
                )
            await session.execute(delete(PyqPoolExam).where(PyqPoolExam.pool_id == pool.id))
            session.add_all(PyqPoolExam(pool_id=pool.id, exam_id=ids[s]) for s in slugs)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.pool_exams_set",
                entity_type="pyq_pool",
                entity_id=pool.id,
                after={"exams": slugs},
            )
            return await self._pool_out(session, pool)

        return await self._write(work)

    async def set_pool_subjects(self, actor: uuid.UUID, slug: str, data: PoolSubjectsIn) -> PoolOut:
        slugs = sorted(set(data.subject_slugs))

        async def work(session: AsyncSession) -> PoolOut:
            pool = await self._pool(session, slug)
            ids = dict(
                (
                    await session.execute(
                        select(Subject.slug, Subject.id).where(Subject.slug.in_(slugs))
                    )
                ).all()
            )
            missing = [s for s in slugs if s not in ids]
            if missing:
                raise NotFoundError(
                    "Some subjects don't exist.",
                    code="subject_not_found",
                    details={"subjects": missing},
                )
            await session.execute(delete(PyqPoolSubject).where(PyqPoolSubject.pool_id == pool.id))
            session.add_all(PyqPoolSubject(pool_id=pool.id, subject_id=ids[s]) for s in slugs)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.pool_subjects_set",
                entity_type="pyq_pool",
                entity_id=pool.id,
                after={"subjects": slugs},
            )
            return await self._pool_out(session, pool)

        return await self._write(work)

    # ── source aliases ───────────────────────────────────────────────────────────────────────

    async def list_aliases(self) -> list[AliasOut]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(
                        ExamSourceAlias,
                        Exam.slug.label("exam_slug"),
                        ExamStage.slug.label("stage_slug"),
                    )
                    .join(Exam, Exam.id == ExamSourceAlias.exam_id)
                    .outerjoin(ExamStage, ExamStage.id == ExamSourceAlias.exam_stage_id)
                    .order_by(ExamSourceAlias.alias)
                )
            ).all()
        return [
            AliasOut(
                id=r.ExamSourceAlias.id,
                alias=r.ExamSourceAlias.alias,
                exam_slug=r.exam_slug,
                stage_slug=r.stage_slug,
            )
            for r in rows
        ]

    async def create_alias(self, actor: uuid.UUID, data: AliasCreateIn) -> AliasOut:
        async def work(session: AsyncSession) -> AliasOut:
            exam, stage = await resolve_exam_stage(session, data.exam_slug, data.stage_slug)
            alias = ExamSourceAlias(
                id=uuid7(),
                alias=data.alias,
                exam_id=exam.id,
                exam_stage_id=stage.id if stage else None,
            )
            session.add(alias)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.source_alias_created",
                entity_type="exam_source_alias",
                entity_id=alias.id,
                after=data.model_dump(),
            )
            return AliasOut(
                id=alias.id,
                alias=alias.alias,
                exam_slug=exam.slug,
                stage_slug=stage.slug if stage else None,
            )

        return await self._write(work, "This alias already exists.")

    async def delete_alias(self, actor: uuid.UUID, alias_id: uuid.UUID) -> None:
        async def work(session: AsyncSession) -> None:
            alias = await session.get(ExamSourceAlias, alias_id)
            if alias is None:
                raise NotFoundError("Alias not found.", code="alias_not_found")
            await session.delete(alias)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.source_alias_deleted",
                entity_type="exam_source_alias",
                entity_id=alias_id,
                before={"alias": alias.alias},
            )

        await self._write(work)

    # ── media ────────────────────────────────────────────────────────────────────────────────

    def _media_out(self, m: QuestionMedia) -> MediaAdminOut:
        return MediaAdminOut(
            id=m.id,
            placement=m.placement,
            media_type=m.media_type,
            width=m.width,
            height=m.height,
            alt_text=m.alt_text,
            position=m.position,
            url=self._media_url(m.storage_key),
        )

    @staticmethod
    def inspect_image(data: bytes) -> tuple[str, str, int, int]:
        """(media type, extension, width, height) of a real image, or 400."""
        try:
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                if width * height > _MAX_PIXELS:
                    raise BadRequestError("The image is too large.", code="image_too_large")
                image.verify()
                kind = image.format or ""
        except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
            raise BadRequestError("That isn't a supported image.", code="invalid_image") from exc
        if kind not in _IMAGE_TYPES:
            raise BadRequestError("Use PNG, JPEG, WebP or GIF.", code="invalid_image")
        return _IMAGE_TYPES[kind], kind.lower().replace("jpeg", "jpg"), width, height

    async def list_media(self, question_id: uuid.UUID) -> list[MediaAdminOut]:
        async with self._sessions() as session:
            rows = await session.scalars(
                select(QuestionMedia)
                .where(QuestionMedia.question_id == question_id)
                .order_by(QuestionMedia.position, QuestionMedia.id)
            )
            return [self._media_out(m) for m in rows]

    async def add_media(
        self,
        actor: uuid.UUID,
        question_id: uuid.UUID,
        data: bytes,
        *,
        placement: MediaPlacement,
        alt_text: str | None,
        position: int,
    ) -> MediaAdminOut:
        media_type, extension, width, height = self.inspect_image(data)
        media_id = uuid7()
        key = f"questions/{question_id}/{media_id}.{extension}"

        async def work(session: AsyncSession) -> MediaAdminOut:
            if await session.get(Question, question_id) is None:
                raise NotFoundError("Question not found.", code="question_not_found")
            media = QuestionMedia(
                id=media_id,
                question_id=question_id,
                storage_key=key,
                media_type=media_type,
                placement=placement.value,
                position=position,
                alt_text=alt_text,
                width=width,
                height=height,
            )
            session.add(media)
            await session.flush()
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.media_added",
                entity_type="question",
                entity_id=question_id,
                after={"media_id": str(media_id), "placement": placement.value},
            )
            return self._media_out(media)

        await self._storage.put(key, data)  # stored first: an orphan file is harmless
        result = await self._write(work)
        await self._retire_cached_content()
        return result

    async def delete_media(
        self, actor: uuid.UUID, question_id: uuid.UUID, media_id: uuid.UUID
    ) -> None:
        key: dict[str, Any] = {}

        async def work(session: AsyncSession) -> None:
            media = await session.get(QuestionMedia, media_id)
            if media is None or media.question_id != question_id:
                raise NotFoundError("Image not found.", code="media_not_found")
            key["value"] = media.storage_key
            await session.delete(media)
            await record_admin_action(
                session,
                actor_user_id=actor,
                action="questions.media_deleted",
                entity_type="question",
                entity_id=question_id,
                before={"media_id": str(media_id)},
            )

        await self._write(work)
        await self._retire_cached_content()  # before the file goes
        await self._storage.delete(key["value"])
