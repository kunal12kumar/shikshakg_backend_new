"""Exam events over HTTP: signed-in students read published events; staff manage them."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from starlette.requests import Request

from app.modules.examevents.models import EventKind, EventStatus
from app.modules.examevents.service import (
    MAX_LIST,
    AdminEventOut,
    EventCreate,
    EventFields,
    EventsOut,
    ExamEventService,
)
from app.modules.identity.dependencies import CurrentUserDep, StaffDep

router = APIRouter(tags=["exam-events"])
admin_router = APIRouter(prefix="/admin", tags=["admin: exam events"])


def get_exam_events(request: Request) -> ExamEventService:
    service: ExamEventService = request.app.state.exam_events
    return service


ExamEventsDep = Annotated[ExamEventService, Depends(get_exam_events)]


@router.get("/exams/{exam_slug}/events")
async def upcoming_events(
    exam_slug: str,
    response: Response,
    _user: CurrentUserDep,
    service: ExamEventsDep,
    from_date: Annotated[date | None, Query(alias="from")] = None,
    kind: Annotated[list[EventKind] | None, Query()] = None,
    stage: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST)] = MAX_LIST,
) -> EventsOut:
    """Published dates for the exam that have not ended, soonest first. Each item links to its
    official source and says when a person last confirmed it. `from` (default today, IST) lets a
    client look further back. `stage` limits the list to one stage plus the dates that are about
    the whole exam; each item says which stage it is for (`stage_slug`, null for the whole exam)."""
    response.headers["Cache-Control"] = "private, max-age=60"
    return await service.upcoming(
        exam_slug, from_date=from_date, kinds=kind, stage_slug=stage, limit=limit
    )


@admin_router.get("/exams/{exam_slug}/events")
async def list_events(
    exam_slug: str,
    _staff: StaffDep,
    service: ExamEventsDep,
    status: Annotated[EventStatus | None, Query()] = None,
) -> list[AdminEventOut]:
    return await service.admin_list(exam_slug, status)


@admin_router.post("/exams/{exam_slug}/events", status_code=201)
async def create_event(
    exam_slug: str, data: EventCreate, staff: StaffDep, service: ExamEventsDep
) -> AdminEventOut:
    """A new draft. Nothing is visible to students until it is published."""
    return await service.create(staff.id, exam_slug, data)


@admin_router.get("/exam-events/stale")
async def stale_events(
    _staff: StaffDep,
    service: ExamEventsDep,
    older_than_days: Annotated[int, Query(ge=1, le=365)] = 30,
    within_days: Annotated[int, Query(ge=1, le=365)] = 60,
) -> list[AdminEventOut]:
    """Published events starting soon that were last checked against their source long ago."""
    return await service.stale(older_than_days=older_than_days, within_days=within_days)


@admin_router.put("/exam-events/{event_id}")
async def update_draft(
    event_id: uuid.UUID, data: EventFields, staff: StaffDep, service: ExamEventsDep
) -> AdminEventOut:
    """Edit a draft. A published event is corrected with `revise`."""
    return await service.update_draft(staff.id, event_id, data)


@admin_router.post("/exam-events/{event_id}/revise", status_code=201)
async def revise_event(
    event_id: uuid.UUID, data: EventFields, staff: StaffDep, service: ExamEventsDep
) -> AdminEventOut:
    """Start a correction of a published event: a draft that replaces it once published."""
    return await service.revise(staff.id, event_id, data)


@admin_router.post("/exam-events/{event_id}/publish")
async def publish_event(
    event_id: uuid.UUID, staff: StaffDep, service: ExamEventsDep
) -> AdminEventOut:
    """Publish a draft. If it revises an event, that event is retired in the same step."""
    return await service.publish(staff.id, event_id)


@admin_router.post("/exam-events/{event_id}/retire")
async def retire_event(
    event_id: uuid.UUID, staff: StaffDep, service: ExamEventsDep
) -> AdminEventOut:
    return await service.retire(staff.id, event_id)


@admin_router.post("/exam-events/{event_id}/recheck")
async def recheck_event(
    event_id: uuid.UUID, staff: StaffDep, service: ExamEventsDep
) -> AdminEventOut:
    """Record that a person confirmed the event against its source again, just now."""
    return await service.recheck(staff.id, event_id)
