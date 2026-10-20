"""Profile, onboarding and exam goals. The exam/stage relationship is resolved on the server."""

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.identity.models import UserExamGoal
from tests.helpers import bearer

pytestmark = pytest.mark.usefixtures("seeded")

GOALS = "/api/v1/users/me/exam-goals"


async def test_profile_update_with_the_frontend_payload(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    # The profile page sends exactly this to PATCH /auth/me.
    response = await client.patch(
        "/api/v1/auth/me",
        headers=bearer(student),
        json={"full_name": "  Asha   Kumari ", "bio": "SSC 2027"},
    )
    assert response.status_code == 200
    assert (response.json()["full_name"], response.json()["bio"]) == ("Asha Kumari", "SSC 2027")
    cleared = await client.patch("/api/v1/users/me", headers=bearer(student), json={"bio": None})
    assert cleared.json()["bio"] is None
    assert cleared.json()["full_name"] == "Asha Kumari"  # untouched fields stay


@pytest.mark.parametrize(
    "payload", [{"role": "admin"}, {"email": "new@example.com"}, {"timezone": "Mars/Base"}]
)
async def test_profile_rejects_protected_or_invalid_fields(
    client: AsyncClient, student: dict[str, Any], payload: dict[str, str]
) -> None:
    response = await client.patch("/api/v1/users/me", headers=bearer(student), json=payload)
    assert response.status_code == 422


async def test_onboarding_sets_preferences_and_the_primary_goal(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    response = await client.put(
        "/api/v1/users/me/onboarding",
        headers=bearer(student),
        json={
            "preferred_language": "hi",
            "daily_study_minutes": 120,
            "exam_slug": "ssc-cgl",
            "stage_slug": "tier-1",
            "target_year": 2027,
            "preparation_level": "beginner",
            "goal": "Clear Tier 1 on the first attempt",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["onboarding_completed"] is True
    assert body["user"]["preferred_language"] == "hi"
    assert body["exam_goals"] == [
        {
            "exam_slug": "ssc-cgl",
            "exam_name": "SSC Combined Graduate Level",
            "stage_slug": "tier-1",
            "stage_name": "Tier 1",
            "target_year": 2027,
            "preparation_level": "beginner",
            "goal": "Clear Tier 1 on the first attempt",
            "is_primary": True,
        }
    ]


async def test_a_stage_from_another_exam_is_refused(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    # "prelims" exists for BPSC, not for SSC CGL: clients can't mix exam and stage.
    response = await client.put(
        f"{GOALS}/ssc-cgl",
        headers=bearer(student),
        json={"stage_slug": "prelims", "target_year": 2027, "preparation_level": "beginner"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "stage_not_found"


async def test_unknown_or_inactive_exams_are_refused(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    response = await client.put(
        f"{GOALS}/not-an-exam",
        headers=bearer(student),
        json={"target_year": 2027, "preparation_level": "beginner"},
    )
    assert response.status_code == 404


async def test_one_primary_goal_at_a_time(client: AsyncClient, student: dict[str, Any]) -> None:
    body = {"target_year": 2027, "preparation_level": "intermediate", "is_primary": True}
    await client.put(f"{GOALS}/ssc-cgl", headers=bearer(student), json=body)
    goals = (await client.put(f"{GOALS}/bpsc", headers=bearer(student), json=body)).json()
    assert {g["exam_slug"]: g["is_primary"] for g in goals} == {"bpsc": True, "ssc-cgl": False}


async def test_concurrent_primary_switches_leave_exactly_one_primary(
    client: AsyncClient, student: dict[str, Any], session_factory: async_sessionmaker[AsyncSession]
) -> None:
    body = {"target_year": 2027, "preparation_level": "advanced", "is_primary": True}
    exams = ["ssc-cgl", "bpsc", "uppsc", "ibps-po", "railway-ntpc"]
    responses = await asyncio.gather(
        *(client.put(f"{GOALS}/{e}", headers=bearer(student), json=body) for e in exams)
    )
    assert [r.status_code for r in responses] == [200] * 5
    async with session_factory() as session:
        primaries = await session.scalar(
            select(func.count()).select_from(UserExamGoal).where(UserExamGoal.is_primary)
        )
    assert primaries == 1


async def test_goal_limit_and_delete(client: AsyncClient, student: dict[str, Any]) -> None:
    body = {"target_year": 2027, "preparation_level": "beginner"}
    for exam in ["ssc-cgl", "ssc-chsl", "bpsc", "uppsc", "ibps-po"]:
        assert (
            await client.put(f"{GOALS}/{exam}", headers=bearer(student), json=body)
        ).status_code == 200
    sixth = await client.put(f"{GOALS}/sbi-po", headers=bearer(student), json=body)
    assert sixth.status_code == 409
    assert (await client.delete(f"{GOALS}/bpsc", headers=bearer(student))).status_code == 204
    assert (await client.delete(f"{GOALS}/bpsc", headers=bearer(student))).status_code == 404
    assert len((await client.get(GOALS, headers=bearer(student))).json()) == 4


async def test_tour_flag_is_remembered_and_can_be_reset(
    client: AsyncClient, student: dict[str, Any]
) -> None:
    me = await client.get("/api/v1/auth/me", headers=bearer(student))
    assert me.json()["tour_completed"] is False
    done = await client.put(
        "/api/v1/users/me/tour", headers=bearer(student), json={"completed": True}
    )
    assert done.status_code == 200
    assert done.json()["tour_completed"] is True
    again = await client.put(
        "/api/v1/users/me/tour", headers=bearer(student), json={"completed": True}
    )
    assert again.json()["tour_completed"] is True  # idempotent
    reset = await client.put(
        "/api/v1/users/me/tour", headers=bearer(student), json={"completed": False}
    )
    assert reset.json()["tour_completed"] is False
    bad = await client.put("/api/v1/users/me/tour", headers=bearer(student), json={})
    assert bad.status_code == 422
