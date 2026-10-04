"""The action log (Phase 18): what staff did appears with who and when, filters and paging work, a day
means an India day, an operator's own action has no actor, and nothing secret is ever shown."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time import utcnow
from app.modules.examevents.service import today_ist
from app.modules.identity.models import User
from app.platform.audit import AdminAuditLog, record_admin_action
from tests.helpers import bearer

Sessions = async_sessionmaker[AsyncSession]
LOG = "/api/v1/admin/action-log"


async def items(client: AsyncClient, staff: dict[str, Any], **params: Any) -> list[dict[str, Any]]:
    response = await client.get(LOG, headers=bearer(staff), params=params)
    assert response.status_code == 200, response.text
    out: list[dict[str, Any]] = response.json()["items"]
    return out


async def user_id(sessions: Sessions, tokens: dict[str, Any]) -> uuid.UUID:
    async with sessions() as session:
        found = await session.scalar(select(User.id).where(User.email == tokens["user"]["email"]))
    assert found is not None
    return found


async def log(sessions: Sessions, **kw: Any) -> None:
    async with sessions() as session, session.begin():
        await record_admin_action(session, **kw)


# ── what appears ────────────────────────────────────────────────────────────────────────────────


async def test_staff_changes_appear_with_who_what_and_the_values_before_and_after(
    client: AsyncClient, staff: dict[str, Any], student: dict[str, Any], session_factory: Sessions
) -> None:
    uid = await user_id(session_factory, student)
    await client.post(f"/api/v1/admin/users/{uid}/role", headers=bearer(staff), json={"role": "content_editor", "reason": "joins the team"})
    await client.post(f"/api/v1/admin/users/{uid}/status", headers=bearer(staff), json={"status": "suspended", "reason": "asked"})

    rows = await items(client, staff)
    first, second = rows[0], rows[1]  # newest first
    assert (first["action"], first["entity_type"], first["entity_id"]) == ("users.suspended", "user", str(uid))
    assert (first["before"], first["after"]) == ({"status": "active"}, {"status": "suspended", "reason": "asked"})
    assert second["action"] == "users.role_changed"
    assert (second["before"], second["after"]) == ({"role": "student"}, {"role": "content_editor", "reason": "joins the team"})
    assert first["actor_email"] == staff["user"]["email"]
    assert datetime.fromisoformat(first["at"]) > utcnow() - timedelta(minutes=5)
    assert uuid.UUID(first["id"])


async def test_an_action_by_an_operator_command_has_no_actor(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await log(session_factory, actor_user_id=None, action="user.role_granted", entity_type="user", entity_id="abc", after={"role": "admin"})
    [row] = await items(client, staff, action_prefix="user.role_granted", entity_id="abc")
    assert row["actor_email"] is None and row["after"] == {"role": "admin"}


# ── filters and paging ──────────────────────────────────────────────────────────────────────────


async def test_the_log_can_be_filtered_by_person_action_entity_and_day(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], session_factory: Sessions
) -> None:
    admin_id, editor_id = await user_id(session_factory, staff), await user_id(session_factory, editor)
    await log(session_factory, actor_user_id=admin_id, action="courses.course_updated", entity_type="course", entity_id="c1", after={"x": 1})
    await log(session_factory, actor_user_id=editor_id, action="commerce.product_updated", entity_type="product", entity_id="p1")
    await log(session_factory, actor_user_id=editor_id, action="commerce_extra.thing", entity_type="product", entity_id="p2")

    mine = await items(client, staff, actor_email=editor["user"]["email"].upper())
    assert {r["entity_id"] for r in mine} == {"p1", "p2"} and all(r["actor_email"] == editor["user"]["email"] for r in mine)
    assert {r["entity_id"] for r in await items(client, staff, actor_email="@example")} >= {"c1", "p1", "p2"}
    assert {r["entity_id"] for r in await items(client, staff, action_prefix="commerce.")} == {"p1"}  # a prefix, and the dot counts
    assert {r["entity_id"] for r in await items(client, staff, action_prefix="commerce")} == {"p1", "p2"}
    assert await items(client, staff, action_prefix="100%") == []  # % is text, not a wildcard
    assert {r["entity_id"] for r in await items(client, staff, entity_type="course")} == {"c1"}
    assert [r["action"] for r in await items(client, staff, entity_id="p2")] == ["commerce_extra.thing"]

    today = today_ist()
    tomorrow, yesterday = today + timedelta(days=1), today - timedelta(days=1)
    assert {r["entity_id"] for r in await items(client, staff, entity_type="product", **{"from": today.isoformat(), "to": today.isoformat()})} == {"p1", "p2"}
    assert await items(client, staff, **{"from": tomorrow.isoformat()}) == []
    assert await items(client, staff, entity_type="product", to=yesterday.isoformat()) == []
    bad = await client.get(LOG, headers=bearer(staff), params={"from": tomorrow.isoformat(), "to": yesterday.isoformat()})
    assert (bad.status_code, bad.json()["error"]["code"]) == (400, "invalid_range")
    assert (await client.get(LOG, headers=bearer(staff), params={"from": "not-a-date"})).status_code == 422


async def test_a_day_is_an_india_day(client: AsyncClient, staff: dict[str, Any], session_factory: Sessions) -> None:
    day = today_ist() - timedelta(days=10)
    # 18:40 UTC the evening before is 00:10 on `day` in India; 18:20 UTC is 23:50 the day before.
    inside = datetime.combine(day - timedelta(days=1), datetime.min.time(), tzinfo=UTC).replace(hour=18, minute=40)
    outside = inside.replace(minute=20)
    async with session_factory() as session, session.begin():
        for entity, moment in (("inside", inside), ("outside", outside)):
            session.add(AdminAuditLog(actor_user_id=None, action="test.day", entity_type="day_test", entity_id=entity, created_at=moment))
    got = await items(client, staff, entity_type="day_test", **{"from": day.isoformat(), "to": day.isoformat()})
    assert [r["entity_id"] for r in got] == ["inside"]


async def test_the_log_is_newest_first_in_pages(client: AsyncClient, staff: dict[str, Any], session_factory: Sessions) -> None:
    for n in range(5):
        await log(session_factory, actor_user_id=None, action="test.paged", entity_type="paged", entity_id=f"e{n}")
    first = (await client.get(LOG, headers=bearer(staff), params={"entity_type": "paged", "limit": 2})).json()
    assert [r["entity_id"] for r in first["items"]] == ["e4", "e3"] and first["has_more"]
    second = (await client.get(LOG, headers=bearer(staff), params={"entity_type": "paged", "limit": 2, "cursor": first["next_cursor"]})).json()
    third = (await client.get(LOG, headers=bearer(staff), params={"entity_type": "paged", "limit": 2, "cursor": second["next_cursor"]})).json()
    assert [r["entity_id"] for r in second["items"]] == ["e2", "e1"] and [r["entity_id"] for r in third["items"]] == ["e0"]
    assert third["has_more"] is False
    assert (await client.get(LOG, headers=bearer(staff), params={"cursor": "junk"})).status_code == 400


# ── nothing secret ──────────────────────────────────────────────────────────────────────────────


async def test_secrets_are_hidden_when_written_and_again_when_read(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await log(
        session_factory,
        actor_user_id=None,
        action="test.secret",
        entity_type="secret_written",
        entity_id="a",
        before={"password": "old"},
        after={"refresh_token": "r", "nested": {"api_key": "k", "fine": 1}, "max_job_output_tokens": 5},
    )
    async with session_factory() as session:  # what is stored never held the secret
        stored = await session.scalar(select(AdminAuditLog).where(AdminAuditLog.entity_type == "secret_written"))
    assert stored is not None
    assert stored.before == {"password": "[hidden]"}
    assert stored.after == {"refresh_token": "[hidden]", "nested": {"api_key": "[hidden]", "fine": 1}, "max_job_output_tokens": 5}

    # An older row written before the rule, straight into the table, is still hidden on the way out.
    async with session_factory() as session, session.begin():
        session.add(AdminAuditLog(actor_user_id=None, action="test.old", entity_type="secret_old", entity_id="b", after={"password": "plain", "ok": "yes"}))
    [row] = await items(client, staff, entity_type="secret_old")
    assert row["after"] == {"password": "[hidden]", "ok": "yes"}
    assert "plain" not in str(await items(client, staff, entity_type="secret_old"))


async def test_only_administrators_can_read_the_log(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    assert (await client.get(LOG)).status_code == 401
    assert (await client.get(LOG, headers=bearer(student))).status_code == 403
    assert (await client.get(LOG, headers=bearer(editor))).status_code == 403
    assert (await client.get(LOG, headers=bearer(staff))).status_code == 200



async def test_the_entity_types_are_the_ones_the_log_really_has(
    client: AsyncClient, staff: dict[str, Any], session_factory: Sessions
) -> None:
    await log(session_factory, actor_user_id=None, action="x.y", entity_type="zebra_thing", entity_id="1")
    await log(session_factory, actor_user_id=None, action="x.y", entity_type="alpha_thing", entity_id="1")
    await log(session_factory, actor_user_id=None, action="x.y", entity_type="alpha_thing", entity_id="2")
    types = (await client.get(f"{LOG}/entity-types", headers=bearer(staff))).json()
    assert types == sorted(set(types)) and {"alpha_thing", "zebra_thing", "user"} <= set(types)
    assert types.count("alpha_thing") == 1
    assert (await client.get(f"{LOG}/entity-types")).status_code == 401
