import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.core.errors import AppError, BadRequestError
from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.identity.dependencies import CurrentUserDep, StaffDep
from app.modules.questions.admin import QuestionAdminService
from app.modules.questions.imports import ImportOptions
from app.modules.questions.models import (
    ImportItemStatus,
    Language,
    QuestionStatus,
    ReportStatus,
    SourceType,
)
from app.modules.questions.schemas import (
    BulkStatusIn,
    BulkStatusOut,
    ImportJobOut,
    PaperAdminOut,
    PaperCreateIn,
    PaperDetailOut,
    PaperUpdateIn,
    PyqPageOut,
    PyqView,
    QuestionAdminOut,
    QuestionCreateIn,
    QuestionUpdateIn,
    ReportAdminOut,
    ReportCreatedOut,
    ReportCreateIn,
    ReportResolveIn,
    StatusChangeIn,
)
from app.modules.questions.service import QuestionService

# Generous for a student reading PYQs, tight enough to make scraping the whole bank slow.
PYQ_READ_RULE = RateLimitRule(limit=120, period_seconds=60)
REPORT_RULE = RateLimitRule(limit=20, period_seconds=3600)
_PUBLIC_CACHE = {"Cache-Control": "public, max-age=60"}


def get_question_service(request: Request) -> QuestionService:
    service: QuestionService = request.app.state.questions
    return service


def get_question_admin(request: Request) -> QuestionAdminService:
    service: QuestionAdminService = request.app.state.question_admin
    return service


QuestionsDep = Annotated[QuestionService, Depends(get_question_service)]
QuestionAdminDep = Annotated[QuestionAdminService, Depends(get_question_admin)]
PageDep = Annotated[PageParams, Depends(page_params)]
SlugQuery = Annotated[str | None, Query(max_length=64)]
YearQuery = Annotated[int | None, Query(ge=1950, le=2100)]


# ── public + student ─────────────────────────────────────────────────────────────────────────

public_router = APIRouter(tags=["pyq"])


@public_router.get("/exams/{exam_slug}/pyq/papers")
async def list_papers(
    exam_slug: str,
    questions: QuestionsDep,
    page: PageDep,
    stage: SlugQuery = None,
    year: YearQuery = None,
) -> JSONResponse:
    """Published previous-year papers, newest first (public; no questions)."""
    return JSONResponse(
        await questions.list_papers(exam_slug, stage, year, page), headers=_PUBLIC_CACHE
    )


@public_router.get("/exams/{exam_slug}/pyq/papers/{paper_code}", response_model=PaperDetailOut)
async def get_paper(exam_slug: str, paper_code: str, questions: QuestionsDep) -> JSONResponse:
    return JSONResponse(await questions.get_paper(exam_slug, paper_code), headers=_PUBLIC_CACHE)


student_router = APIRouter(tags=["pyq"])


@student_router.get("/exams/{exam_slug}/pyq/papers/{paper_code}/questions")
async def paper_questions(
    request: Request,
    exam_slug: str,
    paper_code: str,
    current: CurrentUserDep,
    questions: QuestionsDep,
    page: PageDep,
    view: PyqView = "study",
    lang: Language | None = None,
) -> PyqPageOut:
    """A whole paper in question order. `view=study` includes answers and explanations;
    `view=practice` never does."""
    await enforce_rate_limit(request, "pyq.read", str(current.id), PYQ_READ_RULE)
    return await questions.paper_questions(
        current.user, exam_slug, paper_code, view=view, language=lang, page=page
    )


@student_router.get("/exams/{exam_slug}/pyq/questions")
async def pyq_questions(
    request: Request,
    exam_slug: str,
    current: CurrentUserDep,
    questions: QuestionsDep,
    page: PageDep,
    subject: SlugQuery = None,
    topic: SlugQuery = None,
    subtopic: SlugQuery = None,
    year: YearQuery = None,
    view: PyqView = "study",
    lang: Language | None = None,
) -> PyqPageOut:
    """Subject-, topic- or year-wise PYQs across all papers, newest first."""
    await enforce_rate_limit(request, "pyq.read", str(current.id), PYQ_READ_RULE)
    return await questions.pyq_questions(
        current.user,
        exam_slug,
        subject_slug=subject,
        topic_slug=topic,
        subtopic_slug=subtopic,
        year=year,
        view=view,
        language=lang,
        page=page,
    )


@student_router.post("/questions/{question_id}/report")
async def report_question(
    request: Request,
    question_id: uuid.UUID,
    data: ReportCreateIn,
    current: CurrentUserDep,
    questions: QuestionsDep,
) -> ReportCreatedOut:
    await enforce_rate_limit(request, "questions.report", str(current.id), REPORT_RULE)
    return await questions.report_question(current.user, question_id, data)


# ── admin ────────────────────────────────────────────────────────────────────────────────────

admin_router = APIRouter(prefix="/admin", tags=["admin: questions"])


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "file_too_large"
    default_message = "The file is too large."


async def _read_limited_body(request: Request, max_bytes: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise PayloadTooLargeError(f"The file is larger than {max_bytes // (1024 * 1024)} MB.")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise PayloadTooLargeError(f"The file is larger than {max_bytes // (1024 * 1024)} MB.")
        chunks.append(chunk)
    return b"".join(chunks)


@admin_router.post(
    "/question-imports",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"type": "array", "items": {}}}},
        }
    },
)
async def create_import(
    request: Request,
    staff: StaffDep,
    admin: QuestionAdminDep,
    filename: Annotated[str, Query(min_length=1, max_length=255)] = "upload.json",
    publish: bool = False,
    create_missing_taxonomy: bool = False,
) -> ImportJobOut:
    """Upload a question file (spec §16 JSON: an array, or `{"questions": [...]}`) as the raw
    request body. Returns 202 with the job; poll it for progress and read the per-record
    report from `/items`. Uploading a file that's still importing returns that job."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        raise BadRequestError("Send the file as application/json.", code="unsupported_media_type")
    max_bytes: int = request.app.state.settings.QUESTION_IMPORT_MAX_BYTES
    body = await _read_limited_body(request, max_bytes)
    return await admin.create_import(
        staff.id,
        filename,
        body,
        ImportOptions(publish=publish, create_missing_taxonomy=create_missing_taxonomy),
    )


@admin_router.get("/question-imports")
async def list_imports(staff: StaffDep, admin: QuestionAdminDep, page: PageDep) -> dict[str, Any]:
    return await admin.list_imports(page)


@admin_router.get("/question-imports/{job_id}")
async def get_import(job_id: uuid.UUID, staff: StaffDep, admin: QuestionAdminDep) -> ImportJobOut:
    return await admin.get_import(job_id)


@admin_router.get("/question-imports/{job_id}/items")
async def import_items(
    job_id: uuid.UUID,
    staff: StaffDep,
    admin: QuestionAdminDep,
    page: PageDep,
    item_status: Annotated[ImportItemStatus | None, Query(alias="status")] = None,
) -> dict[str, Any]:
    """The per-record report. `?status=failed` lists just the records to fix."""
    return await admin.import_items(job_id, item_status, page)


@admin_router.post("/question-imports/{job_id}/resume", status_code=status.HTTP_202_ACCEPTED)
async def resume_import(
    job_id: uuid.UUID, staff: StaffDep, admin: QuestionAdminDep
) -> ImportJobOut:
    return await admin.resume_import(staff.id, job_id)


@admin_router.get("/papers")
async def list_admin_papers(
    staff: StaffDep,
    admin: QuestionAdminDep,
    page: PageDep,
    exam: Annotated[str, Query(max_length=64)],
) -> dict[str, Any]:
    return await admin.list_papers(exam, page)


@admin_router.post("/papers", status_code=status.HTTP_201_CREATED)
async def create_paper(
    data: PaperCreateIn, staff: StaffDep, admin: QuestionAdminDep
) -> PaperAdminOut:
    return await admin.create_paper(staff.id, data)


@admin_router.get("/papers/{paper_code}")
async def get_admin_paper(
    paper_code: str, staff: StaffDep, admin: QuestionAdminDep
) -> PaperAdminOut:
    return await admin.get_paper(paper_code)


@admin_router.patch("/papers/{paper_code}")
async def update_paper(
    paper_code: str, data: PaperUpdateIn, staff: StaffDep, admin: QuestionAdminDep
) -> PaperAdminOut:
    return await admin.update_paper(staff.id, paper_code, data)


@admin_router.post("/papers/{paper_code}/publish")
async def publish_paper(paper_code: str, staff: StaffDep, admin: QuestionAdminDep) -> PaperAdminOut:
    return await admin.set_paper_status(staff.id, paper_code, publish=True)


@admin_router.post("/papers/{paper_code}/unpublish")
async def unpublish_paper(
    paper_code: str, staff: StaffDep, admin: QuestionAdminDep
) -> PaperAdminOut:
    return await admin.set_paper_status(staff.id, paper_code, publish=False)


@admin_router.get("/questions")
async def list_admin_questions(
    staff: StaffDep,
    admin: QuestionAdminDep,
    page: PageDep,
    exam: SlugQuery = None,
    question_status: Annotated[QuestionStatus | None, Query(alias="status")] = None,
    paper: Annotated[str | None, Query(max_length=64)] = None,
    source_type: SourceType | None = None,
) -> dict[str, Any]:
    """Question list; `?status=in_review` is the review queue."""
    return await admin.list_questions(
        exam_slug=exam,
        status=question_status,
        paper_code=paper,
        source_type=source_type,
        page=page,
    )


@admin_router.post("/questions", status_code=status.HTTP_201_CREATED)
async def create_question(
    data: QuestionCreateIn, staff: StaffDep, admin: QuestionAdminDep
) -> QuestionAdminOut:
    return await admin.create_question(staff.id, data)


@admin_router.post("/questions/bulk-status")
async def bulk_status(
    data: BulkStatusIn, staff: StaffDep, admin: QuestionAdminDep
) -> BulkStatusOut:
    return await admin.bulk_status(staff.id, data)


@admin_router.get("/questions/{question_id}")
async def get_admin_question(
    question_id: uuid.UUID, staff: StaffDep, admin: QuestionAdminDep
) -> QuestionAdminOut:
    return await admin.get_question(question_id)


@admin_router.patch("/questions/{question_id}")
async def update_question(
    question_id: uuid.UUID, data: QuestionUpdateIn, staff: StaffDep, admin: QuestionAdminDep
) -> QuestionAdminOut:
    return await admin.update_question(staff.id, question_id, data)


@admin_router.post("/questions/{question_id}/status")
async def change_question_status(
    question_id: uuid.UUID, data: StatusChangeIn, staff: StaffDep, admin: QuestionAdminDep
) -> QuestionAdminOut:
    return await admin.change_status(staff.id, question_id, data)


@admin_router.get("/question-reports")
async def list_reports(
    staff: StaffDep,
    admin: QuestionAdminDep,
    page: PageDep,
    report_status: Annotated[ReportStatus, Query(alias="status")] = ReportStatus.OPEN,
) -> dict[str, Any]:
    return await admin.list_reports(report_status, page)


@admin_router.post("/question-reports/{report_id}/resolve")
async def resolve_report(
    report_id: uuid.UUID, data: ReportResolveIn, staff: StaffDep, admin: QuestionAdminDep
) -> ReportAdminOut:
    return await admin.resolve_report(staff.id, report_id, data)
