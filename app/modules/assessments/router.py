import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Response, status
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.assessments.admin import AssessmentAdminService
from app.modules.assessments.models import TestStatus
from app.modules.assessments.schemas import (
    AnswerIn,
    AttemptOut,
    AttemptSummaryOut,
    PracticeCreateIn,
    QuestionReplaceIn,
    ResultOut,
    SaveAnswersOut,
    SeriesAdminOut,
    SeriesCreateIn,
    SeriesUpdateIn,
    StartAttemptIn,
    TestAdminOut,
    TestDetailOut,
    TestFromPaperIn,
    TestSeriesOut,
    TestUpdateIn,
)
from app.modules.assessments.service import AssessmentService
from app.modules.identity.dependencies import CurrentUserDep, StaffDep

_PUBLIC_CACHE = {"Cache-Control": "public, max-age=60"}
_NO_STORE = "no-store"
START_RULE = RateLimitRule(limit=20, period_seconds=60)
SAVE_RULE = RateLimitRule(limit=240, period_seconds=60)
SUBMIT_RULE = RateLimitRule(limit=30, period_seconds=60)
PRACTICE_RULE = RateLimitRule(limit=10, period_seconds=60)


def get_assessments(request: Request) -> AssessmentService:
    service: AssessmentService = request.app.state.assessments
    return service


def get_assessments_admin(request: Request) -> AssessmentAdminService:
    service: AssessmentAdminService = request.app.state.assessments_admin
    return service


AssessmentsDep = Annotated[AssessmentService, Depends(get_assessments)]
AssessmentsAdminDep = Annotated[AssessmentAdminService, Depends(get_assessments_admin)]
PageDep = Annotated[PageParams, Depends(page_params)]

# ── public ───────────────────────────────────────────────────────────────────────────────────

public_router = APIRouter(tags=["tests"])


@public_router.get("/exams/{exam_slug}/test-series")
async def list_test_series(exam_slug: str, tests: AssessmentsDep) -> JSONResponse:
    items = await tests.list_series(exam_slug)
    return JSONResponse([i.model_dump(mode="json") for i in items], headers=_PUBLIC_CACHE)


@public_router.get("/test-series/{series_id}", response_model=TestSeriesOut)
async def get_test_series(series_id: uuid.UUID, tests: AssessmentsDep) -> JSONResponse:
    return JSONResponse(
        (await tests.get_series(series_id)).model_dump(mode="json"), headers=_PUBLIC_CACHE
    )


# ── student (signed in) ──────────────────────────────────────────────────────────────────────

student_router = APIRouter(tags=["tests"])


@student_router.get("/tests/{test_id}")
async def get_test(
    test_id: uuid.UUID, current: CurrentUserDep, tests: AssessmentsDep
) -> TestDetailOut:
    return await tests.get_test(current.user, test_id)


@student_router.post("/tests/{test_id}/attempts")
async def start_attempt(
    request: Request,
    response: Response,
    test_id: uuid.UUID,
    current: CurrentUserDep,
    tests: AssessmentsDep,
    data: Annotated[StartAttemptIn | None, Body()] = None,
) -> AttemptOut:
    """Start the test, or resume the live attempt. Questions carry no answers."""
    await enforce_rate_limit(request, "tests.start", str(current.id), START_RULE)
    response.headers["Cache-Control"] = _NO_STORE
    return await tests.start_attempt(current.user, test_id, data.language if data else None)


@student_router.get("/attempts/{attempt_id}")
async def get_attempt(
    response: Response, attempt_id: uuid.UUID, current: CurrentUserDep, tests: AssessmentsDep
) -> AttemptOut:
    response.headers["Cache-Control"] = _NO_STORE
    return await tests.get_attempt(current.user, attempt_id)


@student_router.put("/attempts/{attempt_id}/answers")
async def save_answers(
    request: Request,
    attempt_id: uuid.UUID,
    answers: Annotated[list[AnswerIn], Body(min_length=1, max_length=200)],
    current: CurrentUserDep,
    tests: AssessmentsDep,
) -> SaveAnswersOut:
    await enforce_rate_limit(request, "tests.save", str(current.id), SAVE_RULE)
    return await tests.save_answers(current.user, attempt_id, answers)


@student_router.post("/attempts/{attempt_id}/submit")
async def submit_attempt(
    request: Request, attempt_id: uuid.UUID, current: CurrentUserDep, tests: AssessmentsDep
) -> AttemptSummaryOut:
    await enforce_rate_limit(request, "tests.submit", str(current.id), SUBMIT_RULE)
    return await tests.submit_attempt(current.user, attempt_id)


@student_router.get("/attempts/{attempt_id}/result")
async def get_result(
    response: Response, attempt_id: uuid.UUID, current: CurrentUserDep, tests: AssessmentsDep
) -> ResultOut:
    response.headers["Cache-Control"] = _NO_STORE
    return await tests.get_result(current.user, attempt_id)


@student_router.get("/users/me/attempts")
async def list_my_attempts(
    current: CurrentUserDep,
    tests: AssessmentsDep,
    page: PageDep,
    exam: Annotated[str | None, Query(max_length=64)] = None,
) -> dict[str, Any]:
    return await tests.list_attempts(current.user, exam, page)


@student_router.post("/exams/{exam_slug}/pyq/practice", status_code=status.HTTP_201_CREATED)
async def create_practice(
    request: Request,
    exam_slug: str,
    data: PracticeCreateIn,
    current: CurrentUserDep,
    tests: AssessmentsDep,
) -> TestDetailOut:
    await enforce_rate_limit(request, "tests.practice", str(current.id), PRACTICE_RULE)
    return await tests.create_practice(current.user, exam_slug, data)


# ── admin ────────────────────────────────────────────────────────────────────────────────────

admin_router = APIRouter(prefix="/admin", tags=["admin: tests"])


@admin_router.post("/test-series", status_code=status.HTTP_201_CREATED)
async def create_series(
    data: SeriesCreateIn, staff: StaffDep, admin: AssessmentsAdminDep
) -> SeriesAdminOut:
    return await admin.create_series(staff.id, data)


@admin_router.get("/test-series")
async def list_admin_series(
    staff: StaffDep,
    admin: AssessmentsAdminDep,
    exam: Annotated[str | None, Query(max_length=64)] = None,
) -> list[SeriesAdminOut]:
    return await admin.list_series(exam)


@admin_router.patch("/test-series/{series_id}")
async def update_series(
    series_id: uuid.UUID, data: SeriesUpdateIn, staff: StaffDep, admin: AssessmentsAdminDep
) -> SeriesAdminOut:
    return await admin.update_series(staff.id, series_id, data)


@admin_router.post("/tests/from-paper", status_code=status.HTTP_201_CREATED)
async def create_test_from_paper(
    data: TestFromPaperIn, staff: StaffDep, admin: AssessmentsAdminDep
) -> TestAdminOut:
    return await admin.create_from_paper(staff.id, data)


@admin_router.get("/tests")
async def list_admin_tests(
    staff: StaffDep,
    admin: AssessmentsAdminDep,
    page: PageDep,
    exam: Annotated[str | None, Query(max_length=64)] = None,
    series_id: Annotated[uuid.UUID | None, Query()] = None,
    test_status: Annotated[TestStatus | None, Query(alias="status")] = None,
) -> dict[str, Any]:
    return await admin.list_tests(page, exam_slug=exam, series_id=series_id, status=test_status)


@admin_router.get("/tests/{test_id}")
async def get_admin_test(
    test_id: uuid.UUID, staff: StaffDep, admin: AssessmentsAdminDep
) -> TestAdminOut:
    return await admin.get_test(test_id)


@admin_router.patch("/tests/{test_id}")
async def update_test(
    test_id: uuid.UUID, data: TestUpdateIn, staff: StaffDep, admin: AssessmentsAdminDep
) -> TestAdminOut:
    return await admin.update_test(staff.id, test_id, data)


@admin_router.post("/tests/{test_id}/publish")
async def publish_test(
    test_id: uuid.UUID, staff: StaffDep, admin: AssessmentsAdminDep
) -> TestAdminOut:
    return await admin.publish_test(staff.id, test_id)


@admin_router.post("/tests/{test_id}/archive")
async def archive_test(
    test_id: uuid.UUID, staff: StaffDep, admin: AssessmentsAdminDep
) -> TestAdminOut:
    return await admin.archive_test(staff.id, test_id)


@admin_router.post("/tests/{test_id}/new-version", status_code=status.HTTP_201_CREATED)
async def new_test_version(
    test_id: uuid.UUID, staff: StaffDep, admin: AssessmentsAdminDep
) -> TestAdminOut:
    return await admin.new_version(staff.id, test_id)


@admin_router.put("/tests/{test_id}/questions/{position}")
async def replace_test_question(
    test_id: uuid.UUID,
    position: int,
    data: QuestionReplaceIn,
    staff: StaffDep,
    admin: AssessmentsAdminDep,
) -> TestAdminOut:
    return await admin.replace_question(staff.id, test_id, position, data)
