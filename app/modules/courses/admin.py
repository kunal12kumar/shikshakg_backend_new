"""Staff tools for courses: structure, ordering, topic tagging, video and resource uploads.
Every write is audited in its own transaction (plan §9).

Sections, chapters and lectures are appended at the end and reordered by sending the complete new
order; the deferred uniqueness on `position` lets one transaction rewrite them all.
"""

import re
import uuid
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.core.time import utcnow
from app.db.errors import FOREIGN_KEY_VIOLATION, UNIQUE_VIOLATION, violation
from app.modules.catalog.models import Exam, Subject
from app.modules.courses.models import (
    Chapter,
    ContentStatus,
    Course,
    CourseSection,
    Bookmark,
    Lecture,
    LectureNote,
    LectureProgress,
    LectureResource,
    LectureTopic,
    ResourceKind,
    VideoAsset,
    VideoStatus,
)
from app.modules.courses.schemas import (
    ChapterCreateIn,
    CourseAdminOut,
    CourseCreateIn,
    CourseUpdateIn,
    LectureAdminOut,
    LectureCreateIn,
    LectureTopicsIn,
    LectureUpdateIn,
    ReorderIn,
    ResourceLinkIn,
    ResourceOut,
    SectionCreateIn,
    TitleUpdateIn,
)
from app.modules.courses.service import _lecture_out, _resources, _topic_refs, build_outline
from app.platform.audit import record_admin_action
from app.platform.storage import LocalObjectStorage

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class CourseAdminService:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], storage: LocalObjectStorage
    ) -> None:
        self._sessions = session_factory
        self._storage = storage

    # ── courses ──────────────────────────────────────────────────────────────────────────────

    async def create_course(self, actor: uuid.UUID, data: CourseCreateIn) -> CourseAdminOut:
        try:
            async with self._sessions() as session, session.begin():
                exam = await session.scalar(select(Exam).where(Exam.slug == data.exam_slug))
                if exam is None:
                    raise NotFoundError("Exam not found.", code="exam_not_found")
                course = Course(
                    id=uuid7(),
                    exam_id=exam.id,
                    slug=data.slug,
                    title=data.title,
                    description=data.description,
                    language=data.language,
                    created_by=actor,
                )
                session.add(course)
                await session.flush()
                await _audit(
                    session, actor, "course_created", "course", course.id, after={"slug": data.slug}
                )
                return await _admin_course(session, course.id)
        except IntegrityError as exc:
            if violation(exc).sqlstate == UNIQUE_VIOLATION:
                raise ConflictError(
                    "A course with this slug already exists.", code="course_slug_taken"
                ) from exc
            raise

    async def update_course(
        self, actor: uuid.UUID, course_id: uuid.UUID, data: CourseUpdateIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            course = await _course(session, course_id, lock=True)
            changes = data.model_dump(exclude_unset=True, exclude_none=True)
            before = {k: str(getattr(course, k)) for k in changes}
            if changes.get("status") == ContentStatus.PUBLISHED and course.status != "published":
                published = await session.scalar(
                    select(func.count()).where(
                        Lecture.course_id == course.id, Lecture.status == ContentStatus.PUBLISHED
                    )
                )
                if not published:
                    raise ConflictError(
                        "Publish at least one lecture before publishing the course.",
                        code="course_has_no_lectures",
                    )
                course.published_at = utcnow()
            for key, value in changes.items():
                setattr(course, key, value)
            await session.flush()
            await _audit(
                session,
                actor,
                "course_updated",
                "course",
                course.id,
                before=before,
                after={k: str(v) for k, v in changes.items()},
            )
            return await _admin_course(session, course.id)

    async def list_courses(
        self, page: PageParams, *, exam_slug: str | None, status: str | None
    ) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = select(Course).order_by(Course.id.desc()).limit(page.limit + 1)
        if status is not None:
            query = query.where(Course.status == status)
        if after is not None:
            query = query.where(Course.id < after)
        async with self._sessions() as session:
            if exam_slug is not None:
                exam = await session.scalar(select(Exam).where(Exam.slug == exam_slug))
                if exam is None:
                    raise NotFoundError("Exam not found.", code="exam_not_found")
                query = query.where(Course.exam_id == exam.id)
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda c: (c.id,)
            )
            out = [(await _admin_course(session, c.id)).model_dump(mode="json") for c in items]
        return {"items": out, "next_cursor": next_cursor, "has_more": has_more}

    async def get_course(self, course_id: uuid.UUID) -> CourseAdminOut:
        async with self._sessions() as session:
            return await _admin_course(session, course_id)

    # ── structure ────────────────────────────────────────────────────────────────────────────

    async def add_section(
        self, actor: uuid.UUID, course_id: uuid.UUID, data: SectionCreateIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            course = await _course(session, course_id, lock=True)
            if data.subject_id is not None and await session.get(Subject, data.subject_id) is None:
                raise BadRequestError("Unknown subject.", code="unknown_subject")
            position = await _next_position(
                session, CourseSection.position, CourseSection.course_id == course.id
            )
            section = CourseSection(
                id=uuid7(),
                course_id=course.id,
                subject_id=data.subject_id,
                title=data.title,
                position=position,
            )
            session.add(section)
            await session.flush()
            await _audit(
                session,
                actor,
                "section_added",
                "course",
                course.id,
                after={"section": str(section.id)},
            )
            return await _admin_course(session, course.id)

    async def rename_section(
        self, actor: uuid.UUID, section_id: uuid.UUID, data: TitleUpdateIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            section = await _section(session, section_id)
            section.title = data.title
            await session.flush()
            await _audit(
                session,
                actor,
                "section_renamed",
                "course",
                section.course_id,
                after={"title": data.title},
            )
            return await _admin_course(session, section.course_id)

    async def delete_section(self, actor: uuid.UUID, section_id: uuid.UUID) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            section = await _section(session, section_id)
            course_id = section.course_id
            await _course(session, course_id, lock=True)
            if await session.scalar(select(func.count()).where(Chapter.section_id == section.id)):
                raise ConflictError(
                    "Remove the section's chapters first.", code="section_not_empty"
                )
            await session.delete(section)
            await session.flush()
            await _audit(
                session,
                actor,
                "section_deleted",
                "course",
                course_id,
                after={"section": str(section_id)},
            )
            return await _admin_course(session, course_id)

    async def reorder_sections(
        self, actor: uuid.UUID, course_id: uuid.UUID, data: ReorderIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            await _course(session, course_id, lock=True)
            await _reorder(
                session, CourseSection, CourseSection.course_id == course_id, data.ordered_ids
            )
            await _audit(session, actor, "sections_reordered", "course", course_id)
            return await _admin_course(session, course_id)

    async def add_chapter(
        self, actor: uuid.UUID, section_id: uuid.UUID, data: ChapterCreateIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            section = await _section(session, section_id)
            await _course(session, section.course_id, lock=True)
            position = await _next_position(
                session, Chapter.position, Chapter.section_id == section.id
            )
            session.add(
                Chapter(id=uuid7(), section_id=section.id, title=data.title, position=position)
            )
            await session.flush()
            await _audit(
                session,
                actor,
                "chapter_added",
                "course",
                section.course_id,
                after={"title": data.title},
            )
            return await _admin_course(session, section.course_id)

    async def rename_chapter(
        self, actor: uuid.UUID, chapter_id: uuid.UUID, data: TitleUpdateIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            chapter, course_id = await _chapter(session, chapter_id)
            chapter.title = data.title
            await session.flush()
            await _audit(
                session, actor, "chapter_renamed", "course", course_id, after={"title": data.title}
            )
            return await _admin_course(session, course_id)

    async def delete_chapter(self, actor: uuid.UUID, chapter_id: uuid.UUID) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            chapter, course_id = await _chapter(session, chapter_id)
            await _course(session, course_id, lock=True)
            if await session.scalar(select(func.count()).where(Lecture.chapter_id == chapter.id)):
                raise ConflictError(
                    "Remove the chapter's lectures first.", code="chapter_not_empty"
                )
            await session.delete(chapter)
            await session.flush()
            await _audit(
                session,
                actor,
                "chapter_deleted",
                "course",
                course_id,
                after={"chapter": str(chapter_id)},
            )
            return await _admin_course(session, course_id)

    async def reorder_chapters(
        self, actor: uuid.UUID, section_id: uuid.UUID, data: ReorderIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            section = await _section(session, section_id)
            await _course(session, section.course_id, lock=True)
            await _reorder(session, Chapter, Chapter.section_id == section_id, data.ordered_ids)
            await _audit(session, actor, "chapters_reordered", "course", section.course_id)
            return await _admin_course(session, section.course_id)

    # ── lectures ─────────────────────────────────────────────────────────────────────────────

    async def add_lecture(
        self, actor: uuid.UUID, chapter_id: uuid.UUID, data: LectureCreateIn
    ) -> LectureAdminOut:
        async with self._sessions() as session, session.begin():
            chapter, course_id = await _chapter(session, chapter_id)
            course = await _course(session, course_id, lock=True)
            position = await _next_position(
                session, Lecture.position, Lecture.chapter_id == chapter.id
            )
            lecture = Lecture(
                id=uuid7(),
                chapter_id=chapter.id,
                course_id=course.id,
                exam_id=course.exam_id,
                title=data.title,
                description=data.description,
                position=position,
                is_free_preview=data.is_free_preview,
            )
            session.add(lecture)
            await session.flush()
            await _audit(
                session, actor, "lecture_added", "lecture", lecture.id, after={"title": data.title}
            )
            return await _admin_lecture(session, lecture)

    async def update_lecture(
        self, actor: uuid.UUID, lecture_id: uuid.UUID, data: LectureUpdateIn
    ) -> LectureAdminOut:
        async with self._sessions() as session, session.begin():
            lecture = await _lecture(session, lecture_id, lock=True)
            changes = data.model_dump(exclude_unset=True, exclude_none=True)
            if changes.get("status") == ContentStatus.PUBLISHED:
                asset = (
                    await session.get(VideoAsset, lecture.video_asset_id)
                    if lecture.video_asset_id
                    else None
                )
                if asset is None or asset.status != VideoStatus.READY:
                    raise ConflictError(
                        "Upload the lecture's video before publishing it.",
                        code="lecture_needs_video",
                    )
            before = {k: str(getattr(lecture, k)) for k in changes}
            for key, value in changes.items():
                setattr(lecture, key, value)
            await session.flush()
            await _audit(
                session,
                actor,
                "lecture_updated",
                "lecture",
                lecture.id,
                before=before,
                after={k: str(v) for k, v in changes.items()},
            )
            return await _admin_lecture(session, lecture)

    async def get_lecture(self, lecture_id: uuid.UUID) -> LectureAdminOut:
        async with self._sessions() as session:
            return await _admin_lecture(session, await _lecture(session, lecture_id))

    async def delete_lecture(self, actor: uuid.UUID, lecture_id: uuid.UUID) -> CourseAdminOut:
        """Remove a draft or archived lecture that no student has touched.

        A published lecture is refused (unpublish it first: a published course must keep a
        published lecture). Progress, notes and bookmarks belong to students, so a lecture that
        has any is archived instead of deleted. The video and files are removed from storage
        after the database commit."""
        async with self._sessions() as session, session.begin():
            lecture = await _lecture(session, lecture_id, lock=True)
            await _course(session, lecture.course_id, lock=True)
            if lecture.status == ContentStatus.PUBLISHED:
                raise ConflictError(
                    "Move the lecture back to draft or archive it before deleting it.",
                    code="lecture_published",
                )
            counts = {
                "progress": await session.scalar(
                    select(func.count()).where(LectureProgress.lecture_id == lecture.id)
                ),
                "notes": await session.scalar(
                    select(func.count()).where(LectureNote.lecture_id == lecture.id)
                ),
                "bookmarks": await session.scalar(
                    select(func.count()).where(Bookmark.lecture_id == lecture.id)
                ),
            }
            if any(counts.values()):
                raise ConflictError(
                    "Students have progress, notes or bookmarks on this lecture. Archive it instead.",
                    code="lecture_has_student_data",
                    details=counts,
                )
            keys = list(
                await session.scalars(
                    select(LectureResource.storage_key).where(
                        LectureResource.lecture_id == lecture.id,
                        LectureResource.storage_key.is_not(None),
                    )
                )
            )
            asset = (
                await session.get(VideoAsset, lecture.video_asset_id)
                if lecture.video_asset_id
                else None
            )
            course_id, title = lecture.course_id, lecture.title
            await session.delete(lecture)  # topics and resources go with it (ON DELETE CASCADE)
            await session.flush()
            if asset is not None:
                keys.append(asset.storage_key)
                await session.delete(asset)
                await session.flush()
            await _audit(
                session,
                actor,
                "lecture_deleted",
                "lecture",
                lecture_id,
                before={"title": title, "status": str(lecture.status)},
            )
            out = await _admin_course(session, course_id)
        for key in keys:
            await self._storage.delete(key)
        return out

    async def reorder_lectures(
        self, actor: uuid.UUID, chapter_id: uuid.UUID, data: ReorderIn
    ) -> CourseAdminOut:
        async with self._sessions() as session, session.begin():
            chapter, course_id = await _chapter(session, chapter_id)
            await _course(session, course_id, lock=True)
            await _reorder(session, Lecture, Lecture.chapter_id == chapter.id, data.ordered_ids)
            await _audit(session, actor, "lectures_reordered", "course", course_id)
            return await _admin_course(session, course_id)

    async def set_topics(
        self, actor: uuid.UUID, lecture_id: uuid.UUID, data: LectureTopicsIn
    ) -> LectureAdminOut:
        """Replace the lecture's topic tags (what links it to PYQs and practice)."""
        try:
            async with self._sessions() as session, session.begin():
                lecture = await _lecture(session, lecture_id, lock=True)
                unique = {t.topic_id: t for t in data.topics}
                await session.execute(
                    delete(LectureTopic).where(LectureTopic.lecture_id == lecture.id)
                )
                session.add_all(
                    LectureTopic(
                        lecture_id=lecture.id, topic_id=t.topic_id, subtopic_id=t.subtopic_id
                    )
                    for t in unique.values()
                )
                await session.flush()
                await _audit(
                    session,
                    actor,
                    "lecture_topics_set",
                    "lecture",
                    lecture.id,
                    after={"topics": [str(t) for t in unique]},
                )
                return await _admin_lecture(session, lecture)
        except IntegrityError as exc:
            if violation(exc).sqlstate == FOREIGN_KEY_VIOLATION:
                raise BadRequestError(
                    "Unknown topic, or a subtopic that doesn't belong to its topic.",
                    code="unknown_topic",
                ) from exc
            raise

    # ── uploads ──────────────────────────────────────────────────────────────────────────────

    async def upload_video(
        self, actor: uuid.UUID, lecture_id: uuid.UUID, body: bytes, duration_seconds: int
    ) -> LectureAdminOut:
        """Store an MP4 and attach it. (Direct-to-S3 presigned uploads and HLS transcoding come
        with the AWS staging environment; on local storage the MP4 itself is what plays.)"""
        async with self._sessions() as session:
            await _lecture(session, lecture_id)
        key = f"lectures/{lecture_id}/video/{uuid.uuid4().hex}.mp4"
        await self._storage.put(key, body)
        async with self._sessions() as session, session.begin():
            lecture = await _lecture(session, lecture_id, lock=True)
            asset = VideoAsset(
                id=uuid7(),
                storage_key=key,
                status=VideoStatus.READY,
                duration_seconds=duration_seconds,
                size_bytes=len(body),
                created_by=actor,
            )
            session.add(asset)
            await session.flush()
            lecture.video_asset_id = asset.id
            lecture.duration_seconds = duration_seconds
            await session.flush()
            await _audit(
                session,
                actor,
                "lecture_video_uploaded",
                "lecture",
                lecture.id,
                after={"asset": str(asset.id), "bytes": len(body)},
            )
            return await _admin_lecture(session, lecture)

    async def add_resource_file(
        self,
        actor: uuid.UUID,
        lecture_id: uuid.UUID,
        *,
        kind: ResourceKind,
        title: str,
        file_name: str,
        content_type: str,
        body: bytes,
    ) -> LectureAdminOut:
        async with self._sessions() as session:
            await _lecture(session, lecture_id)
        safe = _SAFE_NAME.sub("_", file_name)[-100:] or "file"
        key = f"lectures/{lecture_id}/resources/{uuid.uuid4().hex}-{safe}"
        await self._storage.put(key, body)
        async with self._sessions() as session, session.begin():
            lecture = await _lecture(session, lecture_id, lock=True)
            session.add(
                LectureResource(
                    id=uuid7(),
                    lecture_id=lecture.id,
                    kind=kind,
                    title=title,
                    storage_key=key,
                    file_name=safe,
                    content_type=content_type,
                    size_bytes=len(body),
                )
            )
            await session.flush()
            await _audit(
                session,
                actor,
                "lecture_resource_added",
                "lecture",
                lecture.id,
                after={"title": title},
            )
            return await _admin_lecture(session, lecture)

    async def add_resource_link(
        self, actor: uuid.UUID, lecture_id: uuid.UUID, data: ResourceLinkIn
    ) -> LectureAdminOut:
        async with self._sessions() as session, session.begin():
            lecture = await _lecture(session, lecture_id, lock=True)
            session.add(
                LectureResource(
                    id=uuid7(),
                    lecture_id=lecture.id,
                    kind=ResourceKind.LINK,
                    title=data.title,
                    url=data.url,
                )
            )
            await session.flush()
            await _audit(
                session, actor, "lecture_link_added", "lecture", lecture.id, after={"url": data.url}
            )
            return await _admin_lecture(session, lecture)

    async def delete_resource(
        self, actor: uuid.UUID, lecture_id: uuid.UUID, resource_id: uuid.UUID
    ) -> LectureAdminOut:
        async with self._sessions() as session, session.begin():
            lecture = await _lecture(session, lecture_id, lock=True)
            resource = await session.scalar(
                select(LectureResource).where(
                    LectureResource.id == resource_id, LectureResource.lecture_id == lecture.id
                )
            )
            if resource is None:
                raise NotFoundError("Resource not found.", code="resource_not_found")
            key = resource.storage_key
            await session.delete(resource)
            await session.flush()
            await _audit(
                session,
                actor,
                "lecture_resource_deleted",
                "lecture",
                lecture.id,
                after={"resource": str(resource_id)},
            )
            out = await _admin_lecture(session, lecture)
        if key:
            await self._storage.delete(key)
        return out


# ── helpers ──────────────────────────────────────────────────────────────────────────────────


async def _audit(
    session: AsyncSession,
    actor: uuid.UUID,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    await record_admin_action(
        session,
        actor_user_id=actor,
        action=f"courses.{action}",
        entity_type=entity_type,
        entity_id=entity_id,
        before=before,
        after=after,
    )


async def _course(session: AsyncSession, course_id: uuid.UUID, *, lock: bool = False) -> Course:
    query = select(Course).where(Course.id == course_id)
    if lock:
        query = query.with_for_update()
    course = await session.scalar(query)
    if course is None:
        raise NotFoundError("Course not found.", code="course_not_found")
    return course


async def _section(session: AsyncSession, section_id: uuid.UUID) -> CourseSection:
    section = await session.get(CourseSection, section_id)
    if section is None:
        raise NotFoundError("Section not found.", code="section_not_found")
    return section


async def _chapter(session: AsyncSession, chapter_id: uuid.UUID) -> tuple[Chapter, uuid.UUID]:
    chapter = await session.get(Chapter, chapter_id)
    if chapter is None:
        raise NotFoundError("Chapter not found.", code="chapter_not_found")
    section = await session.get_one(CourseSection, chapter.section_id)
    return chapter, section.course_id


async def _lecture(session: AsyncSession, lecture_id: uuid.UUID, *, lock: bool = False) -> Lecture:
    query = select(Lecture).where(Lecture.id == lecture_id)
    if lock:
        query = query.with_for_update()
    lecture = await session.scalar(query)
    if lecture is None:
        raise NotFoundError("Lecture not found.", code="lecture_not_found")
    return lecture


async def _next_position(session: AsyncSession, column: Any, where: Any) -> int:
    return (
        int(await session.scalar(select(func.coalesce(func.max(column), 0)).where(where)) or 0) + 1
    )


async def _reorder(
    session: AsyncSession, model: Any, scope: Any, ordered_ids: list[uuid.UUID]
) -> None:
    """Assign positions 1..n in the given order. The order must name exactly the current
    children; the deferred uniqueness is checked at commit, so the intermediate states are fine."""
    current: set[uuid.UUID] = set(await session.scalars(select(model.id).where(scope)))
    if len(ordered_ids) != len(set(ordered_ids)) or set(ordered_ids) != current:
        raise BadRequestError(
            "Send every item exactly once to reorder.",
            code="reorder_mismatch",
            details={"expected": len(current), "received": len(ordered_ids)},
        )
    for position, item_id in enumerate(ordered_ids, start=1):
        await session.execute(update(model).where(model.id == item_id).values(position=position))


async def _admin_course(session: AsyncSession, course_id: uuid.UUID) -> CourseAdminOut:
    outline = await build_outline(session, course_id, include_drafts=True)
    course = await session.get_one(Course, course_id)
    return CourseAdminOut(
        **outline.model_dump(), status=course.status, published_at=course.published_at
    )


async def _admin_lecture(session: AsyncSession, lecture: Lecture) -> LectureAdminOut:
    topics = await _topic_refs(session, [lecture.id])
    resources = await _resources(session, [lecture.id])
    asset = (
        await session.get(VideoAsset, lecture.video_asset_id) if lecture.video_asset_id else None
    )
    base = _lecture_out(lecture, topics.get(lecture.id, []), resources.get(lecture.id, []))
    return LectureAdminOut(
        **base.model_dump(),
        chapter_id=lecture.chapter_id,
        status=lecture.status,
        position=lecture.position,
        video_status=asset.status if asset else None,
    )


__all__ = ["CourseAdminService", "ResourceOut"]
