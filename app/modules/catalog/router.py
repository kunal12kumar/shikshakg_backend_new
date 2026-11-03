import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.core.security import InvalidAccessTokenError
from app.modules.catalog.schemas import (
    BlueprintCreateIn,
    BlueprintDetailOut,
    BlueprintOut,
    CategoryAdminOut,
    CategoryCreateIn,
    CategoryOut,
    CategoryUpdateIn,
    CreatedOut,
    ExamAdminOut,
    ExamCreateIn,
    ExamOut,
    ExamSummaryAdminOut,
    ExamSummaryOut,
    ExamUpdateIn,
    PatternOut,
    StageCreateIn,
    StageUpdateIn,
    SyllabusOut,
    SyllabusReplaceIn,
    TaxonomyNodeCreateIn,
    TaxonomyNodeUpdateIn,
    TaxonomySubjectOut,
)
from app.modules.catalog.service import CatalogService
from app.modules.identity.dependencies import StaffDep


def get_catalog_service(request: Request) -> CatalogService:
    service: CatalogService = request.app.state.catalog
    return service


CatalogDep = Annotated[CatalogService, Depends(get_catalog_service)]

# Public catalog data changes rarely; let browsers and CDNs keep it briefly.
_PUBLIC_CACHE = {"Cache-Control": "public, max-age=60"}
# Staff change the catalog and must see their own edit at once, so a request that carries a
# staff token is never cached. (The token is only read to choose this header; it does not
# change the answer, and the role is re-checked from the database on every staff-only route.)
_STAFF_NO_STORE = {"Cache-Control": "private, no-store"}
_STAFF_ROLES = frozenset({"admin", "content_editor"})


def _carries_staff_token(request: Request) -> bool:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    try:
        claims = request.app.state.identity.access_tokens.decode(token.strip())
    except InvalidAccessTokenError:
        return False
    return claims.role in _STAFF_ROLES


def _public(payload: Any, request: Request) -> JSONResponse:
    headers = _STAFF_NO_STORE if _carries_staff_token(request) else _PUBLIC_CACHE
    return JSONResponse(payload, headers=headers)


public_router = APIRouter(tags=["catalog"])


@public_router.get("/exam-categories", response_model=list[CategoryOut])
async def list_categories(request: Request, catalog: CatalogDep) -> JSONResponse:
    return _public(await catalog.list_categories(), request)


@public_router.get("/exams", response_model=list[ExamSummaryOut])
async def list_exams(
    request: Request,
    catalog: CatalogDep,
    category: Annotated[str | None, Query(max_length=64)] = None,
) -> JSONResponse:
    return _public(await catalog.list_exams(category), request)


@public_router.get("/exams/{exam_slug}", response_model=ExamOut)
async def get_exam(exam_slug: str, request: Request, catalog: CatalogDep) -> JSONResponse:
    return _public(await catalog.get_exam(exam_slug), request)


@public_router.get("/exams/{exam_slug}/syllabus", response_model=SyllabusOut)
async def get_syllabus(
    exam_slug: str,
    request: Request,
    catalog: CatalogDep,
    stage: Annotated[str | None, Query(max_length=64)] = None,
) -> JSONResponse:
    return _public(await catalog.get_syllabus(exam_slug, stage), request)


@public_router.get("/exams/{exam_slug}/pattern", response_model=PatternOut)
async def get_pattern(
    exam_slug: str,
    request: Request,
    catalog: CatalogDep,
    stage: Annotated[str | None, Query(max_length=64)] = None,
) -> JSONResponse:
    return _public(await catalog.get_pattern(exam_slug, stage), request)


admin_router = APIRouter(prefix="/admin", tags=["admin: catalog"])


@admin_router.post("/exam-categories", status_code=status.HTTP_201_CREATED)
async def create_category(
    data: CategoryCreateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.create_category(staff.id, data)


@admin_router.patch("/exam-categories/{slug}")
async def update_category(
    slug: str, data: CategoryUpdateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.update_category(staff.id, slug, data)


@admin_router.get("/exam-categories")
async def admin_categories(staff: StaffDep, catalog: CatalogDep) -> list[CategoryAdminOut]:
    """Every category and exam including inactive ones (the public list hides those)."""
    return await catalog.admin_categories()


@admin_router.get("/exams")
async def admin_exams(
    staff: StaffDep,
    catalog: CatalogDep,
    category: Annotated[str | None, Query(max_length=64)] = None,
) -> list[ExamSummaryAdminOut]:
    return await catalog.admin_exams(category)


@admin_router.get("/exams/{slug}")
async def admin_exam(slug: str, staff: StaffDep, catalog: CatalogDep) -> ExamAdminOut:
    return await catalog.admin_exam(slug)


@admin_router.post("/exams", status_code=status.HTTP_201_CREATED)
async def create_exam(data: ExamCreateIn, staff: StaffDep, catalog: CatalogDep) -> CreatedOut:
    return await catalog.create_exam(staff.id, data)


@admin_router.patch("/exams/{slug}")
async def update_exam(
    slug: str, data: ExamUpdateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.update_exam(staff.id, slug, data)


@admin_router.post("/exams/{exam_slug}/stages", status_code=status.HTTP_201_CREATED)
async def create_stage(
    exam_slug: str, data: StageCreateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.create_stage(staff.id, exam_slug, data)


@admin_router.patch("/exams/{exam_slug}/stages/{stage_slug}")
async def update_stage(
    exam_slug: str, stage_slug: str, data: StageUpdateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.update_stage(staff.id, exam_slug, stage_slug, data)


@admin_router.get("/subjects")
async def list_taxonomy(staff: StaffDep, catalog: CatalogDep) -> list[TaxonomySubjectOut]:
    return await catalog.taxonomy()


@admin_router.post("/subjects", status_code=status.HTTP_201_CREATED)
async def create_subject(
    data: TaxonomyNodeCreateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.create_subject(staff.id, data)


@admin_router.post("/subjects/{subject_slug}/topics", status_code=status.HTTP_201_CREATED)
async def create_topic(
    subject_slug: str, data: TaxonomyNodeCreateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.create_topic(staff.id, subject_slug, data)


@admin_router.post("/topics/{topic_id}/subtopics", status_code=status.HTTP_201_CREATED)
async def create_subtopic(
    topic_id: uuid.UUID, data: TaxonomyNodeCreateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.create_subtopic(staff.id, topic_id, data)


@admin_router.patch("/subjects/{node_id}")
async def update_subject(
    node_id: uuid.UUID, data: TaxonomyNodeUpdateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.update_taxonomy_node(staff.id, "subject", node_id, data)


@admin_router.patch("/topics/{node_id}")
async def update_topic(
    node_id: uuid.UUID, data: TaxonomyNodeUpdateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.update_taxonomy_node(staff.id, "topic", node_id, data)


@admin_router.patch("/subtopics/{node_id}")
async def update_subtopic(
    node_id: uuid.UUID, data: TaxonomyNodeUpdateIn, staff: StaffDep, catalog: CatalogDep
) -> CreatedOut:
    return await catalog.update_taxonomy_node(staff.id, "subtopic", node_id, data)


@admin_router.put("/exams/{exam_slug}/stages/{stage_slug}/syllabus")
async def replace_syllabus(
    exam_slug: str, stage_slug: str, data: SyllabusReplaceIn, staff: StaffDep, catalog: CatalogDep
) -> dict[str, int]:
    return {"topics": await catalog.replace_syllabus(staff.id, exam_slug, stage_slug, data)}


@admin_router.get("/exams/{exam_slug}/stages/{stage_slug}/blueprints")
async def list_blueprints(
    exam_slug: str, stage_slug: str, staff: StaffDep, catalog: CatalogDep
) -> list[BlueprintOut]:
    return await catalog.list_blueprints(exam_slug, stage_slug)


@admin_router.get("/exams/{exam_slug}/stages/{stage_slug}/blueprints/{version}")
async def get_blueprint(
    exam_slug: str, stage_slug: str, version: int, staff: StaffDep, catalog: CatalogDep
) -> BlueprintDetailOut:
    """One version with its sections, marks and difficulty mix."""
    return await catalog.get_blueprint(exam_slug, stage_slug, version)


@admin_router.post(
    "/exams/{exam_slug}/stages/{stage_slug}/blueprints", status_code=status.HTTP_201_CREATED
)
async def create_blueprint(
    exam_slug: str, stage_slug: str, data: BlueprintCreateIn, staff: StaffDep, catalog: CatalogDep
) -> BlueprintDetailOut:
    return await catalog.create_blueprint(staff.id, exam_slug, stage_slug, data)


@admin_router.post("/exams/{exam_slug}/stages/{stage_slug}/blueprints/{version}/activate")
async def activate_blueprint(
    exam_slug: str, stage_slug: str, version: int, staff: StaffDep, catalog: CatalogDep
) -> BlueprintOut:
    return await catalog.activate_blueprint(staff.id, exam_slug, stage_slug, version)
