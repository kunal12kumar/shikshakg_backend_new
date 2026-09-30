import uuid
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import Response
from pydantic import ValidationError
from starlette.requests import Request

from app.core.errors import BadRequestError
from app.core.pagination import PageParams, page_params
from app.core.uploads import read_limited_body, require_content_type
from app.modules.identity.dependencies import StaffDep
from app.modules.pdf_extraction.models import DocumentMode, ReviewStatus
from app.modules.pdf_extraction.schemas import (
    ApproveAllOut,
    DocumentDetailOut,
    DocumentOut,
    ImportStartedOut,
    PdfQuestionOut,
    PdfQuestionUpdateIn,
    ReviewIn,
    UploadSettings,
)
from app.modules.pdf_extraction.service import PdfExtractionService


def get_pdf_service(request: Request) -> PdfExtractionService:
    service: PdfExtractionService = request.app.state.pdf_extraction
    return service


PdfDep = Annotated[PdfExtractionService, Depends(get_pdf_service)]
PageDep = Annotated[PageParams, Depends(page_params)]
SlugQuery = Annotated[str | None, Query(max_length=64)]

admin_router = APIRouter(prefix="/admin", tags=["admin: pdf extraction"])


@admin_router.post(
    "/pdf-documents",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra={"requestBody": {"required": True, "content": {"application/pdf": {}}}},
)
async def upload_pdf(
    request: Request,
    staff: StaffDep,
    pdfs: PdfDep,
    subject: Annotated[str, Query(max_length=64)],
    filename: Annotated[str, Query(min_length=1, max_length=255)] = "upload.pdf",
    mode: DocumentMode = DocumentMode.COMPILATION,
    language: Literal["hi", "en"] = "hi",
    assist: bool = True,
    page_from: Annotated[int | None, Query(ge=1)] = None,
    page_to: Annotated[int | None, Query(ge=1)] = None,
    exam: SlugQuery = None,
    stage: SlugQuery = None,
    paper_code: Annotated[str | None, Query(max_length=64)] = None,
    exam_date: date | None = None,
    paper_title: Annotated[str | None, Query(max_length=200)] = None,
) -> DocumentOut:
    """Upload a question PDF (the raw body). The ingest worker lays it out, reads it (OCR) and
    prepares every question for review; nothing is imported until staff approve it."""
    try:
        settings = UploadSettings(
            mode=mode,
            subject_slug=subject,
            language=language,
            assist=assist,
            page_from=page_from,
            page_to=page_to,
            exam_slug=exam,
            stage_slug=stage,
            paper_code=paper_code,
            exam_date=exam_date,
            paper_title=paper_title,
        )
    except ValidationError as exc:
        raise BadRequestError(
            "Some upload settings are missing or invalid.",
            code="invalid_settings",
            details=[{"loc": list(e["loc"]), "message": e["msg"]} for e in exc.errors()],
        ) from exc
    require_content_type(request, "application/pdf")
    max_bytes: int = request.app.state.settings.PDF_MAX_BYTES
    body = await read_limited_body(request, max_bytes)
    return await pdfs.upload(staff.id, filename, body, settings)


@admin_router.get("/pdf-documents")
async def list_documents(staff: StaffDep, pdfs: PdfDep, page: PageDep) -> dict[str, Any]:
    return await pdfs.list_documents(page)


@admin_router.get("/pdf-documents/{document_id}")
async def get_document(document_id: uuid.UUID, staff: StaffDep, pdfs: PdfDep) -> DocumentDetailOut:
    return await pdfs.get_document(document_id)


@admin_router.post("/pdf-documents/{document_id}/resume", status_code=status.HTTP_202_ACCEPTED)
async def resume_document(document_id: uuid.UUID, staff: StaffDep, pdfs: PdfDep) -> DocumentOut:
    return await pdfs.resume(staff.id, document_id)


@admin_router.get("/pdf-documents/{document_id}/pages/{page_no}/image")
async def page_image(
    document_id: uuid.UUID, page_no: int, staff: StaffDep, pdfs: PdfDep
) -> Response:
    """The page as a PNG (150 dpi), for reviewing questions next to the original."""
    data = await pdfs.page_image(document_id, page_no)
    return Response(
        data, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"}
    )


@admin_router.get("/pdf-documents/{document_id}/questions")
async def list_questions(
    document_id: uuid.UUID,
    staff: StaffDep,
    pdfs: PdfDep,
    page: PageDep,
    review_status: Annotated[ReviewStatus | None, Query(alias="status")] = None,
    issue: Annotated[str | None, Query(max_length=40)] = None,
) -> dict[str, Any]:
    """Extracted questions in book order; filter by review status or by an issue code."""
    return await pdfs.list_questions(
        document_id, review_status=review_status, issue=issue, page=page
    )


@admin_router.post("/pdf-documents/{document_id}/approve-all")
async def approve_all(document_id: uuid.UUID, staff: StaffDep, pdfs: PdfDep) -> ApproveAllOut:
    """Approve every pending question that has no blocking issue."""
    return await pdfs.approve_all(staff.id, document_id)


@admin_router.post("/pdf-documents/{document_id}/import", status_code=status.HTTP_202_ACCEPTED)
async def import_approved(
    document_id: uuid.UUID, staff: StaffDep, pdfs: PdfDep
) -> ImportStartedOut:
    """Import the approved questions into the question bank. They arrive in its review queue
    (never published automatically); follow the returned import job for progress."""
    return await pdfs.import_approved(staff.id, document_id)


@admin_router.patch("/pdf-questions/{question_id}")
async def update_question(
    question_id: uuid.UUID, data: PdfQuestionUpdateIn, staff: StaffDep, pdfs: PdfDep
) -> PdfQuestionOut:
    return await pdfs.update_question(staff.id, question_id, data)


@admin_router.post("/pdf-questions/{question_id}/review")
async def review_question(
    question_id: uuid.UUID, data: ReviewIn, staff: StaffDep, pdfs: PdfDep
) -> PdfQuestionOut:
    return await pdfs.review(staff.id, question_id, data)


@admin_router.post("/pdf-documents/{document_id}/resolve-sources")
async def resolve_sources(document_id: uuid.UUID, staff: StaffDep, pdfs: PdfDep) -> dict[str, int]:
    """Re-map printed sources to exams and papers (after adding source aliases)."""
    return await pdfs.resolve_sources(staff.id, document_id)
