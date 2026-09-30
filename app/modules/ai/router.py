"""Staff endpoints for AI policies. Students get AI endpoints in Phase 6.3."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from app.modules.ai.policy import EffectivePolicy, PolicyService, PolicyValues
from app.modules.identity.dependencies import AdminDep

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
