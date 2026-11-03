"""AI tutor routes. Students: their own conversations. Administrators: read and mark reviewed
(`/admin/ai/...` is an administrator-only prefix)."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Response, status
from starlette.requests import Request

from app.core.pagination import PageParams, page_params
from app.core.rate_limit import RateLimitRule, enforce_rate_limit
from app.modules.aitutor.service import (
    CreateIn,
    FeedbackIn,
    MessageIn,
    ReviewIn,
    SessionDetailOut,
    SessionOut,
    TutorService,
)
from app.modules.identity.dependencies import AdminDep, CurrentUserDep

router = APIRouter(prefix="/ai/tutor", tags=["ai tutor"])
admin_router = APIRouter(prefix="/admin/ai/tutor", tags=["admin: ai tutor"])
SEND_RULE = RateLimitRule(limit=20, period_seconds=60)
WRITE_RULE = RateLimitRule(limit=30, period_seconds=60)


def get_tutor(request: Request) -> TutorService:
    service: TutorService = request.app.state.ai_tutor
    return service


TutorDep = Annotated[TutorService, Depends(get_tutor)]


@router.post("/sessions", status_code=status.HTTP_201_CREATED)
async def create_session(
    request: Request, data: CreateIn, current: CurrentUserDep, tutor: TutorDep
) -> SessionOut:
    await enforce_rate_limit(request, "ai.tutor.write", str(current.id), WRITE_RULE)
    return await tutor.create(current.user, data)


@router.get("/sessions")
async def list_sessions(
    response: Response, current: CurrentUserDep, tutor: TutorDep
) -> list[SessionOut]:
    """The student's own conversations, newest first (at most 50)."""
    response.headers["Cache-Control"] = "no-store"
    return await tutor.list_sessions(current.user)


@router.get("/quota")
async def tutor_quota(
    response: Response,
    current: CurrentUserDep,
    tutor: TutorDep,
    exam_slug: Annotated[str, Query(min_length=1, max_length=64)],
) -> dict[str, Any]:
    """Replies left today: `{remaining, limit, resets_at}`."""
    response.headers["Cache-Control"] = "no-store"
    return await tutor.quota(current.user, exam_slug)


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: uuid.UUID, response: Response, current: CurrentUserDep, tutor: TutorDep
) -> SessionDetailOut:
    response.headers["Cache-Control"] = "no-store"
    return await tutor.get(current.user, session_id)


@router.post("/sessions/{session_id}/messages")
async def send_message(
    request: Request,
    session_id: uuid.UUID,
    data: MessageIn,
    current: CurrentUserDep,
    tutor: TutorDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    """Ask the tutor. Answers `{student, tutor, quota}`. Costs one unit of today's tutor quota
    (429 `ai_quota_exceeded` when none is left). Send an `Idempotency-Key` so a retry after a
    dropped connection returns the same answer and never charges twice."""
    await enforce_rate_limit(request, "ai.tutor.send", str(current.id), SEND_RULE)
    key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    return await tutor.send(current.user, session_id, data, key)


@router.post("/sessions/{session_id}/feedback", status_code=status.HTTP_204_NO_CONTENT)
async def send_feedback(
    request: Request, session_id: uuid.UUID, data: FeedbackIn, current: CurrentUserDep, tutor: TutorDep
) -> Response:
    await enforce_rate_limit(request, "ai.tutor.write", str(current.id), WRITE_RULE)
    await tutor.feedback(current.user, session_id, data)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    request: Request, session_id: uuid.UUID, current: CurrentUserDep, tutor: TutorDep
) -> Response:
    """Deletes the conversation and every message in it."""
    await enforce_rate_limit(request, "ai.tutor.write", str(current.id), WRITE_RULE)
    await tutor.delete(current.user, session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── administrators ──────────────────────────────────────────────────────────────────────────


@admin_router.get("/sessions")
async def admin_list(
    _admin: AdminDep,
    tutor: TutorDep,
    page: Annotated[PageParams, Depends(page_params)],
    flagged: Annotated[bool | None, Query(description="a reply was refused")] = None,
    thumbs_down: Annotated[bool | None, Query()] = None,
    reviewed: Annotated[bool | None, Query()] = None,
    exam_slug: Annotated[str | None, Query(max_length=64)] = None,
) -> dict[str, Any]:
    """Newest first. Conversations only; open one to read it."""
    return await tutor.admin_list(
        page, flagged=flagged, thumbs_down=thumbs_down, reviewed=reviewed, exam_slug=exam_slug
    )


@admin_router.get("/sessions/{session_id}")
async def admin_get(session_id: uuid.UUID, admin: AdminDep, tutor: TutorDep) -> dict[str, Any]:
    """The whole conversation. Each read is written to the action log."""
    return await tutor.admin_get(admin.user, session_id)


@admin_router.post("/sessions/{session_id}/review")
async def admin_review(
    session_id: uuid.UUID, data: ReviewIn, admin: AdminDep, tutor: TutorDep
) -> dict[str, Any]:
    """Mark a conversation as read."""
    return await tutor.admin_review(admin.user, session_id, data)
