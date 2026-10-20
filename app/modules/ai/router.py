"""Staff endpoints for AI policies. Students get AI endpoints in Phase 6.3."""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from app.core.config import get_settings
from app.core.errors import BadRequestError
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.core.uploads import read_limited_body, require_content_type
from app.modules.ai.embedding_status import EmbeddingStatusOut, EmbeddingStatusService
from app.modules.ai.explanations import ExplanationOut, ExplanationService
from app.modules.ai.fromsource import Difficulty, FromSourceService, SourceTextIn
from app.modules.ai.insights import InsightOut, InsightService
from app.modules.ai.policy import EffectivePolicy, PolicyService, PolicyValues
from app.modules.ai.practice import PracticeService
from app.modules.ai.schemas import PracticeJobOut, PracticeRequestIn, QuotaOut
from app.modules.identity.dependencies import AdminDep, CurrentUserDep, StaffDep

admin_router = APIRouter(prefix="/admin/ai", tags=["ai-admin"])


def get_policies(request: Request) -> PolicyService:
    service: PolicyService = request.app.state.ai_policies
    return service


PoliciesDep = Annotated[PolicyService, Depends(get_policies)]


class PolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    policy_id: uuid.UUID | None
    version: int
    exam_id: uuid.UUID | None
    exam_slug: str | None = None
    source: str
    values: dict[str, Any]
    thresholds_calibrated: bool


class PolicyPublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Name the exam by slug (what staff see) or by id; leave both out for the all-exams policy.
    exam_id: uuid.UUID | None = None
    exam_slug: str | None = Field(default=None, max_length=64)
    values: PolicyValues
    note: str | None = Field(default=None, max_length=300)


async def _scope(
    policies: PolicyService, exam_id: uuid.UUID | None, exam_slug: str | None
) -> uuid.UUID | None:
    """The exam a request names, by id or by slug. Naming it both ways must agree."""
    if exam_slug is None:
        return exam_id
    by_slug = await policies.exam_id_for_slug(exam_slug)
    if exam_id is not None and exam_id != by_slug:
        raise BadRequestError("exam_id and exam_slug name different exams.", code="exam_mismatch")
    return by_slug


async def _out(policies: PolicyService, policy: EffectivePolicy) -> PolicyOut:
    return PolicyOut(
        policy_id=policy.policy_id,
        version=policy.version,
        exam_id=policy.exam_id,
        exam_slug=await policies.exam_slug_for_id(policy.exam_id),
        source=policy.source,
        values=policy.snapshot(),
        thresholds_calibrated=policy.values.thresholds_calibrated,
    )


@admin_router.get("/policy")
async def get_effective_policy(
    _admin: AdminDep,
    policies: PoliciesDep,
    exam_id: Annotated[uuid.UUID | None, Query()] = None,
    exam_slug: Annotated[str | None, Query(max_length=64)] = None,
) -> PolicyOut:
    """The policy in force for an exam (by slug or id) or the global one, and where it came from."""
    scope = await _scope(policies, exam_id, exam_slug)
    return await _out(policies, await policies.get_effective(scope))


@admin_router.put("/policy")
async def publish_policy(
    admin: AdminDep, policies: PoliciesDep, body: PolicyPublishIn
) -> PolicyOut:
    """Publish a new version for the scope. Old versions are kept for reproducibility."""
    scope = await _scope(policies, body.exam_id, body.exam_slug)
    published = await policies.publish_version(
        admin.id, exam_id=scope, values=body.values, note=body.note
    )
    return await _out(policies, published)


@admin_router.get("/embeddings/status")
async def embedding_status(_staff: StaffDep, request: Request) -> EmbeddingStatusOut:
    """How much of the question bank is embedded for AI search, per exam, plus the backlog."""
    service = EmbeddingStatusService(
        request.app.state.session_factory, model_id=get_settings().EMBEDDING_MODEL_ID
    )
    return await service.status()


# ── students ─────────────────────────────────────────────────────────────────────────────────

student_router = APIRouter(prefix="/ai", tags=["ai"])
PRACTICE_RULE = RateLimitRule(limit=6, period_seconds=60)


def get_practice(request: Request) -> PracticeService:
    service: PracticeService = request.app.state.ai_practice
    return service


PracticeDep = Annotated[PracticeService, Depends(get_practice)]


@student_router.post("/practice-tests", status_code=status.HTTP_202_ACCEPTED)
async def request_practice_test(
    request: Request,
    data: PracticeRequestIn,
    current: CurrentUserDep,
    practice: PracticeDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> PracticeJobOut:
    """Ask for an AI practice test. Needs an `Idempotency-Key` header: a retry with the same key
    returns the same job and never charges twice. Poll the job, then attempt the test."""
    if not idempotency_key or not idempotency_key.strip():
        raise BadRequestError(
            "Send an Idempotency-Key header so a retry never uses your quota twice.",
            code="idempotency_key_required",
        )
    await enforce_rate_limit(request, "ai.practice", str(current.id), PRACTICE_RULE)
    return await practice.request(current.user, data, idempotency_key.strip())


SOURCE_RULE = RateLimitRule(limit=4, period_seconds=60)


def get_from_source(request: Request) -> FromSourceService:
    service: FromSourceService = request.app.state.ai_from_source
    return service


FromSourceDep = Annotated[FromSourceService, Depends(get_from_source)]


def _key(idempotency_key: str | None) -> str:
    if not idempotency_key or not idempotency_key.strip():
        raise BadRequestError(
            "Send an Idempotency-Key header so a retry never uses your quota twice.",
            code="idempotency_key_required",
        )
    return idempotency_key.strip()


@student_router.post("/practice-tests/from-source", status_code=status.HTTP_202_ACCEPTED)
async def request_quiz_from_notes(
    request: Request,
    data: SourceTextIn,
    current: CurrentUserDep,
    source: FromSourceDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> PracticeJobOut:
    """A practice quiz from pasted notes. Same job and polling as `/practice-tests`."""
    key = _key(idempotency_key)
    await enforce_rate_limit(request, "ai.source", str(current.id), SOURCE_RULE)
    return await source.request_text(current.user, data, key)


@student_router.post(
    "/practice-tests/from-source/pdf",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra={"requestBody": {"required": True, "content": {"application/pdf": {}}}},
)
async def request_quiz_from_pdf(
    request: Request,
    current: CurrentUserDep,
    source: FromSourceDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
    count: Annotated[int, Query(ge=1, le=100)],
    difficulty: Difficulty = "mixed",
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> PracticeJobOut:
    """A practice quiz from a PDF (the raw request body, `Content-Type: application/pdf`)."""
    key = _key(idempotency_key)
    require_content_type(request, "application/pdf")
    await enforce_rate_limit(request, "ai.source", str(current.id), SOURCE_RULE)
    body = await read_limited_body(request, source.limits.pdf_max_bytes)
    return await source.request_pdf(
        current.user,
        exam_slug=exam_slug,
        count=count,
        difficulty=difficulty,
        body=body,
        idempotency_key=key,
    )


@student_router.get("/practice-tests/{job_id}")
async def get_practice_job(
    job_id: uuid.UUID, current: CurrentUserDep, practice: PracticeDep
) -> PracticeJobOut:
    return await practice.get_job(current.user, job_id)


@student_router.get("/quota")
async def get_quota(
    current: CurrentUserDep,
    practice: PracticeDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
    kind: Annotated[Literal["practice", "explanations", "tutor"], Query()] = "practice",
) -> QuotaOut:
    return await practice.quota_status(current.user, exam_slug, kind)


# ── explanations ─────────────────────────────────────────────────────────────────────────────

explain_router = APIRouter(tags=["ai"])
EXPLAIN_RULE = RateLimitRule(limit=30, period_seconds=60)


def get_explanations(request: Request) -> ExplanationService:
    service: ExplanationService = request.app.state.ai_explanations
    return service


ExplanationsDep = Annotated[ExplanationService, Depends(get_explanations)]


@explain_router.get("/attempts/{attempt_id}/questions/{question_id}/explanation")
async def explain_question(
    request: Request,
    response: Response,
    attempt_id: uuid.UUID,
    question_id: uuid.UUID,
    current: CurrentUserDep,
    explanations: ExplanationsDep,
    language: Annotated[Literal["hi", "en"] | None, Query()] = None,
) -> ExplanationOut:
    """Why the student's choice on this question was wrong (or why the key is right). Only for a
    submitted attempt of the caller's own. Shared, cached; falls back to the staff explanation."""
    await enforce_rate_limit(request, "ai.explain", str(current.id), EXPLAIN_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await explanations.explain(current.user, attempt_id, question_id, language)


# ── insights ─────────────────────────────────────────────────────────────────────────────────

insight_router = APIRouter(prefix="/ai", tags=["ai"])
INSIGHT_RULE = RateLimitRule(limit=10, period_seconds=60)


def get_insights(request: Request) -> InsightService:
    service: InsightService = request.app.state.ai_insights
    return service


InsightsDep = Annotated[InsightService, Depends(get_insights)]


@insight_router.get("/insights")
async def get_performance_insights(
    request: Request,
    response: Response,
    current: CurrentUserDep,
    insights: InsightsDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
    language: Annotated[Literal["hi", "en"] | None, Query()] = None,
) -> InsightOut:
    """A short coaching note based on the student's recent test performance on this exam.
    Computed from topic stats, verbalised by AI, falls back to a template."""
    await enforce_rate_limit(request, "ai.insight", str(current.id), INSIGHT_RULE)
    response.headers["Cache-Control"] = "private, no-store"
    return await insights.get_insights(current.user, exam_slug, language)
