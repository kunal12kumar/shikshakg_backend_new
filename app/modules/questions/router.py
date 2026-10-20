import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request

from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.core.uploads import read_limited_body, require_content_type
from app.modules.identity.dependencies import CurrentUserDep, StaffDep
from app.modules.questions.admin import QuestionAdminService
from app.modules.questions.curation import CurationService
from app.modules.questions.imports import ImportOptions
from app.modules.questions.models import (
    ImportItemStatus,
    Language,
    MediaPlacement,
    QuestionStatus,
    ReportStatus,
    SourceType,
)
from app.modules.questions.schemas import (
    AliasCreateIn,
    AliasOut,
    BulkStatusIn,
    BulkStatusOut,
    ImportFailureSummaryOut,
    ImportJobOut,
    MediaAdminOut,
    PaperAdminOut,
    PaperCreateIn,
    PaperDetailOut,
    PaperUpdateIn,
    PoolCreateIn,
    PoolExamsIn,
    PoolOut,
    PoolSubjectsIn,
    PoolUpdateIn,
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
from app.modules.questions.years import (
    AdminYearOut,
    PyqYearAdminService,
    PyqYearService,
    YearActionOut,
)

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
YearPath = Annotated[int, Path(ge=1950, le=2100)]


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


@public_router.get("/exams/{exam_slug}/pyq/years")
async def list_pyq_years(exam_slug: str, request: Request) -> JSONResponse:
    """The years this exam has published PYQs for, newest first, with counts and whether each
    year is free (public; no questions)."""
    years = await PyqYearService(request.app.state.session_factory).list_years(exam_slug)
    return JSONResponse(years.model_dump(mode="json"), headers=_PUBLIC_CACHE)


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


@student_router.get("/exams/{exam_slug}/pyq/years/{year}/questions")
async def pyq_year_questions(
    request: Request,
    exam_slug: str,
    year: YearPath,
    current: CurrentUserDep,
    questions: QuestionsDep,
    page: PageDep,
    view: PyqView = "study",
    lang: Language | None = None,
) -> PyqPageOut:
    """Every published PYQ of this exam from one year, across all its papers. Pooled exams'
    questions are not included. A paid year needs the exam's test series."""
    await enforce_rate_limit(request, "pyq.read", str(current.id), PYQ_READ_RULE)
    return await questions.year_questions(
        current.user, exam_slug, year, view=view, language=lang, page=page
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
    require_content_type(request, "application/json")
    max_bytes: int = request.app.state.settings.QUESTION_IMPORT_MAX_BYTES
    body = await read_limited_body(request, max_bytes)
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


@admin_router.get("/question-imports/{job_id}/failure-summary")
async def import_failure_summary(
    job_id: uuid.UUID, staff: StaffDep, admin: QuestionAdminDep
) -> ImportFailureSummaryOut:
    """Failed records grouped by cause, e.g. every record naming the exam `csbc` in one row."""
    return await admin.import_failure_summary(job_id)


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


# ── shared PYQ pools, source aliases, question images (Phase 2b) ─────────────────────────────


def get_curation(request: Request) -> CurationService:
    service: CurationService = request.app.state.curation
    return service


CurationDep = Annotated[CurationService, Depends(get_curation)]


@admin_router.get("/pyq-pools")
async def list_pools(staff: StaffDep, curation: CurationDep) -> list[PoolOut]:
    return await curation.list_pools()


@admin_router.post("/pyq-pools", status_code=status.HTTP_201_CREATED)
async def create_pool(data: PoolCreateIn, staff: StaffDep, curation: CurationDep) -> PoolOut:
    return await curation.create_pool(staff.id, data)


@admin_router.patch("/pyq-pools/{slug}")
async def update_pool(
    slug: str, data: PoolUpdateIn, staff: StaffDep, curation: CurationDep
) -> PoolOut:
    return await curation.update_pool(staff.id, slug, data)


@admin_router.put("/pyq-pools/{slug}/exams")
async def set_pool_exams(
    slug: str, data: PoolExamsIn, staff: StaffDep, curation: CurationDep
) -> PoolOut:
    """Students of any member exam also see PYQs asked in the other members."""
    return await curation.set_pool_exams(staff.id, slug, data)


@admin_router.put("/pyq-pools/{slug}/subjects")
async def set_pool_subjects(
    slug: str, data: PoolSubjectsIn, staff: StaffDep, curation: CurationDep
) -> PoolOut:
    """Limit what is shared to these subjects (an empty list shares every subject)."""
    return await curation.set_pool_subjects(staff.id, slug, data)


@admin_router.get("/exam-source-aliases")
async def list_aliases(staff: StaffDep, curation: CurationDep) -> list[AliasOut]:
    return await curation.list_aliases()


@admin_router.post("/exam-source-aliases", status_code=status.HTTP_201_CREATED)
async def create_alias(data: AliasCreateIn, staff: StaffDep, curation: CurationDep) -> AliasOut:
    """Map the start of a printed source ("BSSC", "बिहार पुलिस") to a catalog exam."""
    return await curation.create_alias(staff.id, data)


@admin_router.delete("/exam-source-aliases/{alias_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_alias(alias_id: uuid.UUID, staff: StaffDep, curation: CurationDep) -> None:
    await curation.delete_alias(staff.id, alias_id)


@admin_router.get("/questions/{question_id}/media")
async def list_media(
    question_id: uuid.UUID, staff: StaffDep, curation: CurationDep
) -> list[MediaAdminOut]:
    return await curation.list_media(question_id)


@admin_router.post(
    "/questions/{question_id}/media",
    status_code=status.HTTP_201_CREATED,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"image/png": {}, "image/jpeg": {}, "image/webp": {}},
        }
    },
)
async def add_media(
    request: Request,
    question_id: uuid.UUID,
    staff: StaffDep,
    curation: CurationDep,
    placement: MediaPlacement = MediaPlacement.STEM,
    alt_text: Annotated[str | None, Query(max_length=500)] = None,
    position: Annotated[int, Query(ge=0, le=50)] = 0,
) -> MediaAdminOut:
    """Attach an image (the raw request body) to a question: a diagram in the stem, an image
    option, or a figure in the explanation (never shown before an answer is submitted)."""
    require_content_type(request, "image/png", "image/jpeg", "image/webp", "image/gif")
    max_bytes: int = request.app.state.settings.QUESTION_MEDIA_MAX_BYTES
    data = await read_limited_body(request, max_bytes)
    return await curation.add_media(
        staff.id, question_id, data, placement=placement, alt_text=alt_text, position=position
    )


@admin_router.delete(
    "/questions/{question_id}/media/{media_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_media(
    question_id: uuid.UUID, media_id: uuid.UUID, staff: StaffDep, curation: CurationDep
) -> None:
    await curation.delete_media(staff.id, question_id, media_id)


# ── admin: PYQs by year ──────────────────────────────────────────────────────────────────────


class YearFreeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_free: bool


def _year_admin(request: Request) -> PyqYearAdminService:
    return PyqYearAdminService(request.app.state.session_factory)


@admin_router.get("/pyq/years")
async def list_admin_pyq_years(
    staff: StaffDep,
    request: Request,
    exam: Annotated[str | None, Query(max_length=64)] = None,
) -> list[AdminYearOut]:
    """PYQs grouped by exam and year: papers, questions per status, what students can see."""
    return await _year_admin(request).list_years(exam)


@admin_router.post("/pyq/years/{exam_slug}/{year}/publish")
async def publish_pyq_year(
    exam_slug: str, year: YearPath, staff: StaffDep, request: Request
) -> YearActionOut:
    """Publish every paper of the year that has at least one published question."""
    return await _year_admin(request).set_published(staff.id, exam_slug, year, publish=True)


@admin_router.post("/pyq/years/{exam_slug}/{year}/unpublish")
async def unpublish_pyq_year(
    exam_slug: str, year: YearPath, staff: StaffDep, request: Request
) -> YearActionOut:
    return await _year_admin(request).set_published(staff.id, exam_slug, year, publish=False)


@admin_router.put("/pyq/years/{exam_slug}/{year}/free")
async def set_pyq_year_free(
    exam_slug: str, year: YearPath, data: YearFreeIn, staff: StaffDep, request: Request
) -> YearActionOut:
    """Make the whole year free for every student, or paid (needs the exam's test series)."""
    return await _year_admin(request).set_free(staff.id, exam_slug, year, is_free=data.is_free)
