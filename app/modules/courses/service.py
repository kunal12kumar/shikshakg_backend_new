"""The learner-facing course service: outlines, playback and download links, throttled progress,
bookmarks, notes and "related" links into PYQs and tests (plan §8 #15, §9, §10).

Access is decided in one place, `_lecture_for`: the lecture and its course must be published (staff
may see drafts), then it is free preview, staff, or an active COURSE_ACCESS entitlement for the
lecture's exam (403 with a purchase hint). Playback and download URLs are issued only after that
check and expire quickly; outlines never contain them.
"""

import uuid
from collections import defaultdict
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, NotFoundError, PermissionDeniedError
from app.core.ids import uuid7
from app.core.pagination import PageParams, build_page, decode_cursor
from app.modules.assessments.models import Test, TestStatus
from app.modules.assessments.service import test_summary
from app.modules.catalog.models import Exam, Subject, Topic
from app.modules.commerce.access import has_active_entitlement
from app.modules.commerce.models import EntitlementType
from app.modules.courses.models import (
    Bookmark,
    Chapter,
    ContentStatus,
    Course,
    CourseEnrollment,
    CourseSection,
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
    BookmarkIn,
    BookmarkOut,
    CourseOut,
    CourseProgressOut,
    CourseSummaryOut,
    DownloadOut,
    LectureOut,
    LectureProgressOut,
    NoteIn,
    NoteOut,
    NoteUpdateIn,
    OutlineChapterOut,
    OutlineLectureOut,
    OutlineSectionOut,
    PlaybackOut,
    ProgressIn,
    ProgressOut,
    RelatedOut,
    RelatedTopicOut,
    ResourceOut,
    TopicRefOut,
)
from app.modules.identity.models import Role, User
from app.modules.questions.models import Question, QuestionStatus, SourceType
from app.platform.outbox import publish_event

_STAFF = {Role.ADMIN.value, Role.CONTENT_EDITOR.value}
_PCT = Decimal("0.01")


def _is_staff(user: User) -> bool:
    return user.role in _STAFF


LECTURE_COMPLETED_EVENT = "courses.lecture_completed"


class CourseService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        sign_url: Callable[[str, int], str],
        playback_ttl_seconds: int,
        download_ttl_seconds: int,
        complete_threshold_pct: int,
    ) -> None:
        self._sessions = session_factory
        self._sign = sign_url  # (storage key, ttl seconds) -> URL
        self._playback_ttl = playback_ttl_seconds
        self._download_ttl = download_ttl_seconds
        self._threshold = Decimal(complete_threshold_pct) / 100

    # ── public outline ───────────────────────────────────────────────────────────────────────

    async def list_courses(self, exam_slug: str) -> list[CourseSummaryOut]:
        async with self._sessions() as session:
            exam = await _exam(session, exam_slug)
            courses = (
                await session.scalars(
                    select(Course)
                    .where(Course.exam_id == exam.id, Course.status == ContentStatus.PUBLISHED)
                    .order_by(Course.id)
                )
            ).all()
            totals = await _course_totals(session, [c.id for c in courses])
        return [_summary(c, exam.slug, totals.get(c.id, (0, 0))) for c in courses]

    async def get_course(self, course_id: uuid.UUID, *, include_drafts: bool = False) -> CourseOut:
        async with self._sessions() as session:
            return await build_outline(session, course_id, include_drafts=include_drafts)

    # ── lectures ─────────────────────────────────────────────────────────────────────────────

    async def get_lecture(self, user: User, lecture_id: uuid.UUID) -> LectureOut:
        async with self._sessions() as session:
            lecture, _ = await self._lecture_for(session, user, lecture_id)
            topics = await _topic_refs(session, [lecture.id])
            resources = await _resources(session, [lecture.id])
        return _lecture_out(lecture, topics.get(lecture.id, []), resources.get(lecture.id, []))

    async def playback(self, user: User, lecture_id: uuid.UUID) -> PlaybackOut:
        async with self._sessions() as session, session.begin():
            lecture, _ = await self._lecture_for(session, user, lecture_id)
            asset = (
                await session.get(VideoAsset, lecture.video_asset_id)
                if lecture.video_asset_id
                else None
            )
            if asset is None or asset.status != VideoStatus.READY:
                raise ConflictError("This lecture's video isn't ready.", code="video_not_ready")
            # First open creates the enrollment; later opens just move "continue where you left".
            await session.execute(
                insert(CourseEnrollment)
                .values(user_id=user.id, course_id=lecture.course_id, last_lecture_id=lecture.id)
                .on_conflict_do_update(
                    index_elements=[CourseEnrollment.user_id, CourseEnrollment.course_id],
                    set_={"last_lecture_id": lecture.id, "updated_at": func.now()},
                )
            )
            progress = await session.get(LectureProgress, (user.id, lecture.id))
            return PlaybackOut(
                lecture_id=lecture.id,
                url=self._sign(asset.storage_key, self._playback_ttl),
                expires_in=self._playback_ttl,
                duration_seconds=lecture.duration_seconds or asset.duration_seconds,
                resume_position_seconds=progress.position_seconds if progress else 0,
                completed=bool(progress and progress.completed_at),
            )

    async def download(
        self, user: User, lecture_id: uuid.UUID, resource_id: uuid.UUID
    ) -> DownloadOut:
        async with self._sessions() as session:
            lecture, _ = await self._lecture_for(session, user, lecture_id)
            resource = await session.scalar(
                select(LectureResource).where(
                    LectureResource.id == resource_id,
                    LectureResource.lecture_id == lecture.id,
                    LectureResource.kind != ResourceKind.LINK,
                )
            )
            if resource is None or resource.storage_key is None:
                raise NotFoundError("Resource not found.", code="resource_not_found")
        return DownloadOut(
            url=self._sign(resource.storage_key, self._download_ttl), expires_in=self._download_ttl
        )

    async def related(self, user: User, lecture_id: uuid.UUID) -> RelatedOut:
        """Where to go next: the lecture's topics with their PYQ counts, a practice hint, and
        the exam's published tests."""
        async with self._sessions() as session:
            lecture, exam_slug = await self._lecture_for(session, user, lecture_id)
            topics = (await _topic_refs(session, [lecture.id])).get(lecture.id, [])
            counts: dict[uuid.UUID, int] = {}
            if topics:
                rows = await session.execute(
                    select(Question.topic_id, func.count())
                    .where(
                        Question.exam_id == lecture.exam_id,
                        Question.topic_id.in_([t.topic_id for t in topics]),
                        Question.status == QuestionStatus.PUBLISHED,
                        Question.source_type == SourceType.PYQ,
                    )
                    .group_by(Question.topic_id)
                )
                counts = {cast(uuid.UUID, tid): int(n) for tid, n in rows}
            tests = (
                await session.scalars(
                    select(Test)
                    .where(
                        Test.exam_id == lecture.exam_id,
                        Test.status == TestStatus.PUBLISHED,
                        Test.owner_user_id.is_(None),
                    )
                    .order_by(Test.position, Test.id)
                    .limit(5)
                )
            ).all()
        return RelatedOut(
            lecture_id=lecture.id,
            exam_slug=exam_slug,
            topics=[
                RelatedTopicOut(**t.model_dump(), pyq_count=counts.get(t.topic_id, 0))
                for t in topics
            ],
            practice_path=f"/api/v1/exams/{exam_slug}/pyq/practice",
            tests=[test_summary(t) for t in tests],
        )

    # ── progress (plan §8 #15) ───────────────────────────────────────────────────────────────

    async def save_progress(
        self, user: User, lecture_id: uuid.UUID, data: ProgressIn
    ) -> ProgressOut:
        """A heartbeat. One guarded upsert: a stale `client_seq` changes nothing, `watched` only
        ever grows, and completion is sticky, so concurrent or replayed heartbeats can't make
        progress go backwards. Completion recomputes the course summary from the rows (so it is
        idempotent) instead of incrementing a counter."""
        async with self._sessions() as session, session.begin():
            lecture, _ = await self._lecture_for(session, user, lecture_id)
            duration = lecture.duration_seconds
            before = await session.get(LectureProgress, (user.id, lecture.id))
            was_complete = before is not None and before.completed_at is not None
            done = data.completed or bool(
                duration and Decimal(data.watched_seconds) >= Decimal(duration) * self._threshold
            )
            upserted = (
                await session.execute(
                    text(
                        """
                        INSERT INTO lecture_progress AS lp (
                            user_id, lecture_id, position_seconds, watched_seconds, client_seq,
                            completed_at)
                        VALUES (:user_id, :lecture_id, :pos, :watched, :seq,
                                CASE WHEN :done THEN now() END)
                        ON CONFLICT (user_id, lecture_id) DO UPDATE SET
                            position_seconds = excluded.position_seconds,
                            watched_seconds = GREATEST(lp.watched_seconds, excluded.watched_seconds),
                            client_seq = excluded.client_seq,
                            completed_at = COALESCE(lp.completed_at, excluded.completed_at),
                            updated_at = now()
                        WHERE excluded.client_seq > lp.client_seq
                        RETURNING position_seconds, watched_seconds, completed_at IS NOT NULL
                        """
                    ),
                    {
                        "user_id": user.id,
                        "lecture_id": lecture.id,
                        "pos": data.position_seconds,
                        "watched": data.watched_seconds,
                        "seq": data.client_seq,
                        "done": done,
                    },
                )
            ).one_or_none()
            accepted = upserted is not None
            if upserted is not None:
                position, watched, completed = upserted[0], upserted[1], bool(upserted[2])
            else:  # stale: report what is stored
                current = await session.get_one(LectureProgress, (user.id, lecture.id))
                position, watched = current.position_seconds, current.watched_seconds
                completed = current.completed_at is not None
            if completed:
                await _recompute_enrollment(session, user.id, lecture.course_id)
                if accepted and not was_complete:
                    # Once per lecture: lets listeners (recommendations) react to the new state.
                    await publish_event(
                        session,
                        event_type=LECTURE_COMPLETED_EVENT,
                        aggregate_type="lecture",
                        aggregate_id=lecture.id,
                        payload={
                            "user_id": str(user.id),
                            "lecture_id": str(lecture.id),
                            "exam_id": str(lecture.exam_id),
                        },
                    )
            enrollment = await session.get(CourseEnrollment, (user.id, lecture.course_id))
        return ProgressOut(
            lecture_id=lecture.id,
            position_seconds=position,
            watched_seconds=watched,
            completed=completed,
            accepted=accepted,
            course_progress_pct=enrollment.progress_pct if enrollment else Decimal(0),
            completed_lectures=enrollment.completed_lectures if enrollment else 0,
        )

    async def course_progress(self, user: User, course_id: uuid.UUID) -> CourseProgressOut:
        async with self._sessions() as session:
            course = await session.scalar(
                select(Course).where(Course.id == course_id, Course.status == "published")
            )
            if course is None:
                raise NotFoundError("Course not found.", code="course_not_found")
            total, _ = (await _course_totals(session, [course.id])).get(course.id, (0, 0))
            rows = (
                await session.scalars(
                    select(LectureProgress)
                    .join(Lecture, Lecture.id == LectureProgress.lecture_id)
                    .where(LectureProgress.user_id == user.id, Lecture.course_id == course.id)
                    .order_by(LectureProgress.lecture_id)
                )
            ).all()
            enrollment = await session.get(CourseEnrollment, (user.id, course.id))
        return CourseProgressOut(
            course_id=course.id,
            total_lectures=total,
            completed_lectures=enrollment.completed_lectures if enrollment else 0,
            progress_pct=enrollment.progress_pct if enrollment else Decimal(0),
            last_lecture_id=enrollment.last_lecture_id if enrollment else None,
            lectures=[
                LectureProgressOut(
                    lecture_id=r.lecture_id,
                    position_seconds=r.position_seconds,
                    watched_seconds=r.watched_seconds,
                    completed=r.completed_at is not None,
                )
                for r in rows
            ],
        )

    # ── bookmarks ────────────────────────────────────────────────────────────────────────────

    async def add_bookmark(self, user: User, data: BookmarkIn) -> tuple[BookmarkOut, bool]:
        """Idempotent: bookmarking the same target again returns the existing bookmark."""
        async with self._sessions() as session, session.begin():
            if data.lecture_id is not None:
                lecture = await session.scalar(
                    select(Lecture)
                    .join(Course, Course.id == Lecture.course_id)
                    .where(
                        Lecture.id == data.lecture_id,
                        Lecture.status == ContentStatus.PUBLISHED,
                        Course.status == ContentStatus.PUBLISHED,
                    )
                )
                if lecture is None:
                    raise NotFoundError("Lecture not found.", code="lecture_not_found")
            elif not await session.scalar(
                select(Question.id).where(
                    Question.id == data.question_id, Question.status == QuestionStatus.PUBLISHED
                )
            ):
                raise NotFoundError("Question not found.", code="question_not_found")
            created = await session.scalar(
                insert(Bookmark)
                .values(
                    id=uuid7(),
                    user_id=user.id,
                    lecture_id=data.lecture_id,
                    question_id=data.question_id,
                    note=data.note,
                )
                .on_conflict_do_nothing()
                .returning(Bookmark.id)
            )
            target = (
                Bookmark.lecture_id == data.lecture_id
                if data.lecture_id
                else Bookmark.question_id == data.question_id
            )
            bookmark = await session.scalar(
                select(Bookmark).where(Bookmark.user_id == user.id, target)
            )
            assert bookmark is not None  # noqa: S101 - inserted or already present
            titles = await _lecture_titles(session, [bookmark.lecture_id])
        return _bookmark_out(bookmark, titles), created is not None

    async def list_bookmarks(self, user: User, page: PageParams) -> dict[str, Any]:
        after = cast(uuid.UUID, decode_cursor(page.cursor, [uuid.UUID])[0]) if page.cursor else None
        query = (
            select(Bookmark)
            .where(Bookmark.user_id == user.id)
            .order_by(Bookmark.id.desc())
            .limit(page.limit + 1)
        )
        if after is not None:
            query = query.where(Bookmark.id < after)
        async with self._sessions() as session:
            rows = (await session.scalars(query)).all()
            items, next_cursor, has_more = build_page(
                rows, limit=page.limit, cursor_key=lambda b: (b.id,)
            )
            titles = await _lecture_titles(session, [b.lecture_id for b in items])
        return {
            "items": [_bookmark_out(b, titles).model_dump(mode="json") for b in items],
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    async def delete_bookmark(self, user: User, bookmark_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            bookmark = await session.scalar(
                select(Bookmark).where(Bookmark.id == bookmark_id, Bookmark.user_id == user.id)
            )
            if bookmark is None:
                raise NotFoundError("Bookmark not found.", code="bookmark_not_found")
            await session.delete(bookmark)

    # ── notes (owner-scoped, need the same access as watching) ───────────────────────────────

    async def list_notes(self, user: User, lecture_id: uuid.UUID) -> list[NoteOut]:
        async with self._sessions() as session:
            lecture, _ = await self._lecture_for(session, user, lecture_id)
            rows = (
                await session.scalars(
                    select(LectureNote)
                    .where(LectureNote.user_id == user.id, LectureNote.lecture_id == lecture.id)
                    .order_by(LectureNote.at_seconds, LectureNote.id)
                )
            ).all()
        return [_note_out(n) for n in rows]

    async def add_note(self, user: User, lecture_id: uuid.UUID, data: NoteIn) -> NoteOut:
        async with self._sessions() as session, session.begin():
            lecture, _ = await self._lecture_for(session, user, lecture_id)
            note = LectureNote(
                id=uuid7(),
                user_id=user.id,
                lecture_id=lecture.id,
                at_seconds=data.at_seconds,
                body=data.body.strip(),
            )
            session.add(note)
            await session.flush()
            await session.refresh(note)
        return _note_out(note)

    async def update_note(
        self, user: User, lecture_id: uuid.UUID, note_id: uuid.UUID, data: NoteUpdateIn
    ) -> NoteOut:
        async with self._sessions() as session, session.begin():
            note = await _own_note(session, user, lecture_id, note_id)
            if data.at_seconds is not None:
                note.at_seconds = data.at_seconds
            if data.body is not None:
                note.body = data.body.strip()
            await session.flush()
            await session.refresh(note)
        return _note_out(note)

    async def delete_note(self, user: User, lecture_id: uuid.UUID, note_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            await session.delete(await _own_note(session, user, lecture_id, note_id))

    # ── access ───────────────────────────────────────────────────────────────────────────────

    async def _lecture_for(
        self, session: AsyncSession, user: User, lecture_id: uuid.UUID
    ) -> tuple[Lecture, str]:
        row = (
            await session.execute(
                select(Lecture, Course.status, Exam.slug)
                .join(Course, Course.id == Lecture.course_id)
                .join(Exam, Exam.id == Lecture.exam_id)
                .where(Lecture.id == lecture_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("Lecture not found.", code="lecture_not_found")
        lecture, course_status, exam_slug = row
        staff = _is_staff(user)
        if not staff and (
            lecture.status != ContentStatus.PUBLISHED or course_status != ContentStatus.PUBLISHED
        ):
            raise NotFoundError("Lecture not found.", code="lecture_not_found")
        if staff or lecture.is_free_preview:
            return lecture, exam_slug
        if not await has_active_entitlement(
            session,
            user.id,
            lecture.exam_id,
            EntitlementType.COURSE_ACCESS,
            course_id=lecture.course_id,
        ):
            raise PermissionDeniedError(
                "This lecture is part of a paid course.",
                code="entitlement_required",
                details={"exam_slug": exam_slug, "entitlement": EntitlementType.COURSE_ACCESS},
            )
        return lecture, exam_slug


# ── module helpers ───────────────────────────────────────────────────────────────────────────


async def _exam(session: AsyncSession, slug: str) -> Exam:
    exam = await session.scalar(select(Exam).where(Exam.slug == slug))
    if exam is None:
        raise NotFoundError("Exam not found.", code="exam_not_found")
    return exam


async def _course_totals(
    session: AsyncSession, course_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """(published lecture count, total duration) per course."""
    if not course_ids:
        return {}
    rows = await session.execute(
        select(
            Lecture.course_id, func.count(), func.coalesce(func.sum(Lecture.duration_seconds), 0)
        )
        .where(Lecture.course_id.in_(course_ids), Lecture.status == ContentStatus.PUBLISHED)
        .group_by(Lecture.course_id)
    )
    return {cid: (int(n), int(total or 0)) for cid, n, total in rows}


def _summary(course: Course, exam_slug: str, totals: tuple[int, int]) -> CourseSummaryOut:
    return CourseSummaryOut(
        id=course.id,
        slug=course.slug,
        title=course.title,
        description=course.description,
        language=course.language,
        exam_slug=exam_slug,
        lecture_count=totals[0],
        total_duration_seconds=totals[1],
    )


async def build_outline(
    session: AsyncSession, course_id: uuid.UUID, *, include_drafts: bool
) -> CourseOut:
    query = (
        select(Course, Exam.slug)
        .join(Exam, Exam.id == Course.exam_id)
        .where(Course.id == course_id)
    )
    if not include_drafts:
        query = query.where(Course.status == ContentStatus.PUBLISHED)
    row = (await session.execute(query)).one_or_none()
    if row is None:
        raise NotFoundError("Course not found.", code="course_not_found")
    course, exam_slug = row
    sections = (
        await session.execute(
            select(CourseSection, Subject.name)
            .outerjoin(Subject, Subject.id == CourseSection.subject_id)
            .where(CourseSection.course_id == course.id)
            .order_by(CourseSection.position)
        )
    ).all()
    chapters = (
        await session.scalars(
            select(Chapter)
            .join(CourseSection, CourseSection.id == Chapter.section_id)
            .where(CourseSection.course_id == course.id)
            .order_by(Chapter.position)
        )
    ).all()
    lecture_query = select(Lecture).where(Lecture.course_id == course.id).order_by(Lecture.position)
    if not include_drafts:
        lecture_query = lecture_query.where(Lecture.status == ContentStatus.PUBLISHED)
    lectures = (await session.scalars(lecture_query)).all()
    by_chapter: dict[uuid.UUID, list[OutlineLectureOut]] = defaultdict(list)
    for lecture in lectures:
        by_chapter[lecture.chapter_id].append(
            OutlineLectureOut(
                id=lecture.id,
                title=lecture.title,
                position=lecture.position,
                duration_seconds=lecture.duration_seconds,
                is_free_preview=lecture.is_free_preview,
                status=lecture.status if include_drafts else None,
            )
        )
    chapters_by_section: dict[uuid.UUID, list[OutlineChapterOut]] = defaultdict(list)
    for chapter in chapters:
        chapters_by_section[chapter.section_id].append(
            OutlineChapterOut(
                id=chapter.id,
                title=chapter.title,
                position=chapter.position,
                lectures=by_chapter.get(chapter.id, []),
            )
        )
    published = [lec for lec in lectures if lec.status == ContentStatus.PUBLISHED]
    summary = _summary(
        course,
        exam_slug,
        (len(published), sum(lec.duration_seconds or 0 for lec in published)),
    )
    return CourseOut(
        **summary.model_dump(),
        sections=[
            OutlineSectionOut(
                id=section.id,
                title=section.title,
                position=section.position,
                subject_name=subject_name,
                chapters=chapters_by_section.get(section.id, []),
            )
            for section, subject_name in sections
        ],
    )


async def _topic_refs(
    session: AsyncSession, lecture_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[TopicRefOut]]:
    grouped: dict[uuid.UUID, list[TopicRefOut]] = defaultdict(list)
    if not lecture_ids:
        return grouped
    rows = await session.execute(
        select(LectureTopic.lecture_id, LectureTopic.topic_id, Topic.name, LectureTopic.subtopic_id)
        .join(Topic, Topic.id == LectureTopic.topic_id)
        .where(LectureTopic.lecture_id.in_(lecture_ids))
        .order_by(Topic.name)
    )
    for lecture_id, topic_id, name, subtopic_id in rows:
        grouped[lecture_id].append(
            TopicRefOut(topic_id=topic_id, topic_name=name, subtopic_id=subtopic_id)
        )
    return grouped


async def _resources(
    session: AsyncSession, lecture_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[ResourceOut]]:
    grouped: dict[uuid.UUID, list[ResourceOut]] = defaultdict(list)
    if not lecture_ids:
        return grouped
    for r in await session.scalars(
        select(LectureResource)
        .where(LectureResource.lecture_id.in_(lecture_ids))
        .order_by(LectureResource.created_at, LectureResource.id)
    ):
        grouped[r.lecture_id].append(
            ResourceOut(
                id=r.id,
                kind=r.kind,
                title=r.title,
                file_name=r.file_name,
                content_type=r.content_type,
                size_bytes=r.size_bytes,
                url=r.url,
            )
        )
    return grouped


def _lecture_out(
    lecture: Lecture, topics: list[TopicRefOut], resources: list[ResourceOut]
) -> LectureOut:
    return LectureOut(
        id=lecture.id,
        course_id=lecture.course_id,
        title=lecture.title,
        description=lecture.description,
        duration_seconds=lecture.duration_seconds,
        is_free_preview=lecture.is_free_preview,
        topics=topics,
        resources=resources,
    )


async def _recompute_enrollment(
    session: AsyncSession, user_id: uuid.UUID, course_id: uuid.UUID
) -> None:
    """Set the course summary from the rows themselves: idempotent and order-independent."""
    completed = int(
        await session.scalar(
            select(func.count())
            .select_from(LectureProgress)
            .join(Lecture, Lecture.id == LectureProgress.lecture_id)
            .where(
                LectureProgress.user_id == user_id,
                Lecture.course_id == course_id,
                Lecture.status == ContentStatus.PUBLISHED,
                LectureProgress.completed_at.is_not(None),
            )
        )
        or 0
    )
    total = int(
        await session.scalar(
            select(func.count()).where(
                Lecture.course_id == course_id, Lecture.status == ContentStatus.PUBLISHED
            )
        )
        or 0
    )
    pct = min(Decimal(100), (Decimal(completed) * 100 / total) if total else Decimal(0)).quantize(
        _PCT, rounding=ROUND_HALF_UP
    )
    await session.execute(
        insert(CourseEnrollment)
        .values(
            user_id=user_id, course_id=course_id, completed_lectures=completed, progress_pct=pct
        )
        .on_conflict_do_update(
            index_elements=[CourseEnrollment.user_id, CourseEnrollment.course_id],
            set_={"completed_lectures": completed, "progress_pct": pct, "updated_at": func.now()},
        )
    )


async def _lecture_titles(
    session: AsyncSession, lecture_ids: list[uuid.UUID | None]
) -> dict[uuid.UUID, str]:
    ids = [i for i in lecture_ids if i is not None]
    if not ids:
        return {}
    rows = await session.execute(select(Lecture.id, Lecture.title).where(Lecture.id.in_(ids)))
    return dict(rows.all())


def _bookmark_out(bookmark: Bookmark, titles: dict[uuid.UUID, str]) -> BookmarkOut:
    return BookmarkOut(
        id=bookmark.id,
        kind="lecture" if bookmark.lecture_id else "question",
        lecture_id=bookmark.lecture_id,
        lecture_title=titles.get(bookmark.lecture_id) if bookmark.lecture_id else None,
        question_id=bookmark.question_id,
        note=bookmark.note,
        created_at=bookmark.created_at,
    )


def _note_out(note: LectureNote) -> NoteOut:
    return NoteOut(
        id=note.id,
        lecture_id=note.lecture_id,
        at_seconds=note.at_seconds,
        body=note.body,
        created_at=note.created_at,
        updated_at=note.updated_at,
    )


async def _own_note(
    session: AsyncSession, user: User, lecture_id: uuid.UUID, note_id: uuid.UUID
) -> LectureNote:
    note = await session.scalar(
        select(LectureNote).where(
            LectureNote.id == note_id,
            LectureNote.lecture_id == lecture_id,
            LectureNote.user_id == user.id,
        )
    )
    if note is None:
        raise NotFoundError("Note not found.", code="note_not_found")
    return note
