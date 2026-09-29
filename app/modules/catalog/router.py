import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.modules.catalog.schemas import (
    BlueprintCreateIn,
    BlueprintOut,
    CategoryCreateIn,
    CategoryOut,
    CategoryUpdateIn,
    CreatedOut,
    ExamCreateIn,
    ExamOut,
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


def _public(payload: Any) -> JSONResponse:
    return JSONResponse(payload, headers=_PUBLIC_CACHE)


public_router = APIRouter(tags=["catalog"])


@public_router.get("/exam-categories", response_model=list[CategoryOut])
async def list_categories(catalog: CatalogDep) -> JSONResponse:
    return _public(await catalog.list_categories())


@public_router.get("/exams", response_model=list[ExamSummaryOut])
async def list_exams(
    catalog: CatalogDep, category: Annotated[str | None, Query(max_length=64)] = None
) -> JSONResponse:
    return _public(await catalog.list_exams(category))


@public_router.get("/exams/{exam_slug}", response_model=ExamOut)
async def get_exam(exam_slug: str, catalog: CatalogDep) -> JSONResponse:
    return _public(await catalog.get_exam(exam_slug))


@public_router.get("/exams/{exam_slug}/syllabus", response_model=SyllabusOut)
async def get_syllabus(
    exam_slug: str, catalog: CatalogDep, stage: Annotated[str | None, Query(max_length=64)] = None
) -> JSONResponse:
    return _public(await catalog.get_syllabus(exam_slug, stage))


@public_router.get("/exams/{exam_slug}/pattern", response_model=PatternOut)
async def get_pattern(
    exam_slug: str, catalog: CatalogDep, stage: Annotated[str | None, Query(max_length=64)] = None
) -> JSONResponse:
    return _public(await catalog.get_pattern(exam_slug, stage))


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


@admin_router.post(
    "/exams/{exam_slug}/stages/{stage_slug}/blueprints", status_code=status.HTTP_201_CREATED
)
async def create_blueprint(
    exam_slug: str, stage_slug: str, data: BlueprintCreateIn, staff: StaffDep, catalog: CatalogDep
) -> BlueprintOut:
    return await catalog.create_blueprint(staff.id, exam_slug, stage_slug, data)


@admin_router.post("/exams/{exam_slug}/stages/{stage_slug}/blueprints/{version}/activate")
async def activate_blueprint(
    exam_slug: str, stage_slug: str, version: int, staff: StaffDep, catalog: CatalogDep
) -> BlueprintOut:
    return await catalog.activate_blueprint(staff.id, exam_slug, stage_slug, version)
