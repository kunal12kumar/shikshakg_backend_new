import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.core.errors import BadRequestError
from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.core.uploads import read_limited_body, require_content_type
from app.modules.courses.admin import CourseAdminService
from app.modules.courses.models import ContentStatus, ResourceKind
from app.modules.courses.schemas import (
    BookmarkIn,
    BookmarkOut,
    ChapterCreateIn,
    CourseAdminOut,
    CourseCreateIn,
    CourseOut,
    CourseProgressOut,
    CourseUpdateIn,
    DownloadOut,
    LectureAdminOut,
    LectureCreateIn,
    LectureOut,
    LectureTopicsIn,
    LectureUpdateIn,
    NoteIn,
    NoteOut,
    NoteUpdateIn,
    PlaybackOut,
    ProgressIn,
    ProgressOut,
    RelatedOut,
    ReorderIn,
    ResourceLinkIn,
    SectionCreateIn,
    TitleUpdateIn,
)
from app.modules.courses.service import CourseService
from app.modules.identity.dependencies import CurrentUserDep, StaffDep

_PUBLIC_CACHE = {"Cache-Control": "public, max-age=60"}
PLAYBACK_RULE = RateLimitRule(limit=60, period_seconds=60)
PROGRESS_RULE = RateLimitRule(limit=30, period_seconds=60)
DOWNLOAD_RULE = RateLimitRule(limit=30, period_seconds=60)
_RESOURCE_TYPES = {
    "application/pdf",
    "text/plain",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "image/png",
    "image/jpeg",
}


def get_courses(request: Request) -> CourseService:
    service: CourseService = request.app.state.courses
    return service


def get_courses_admin(request: Request) -> CourseAdminService:
    service: CourseAdminService = request.app.state.courses_admin
    return service


CoursesDep = Annotated[CourseService, Depends(get_courses)]
CoursesAdminDep = Annotated[CourseAdminService, Depends(get_courses_admin)]
PageDep = Annotated[PageParams, Depends(page_params)]

# ── public ───────────────────────────────────────────────────────────────────────────────────

public_router = APIRouter(tags=["courses"])


@public_router.get("/exams/{exam_slug}/courses")
async def list_courses(exam_slug: str, courses: CoursesDep) -> JSONResponse:
    items = await courses.list_courses(exam_slug)
    return JSONResponse([i.model_dump(mode="json") for i in items], headers=_PUBLIC_CACHE)


@public_router.get("/courses/{course_id}", response_model=CourseOut)
async def get_course(course_id: uuid.UUID, courses: CoursesDep) -> JSONResponse:
    outline = await courses.get_course(course_id)
    return JSONResponse(outline.model_dump(mode="json"), headers=_PUBLIC_CACHE)


# ── learner (signed in) ──────────────────────────────────────────────────────────────────────

student_router = APIRouter(tags=["courses"])


@student_router.get("/lectures/{lecture_id}")
async def get_lecture(
    lecture_id: uuid.UUID, current: CurrentUserDep, courses: CoursesDep
) -> LectureOut:
    return await courses.get_lecture(current.user, lecture_id)


@student_router.get("/lectures/{lecture_id}/playback")
async def playback(
    request: Request,
    response: Response,
    lecture_id: uuid.UUID,
    current: CurrentUserDep,
    courses: CoursesDep,
) -> PlaybackOut:
    await enforce_rate_limit(request, "courses.playback", str(current.id), PLAYBACK_RULE)
    response.headers["Cache-Control"] = "no-store"
    return await courses.playback(current.user, lecture_id)


@student_router.get("/lectures/{lecture_id}/resources/{resource_id}/download")
async def download_resource(
    request: Request,
    response: Response,
    lecture_id: uuid.UUID,
    resource_id: uuid.UUID,
    current: CurrentUserDep,
    courses: CoursesDep,
) -> DownloadOut:
    await enforce_rate_limit(request, "courses.download", str(current.id), DOWNLOAD_RULE)
    response.headers["Cache-Control"] = "no-store"
    return await courses.download(current.user, lecture_id, resource_id)


@student_router.get("/lectures/{lecture_id}/related")
async def related(
    lecture_id: uuid.UUID, current: CurrentUserDep, courses: CoursesDep
) -> RelatedOut:
    return await courses.related(current.user, lecture_id)


@student_router.put("/lectures/{lecture_id}/progress")
async def save_progress(
    request: Request,
    lecture_id: uuid.UUID,
    data: ProgressIn,
    current: CurrentUserDep,
    courses: CoursesDep,
) -> ProgressOut:
    """Throttled heartbeat: send at most every ~15 s with an increasing `client_seq`."""
    await enforce_rate_limit(request, "courses.progress", str(current.id), PROGRESS_RULE)
    return await courses.save_progress(current.user, lecture_id, data)


@student_router.get("/courses/{course_id}/progress")
async def course_progress(
    course_id: uuid.UUID, current: CurrentUserDep, courses: CoursesDep
) -> CourseProgressOut:
    return await courses.course_progress(current.user, course_id)


@student_router.get("/users/me/bookmarks")
async def list_bookmarks(
    current: CurrentUserDep, courses: CoursesDep, page: PageDep
) -> dict[str, Any]:
    return await courses.list_bookmarks(current.user, page)


@student_router.post("/users/me/bookmarks")
async def add_bookmark(
    response: Response, data: BookmarkIn, current: CurrentUserDep, courses: CoursesDep
) -> BookmarkOut:
    bookmark, created = await courses.add_bookmark(current.user, data)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return bookmark


@student_router.delete("/users/me/bookmarks/{bookmark_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bookmark(
    bookmark_id: uuid.UUID, current: CurrentUserDep, courses: CoursesDep
) -> Response:
    await courses.delete_bookmark(current.user, bookmark_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@student_router.get("/lectures/{lecture_id}/notes")
async def list_notes(
    lecture_id: uuid.UUID, current: CurrentUserDep, courses: CoursesDep
) -> list[NoteOut]:
    return await courses.list_notes(current.user, lecture_id)


@student_router.post("/lectures/{lecture_id}/notes", status_code=status.HTTP_201_CREATED)
async def add_note(
    lecture_id: uuid.UUID, data: NoteIn, current: CurrentUserDep, courses: CoursesDep
) -> NoteOut:
    return await courses.add_note(current.user, lecture_id, data)


@student_router.patch("/lectures/{lecture_id}/notes/{note_id}")
async def update_note(
    lecture_id: uuid.UUID,
    note_id: uuid.UUID,
    data: NoteUpdateIn,
    current: CurrentUserDep,
    courses: CoursesDep,
) -> NoteOut:
    return await courses.update_note(current.user, lecture_id, note_id, data)


@student_router.delete(
    "/lectures/{lecture_id}/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_note(
    lecture_id: uuid.UUID, note_id: uuid.UUID, current: CurrentUserDep, courses: CoursesDep
) -> Response:
    await courses.delete_note(current.user, lecture_id, note_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── admin ────────────────────────────────────────────────────────────────────────────────────

admin_router = APIRouter(prefix="/admin", tags=["admin: courses"])


@admin_router.post("/courses", status_code=status.HTTP_201_CREATED)
async def create_course(
    data: CourseCreateIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.create_course(staff.id, data)


@admin_router.get("/courses")
async def list_admin_courses(
    staff: StaffDep,
    admin: CoursesAdminDep,
    page: PageDep,
    exam: Annotated[str | None, Query(max_length=64)] = None,
    course_status: Annotated[ContentStatus | None, Query(alias="status")] = None,
) -> dict[str, Any]:
    return await admin.list_courses(page, exam_slug=exam, status=course_status)


@admin_router.get("/courses/{course_id}")
async def get_admin_course(
    course_id: uuid.UUID, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.get_course(course_id)


@admin_router.patch("/courses/{course_id}")
async def update_course(
    course_id: uuid.UUID, data: CourseUpdateIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.update_course(staff.id, course_id, data)


@admin_router.post("/courses/{course_id}/sections", status_code=status.HTTP_201_CREATED)
async def add_section(
    course_id: uuid.UUID, data: SectionCreateIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.add_section(staff.id, course_id, data)


@admin_router.put("/courses/{course_id}/sections/order")
async def reorder_sections(
    course_id: uuid.UUID, data: ReorderIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.reorder_sections(staff.id, course_id, data)


@admin_router.patch("/sections/{section_id}")
async def rename_section(
    section_id: uuid.UUID, data: TitleUpdateIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.rename_section(staff.id, section_id, data)


@admin_router.delete("/sections/{section_id}")
async def delete_section(
    section_id: uuid.UUID, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.delete_section(staff.id, section_id)


@admin_router.post("/sections/{section_id}/chapters", status_code=status.HTTP_201_CREATED)
async def add_chapter(
    section_id: uuid.UUID, data: ChapterCreateIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.add_chapter(staff.id, section_id, data)


@admin_router.put("/sections/{section_id}/chapters/order")
async def reorder_chapters(
    section_id: uuid.UUID, data: ReorderIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.reorder_chapters(staff.id, section_id, data)


@admin_router.patch("/chapters/{chapter_id}")
async def rename_chapter(
    chapter_id: uuid.UUID, data: TitleUpdateIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.rename_chapter(staff.id, chapter_id, data)


@admin_router.delete("/chapters/{chapter_id}")
async def delete_chapter(
    chapter_id: uuid.UUID, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.delete_chapter(staff.id, chapter_id)


@admin_router.post("/chapters/{chapter_id}/lectures", status_code=status.HTTP_201_CREATED)
async def add_lecture(
    chapter_id: uuid.UUID, data: LectureCreateIn, staff: StaffDep, admin: CoursesAdminDep
) -> LectureAdminOut:
    return await admin.add_lecture(staff.id, chapter_id, data)


@admin_router.put("/chapters/{chapter_id}/lectures/order")
async def reorder_lectures(
    chapter_id: uuid.UUID, data: ReorderIn, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    return await admin.reorder_lectures(staff.id, chapter_id, data)


@admin_router.get("/lectures/{lecture_id}")
async def get_admin_lecture(
    lecture_id: uuid.UUID, staff: StaffDep, admin: CoursesAdminDep
) -> LectureAdminOut:
    return await admin.get_lecture(lecture_id)


@admin_router.patch("/lectures/{lecture_id}")
async def update_lecture(
    lecture_id: uuid.UUID, data: LectureUpdateIn, staff: StaffDep, admin: CoursesAdminDep
) -> LectureAdminOut:
    return await admin.update_lecture(staff.id, lecture_id, data)


@admin_router.delete("/lectures/{lecture_id}")
async def delete_lecture(
    lecture_id: uuid.UUID, staff: StaffDep, admin: CoursesAdminDep
) -> CourseAdminOut:
    """Delete a draft or archived lecture no student has touched; answers with the new outline."""
    return await admin.delete_lecture(staff.id, lecture_id)


@admin_router.put("/lectures/{lecture_id}/topics")
async def set_lecture_topics(
    lecture_id: uuid.UUID, data: LectureTopicsIn, staff: StaffDep, admin: CoursesAdminDep
) -> LectureAdminOut:
    return await admin.set_topics(staff.id, lecture_id, data)


@admin_router.post("/lectures/{lecture_id}/video")
async def upload_video(
    request: Request,
    lecture_id: uuid.UUID,
    staff: StaffDep,
    admin: CoursesAdminDep,
    duration_seconds: Annotated[int, Query(ge=1, le=24 * 3600)],
) -> LectureAdminOut:
    """The MP4 is the request body (`Content-Type: video/mp4`); its length is capped while
    streaming."""
    require_content_type(request, "video/mp4")
    body = await read_limited_body(request, request.app.state.settings.LECTURE_VIDEO_MAX_BYTES)
    if not body:
        raise BadRequestError("The video is empty.", code="empty_file")
    return await admin.upload_video(staff.id, lecture_id, body, duration_seconds)


@admin_router.post("/lectures/{lecture_id}/resources", status_code=status.HTTP_201_CREATED)
async def upload_resource(
    request: Request,
    lecture_id: uuid.UUID,
    staff: StaffDep,
    admin: CoursesAdminDep,
    kind: Annotated[ResourceKind, Query()],
    title: Annotated[str, Query(min_length=1, max_length=200)],
    filename: Annotated[str, Query(min_length=1, max_length=200)],
) -> LectureAdminOut:
    if kind is ResourceKind.LINK:
        raise BadRequestError("Add links with /resources/link.", code="use_link_endpoint")
    content_type = require_content_type(request, *_RESOURCE_TYPES)
    body = await read_limited_body(request, request.app.state.settings.LECTURE_RESOURCE_MAX_BYTES)
    if not body:
        raise BadRequestError("The file is empty.", code="empty_file")
    return await admin.add_resource_file(
        staff.id,
        lecture_id,
        kind=kind,
        title=title,
        file_name=filename,
        content_type=content_type,
        body=body,
    )


@admin_router.post("/lectures/{lecture_id}/resources/link", status_code=status.HTTP_201_CREATED)
async def add_resource_link(
    lecture_id: uuid.UUID, data: ResourceLinkIn, staff: StaffDep, admin: CoursesAdminDep
) -> LectureAdminOut:
    return await admin.add_resource_link(staff.id, lecture_id, data)


@admin_router.delete("/lectures/{lecture_id}/resources/{resource_id}")
async def delete_resource(
    lecture_id: uuid.UUID, resource_id: uuid.UUID, staff: StaffDep, admin: CoursesAdminDep
) -> LectureAdminOut:
    return await admin.delete_resource(staff.id, lecture_id, resource_id)
