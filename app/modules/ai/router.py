"""Staff endpoints for AI policies. Students get AI endpoints in Phase 6.3."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, status
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from app.core.errors import BadRequestError
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.ai.policy import EffectivePolicy, PolicyService, PolicyValues
from app.modules.ai.practice import PracticeService
from app.modules.ai.schemas import PracticeJobOut, PracticeRequestIn, QuotaOut
from app.modules.identity.dependencies import AdminDep, CurrentUserDep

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
    source: str
    values: dict[str, Any]
    thresholds_calibrated: bool


class PolicyPublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_id: uuid.UUID | None = None
    values: PolicyValues
    note: str | None = Field(default=None, max_length=300)


def _out(policy: EffectivePolicy) -> PolicyOut:
    return PolicyOut(
        policy_id=policy.policy_id,
        version=policy.version,
        exam_id=policy.exam_id,
        source=policy.source,
        values=policy.snapshot(),
        thresholds_calibrated=policy.values.thresholds_calibrated,
    )


@admin_router.get("/policy")
async def get_effective_policy(
    _admin: AdminDep, policies: PoliciesDep, exam_id: Annotated[uuid.UUID | None, Query()] = None
) -> PolicyOut:
    """The policy in force for an exam (or the global one), and where it came from."""
    return _out(await policies.get_effective(exam_id))


@admin_router.put("/policy")
async def publish_policy(
    admin: AdminDep, policies: PoliciesDep, body: PolicyPublishIn
) -> PolicyOut:
    """Publish a new version for the scope. Old versions are kept for reproducibility."""
    published = await policies.publish_version(
        admin.id, exam_id=body.exam_id, values=body.values, note=body.note
    )
    return _out(published)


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
) -> QuotaOut:
    return await practice.quota_status(current.user, exam_slug)
