"""People and roles for administrators (Phase 18): finding accounts, changing a role, suspending and
restoring, adding staff, and every rule that stops an administrator locking everyone out."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.identity.models import AuthSession, Role, User, UserStatus
from app.platform.outbox.models import OutboxEvent
from tests.helpers import STRONG_PASSWORD, bearer, register_and_activate, unique_email
from tests.integration.conftest import Mailbox

Sessions = async_sessionmaker[AsyncSession]
USERS = "/api/v1/admin/users"
STAFF = "/api/v1/admin/staff"
NewPerson = Callable[..., Awaitable[dict[str, Any]]]


@pytest.fixture
async def person(client: AsyncClient, mailbox: Mailbox) -> NewPerson:
    async def make(prefix: str = "person", name: str = "Test Aspirant") -> dict[str, Any]:
        return await register_and_activate(client, mailbox, unique_email(prefix), full_name=name)

    return make


async def second_admin(app: FastAPI, client: AsyncClient, mailbox: Mailbox) -> dict[str, Any]:
    email = unique_email("admin2")
    tokens = await register_and_activate(client, mailbox, email)
    await app.state.identity.grant_role(email, "Admin Two", Role.ADMIN)
    return tokens


async def row(sessions: Sessions, tokens: dict[str, Any]) -> User:
    async with sessions() as session:
        user = await session.scalar(select(User).where(User.email == tokens["user"]["email"]))
    assert user is not None
    return user


def code_of(response: Any) -> str:
    return str(response.json()["error"]["code"])


def role_body(role: str, reason: str = "because") -> dict[str, str]:
    return {"role": role, "reason": reason}


# ── finding people ──────────────────────────────────────────────────────────────────────────────


async def test_staff_can_find_people_by_part_of_a_name_or_email_role_and_state(
    client: AsyncClient, staff: dict[str, Any], person: NewPerson, session_factory: Sessions
) -> None:
    h = bearer(staff)
    zed = await person("zedmail", "Zed Quillfeather")
    amy = await person("amymail", "Amy Quillfeather")
    await person("other", "Someone Else")

    by_name = (await client.get(USERS, headers=h, params={"q": "quillfeather"})).json()["items"]
    assert {u["email"] for u in by_name} == {zed["user"]["email"], amy["user"]["email"]}
    by_email = (await client.get(USERS, headers=h, params={"q": "ZEDMAIL"})).json()["items"]
    assert [u["email"] for u in by_email] == [zed["user"]["email"]]
    assert by_email[0]["full_name"] == "Zed Quillfeather"
    assert by_email[0]["role"] == "student" and by_email[0]["status"] == "active"
    assert by_email[0]["email_verified"] is True

    # A % or _ typed in the search is text, not a wildcard.
    assert (await client.get(USERS, headers=h, params={"q": "100%"})).json()["items"] == []
    assert (await client.get(USERS, headers=h, params={"q": "_"})).json()["items"] == []

    admins = (await client.get(USERS, headers=h, params={"role": "admin"})).json()["items"]
    assert [u["email"] for u in admins] == [staff["user"]["email"]]
    async with session_factory() as session, session.begin():
        await session.execute(update(User).where(User.email == amy["user"]["email"]).values(status="suspended"))
    suspended = (await client.get(USERS, headers=h, params={"status": "suspended"})).json()["items"]
    assert [u["email"] for u in suspended] == [amy["user"]["email"]]
    assert (await client.get(USERS, headers=h, params={"role": "nonsense"})).status_code == 422


async def test_the_people_list_is_newest_first_in_pages(
    client: AsyncClient, staff: dict[str, Any], person: NewPerson
) -> None:
    h = bearer(staff)
    made = [await person("page") for _ in range(3)]
    first = (await client.get(USERS, headers=h, params={"limit": 2, "q": "page-"})).json()
    assert [u["email"] for u in first["items"]] == [made[2]["user"]["email"], made[1]["user"]["email"]]
    assert first["has_more"] is True
    rest = (await client.get(USERS, headers=h, params={"limit": 2, "q": "page-", "cursor": first["next_cursor"]})).json()
    assert [u["email"] for u in rest["items"]] == [made[0]["user"]["email"]] and rest["has_more"] is False


# ── changing a role ─────────────────────────────────────────────────────────────────────────────


async def test_a_role_change_takes_effect_at_once_and_is_explained(
    client: AsyncClient, staff: dict[str, Any], person: NewPerson, session_factory: Sessions
) -> None:
    learner = await person("promote")
    uid = (await row(session_factory, learner)).id
    assert (await client.get("/api/v1/admin/exams", headers=bearer(learner))).status_code == 403

    changed = await client.post(f"{USERS}/{uid}/role", headers=bearer(staff), json=role_body("content_editor", "joins the content team"))
    assert changed.status_code == 200, changed.text
    assert changed.json()["role"] == "content_editor" and changed.json()["id"] == str(uid)
    # The person's existing sign-in now opens the staff screens: the role is read from the database.
    assert (await client.get("/api/v1/admin/exams", headers=bearer(learner))).status_code == 200
    assert (await client.get(USERS, headers=bearer(learner))).status_code == 403  # but not administrator ones

    back = await client.post(f"{USERS}/{uid}/role", headers=bearer(staff), json=role_body("student", "left the team"))
    assert back.json()["role"] == "student"
    assert (await client.get("/api/v1/admin/exams", headers=bearer(learner))).status_code == 403


async def test_a_role_change_is_refused_when_it_would_be_a_mistake(
    client: AsyncClient, app: FastAPI, staff: dict[str, Any], person: NewPerson, mailbox: Mailbox, session_factory: Sessions
) -> None:
    h = bearer(staff)
    learner = await person("refuse")
    uid = (await row(session_factory, learner)).id
    me = (await row(session_factory, staff)).id

    own = await client.post(f"{USERS}/{me}/role", headers=h, json=role_body("student"))
    assert (own.status_code, code_of(own)) == (409, "cannot_change_own_role")
    same = await client.post(f"{USERS}/{uid}/role", headers=h, json=role_body("student"))
    assert (same.status_code, code_of(same)) == (409, "role_unchanged")
    missing = await client.post(f"{USERS}/{uuid.uuid4()}/role", headers=h, json=role_body("admin"))
    assert (missing.status_code, code_of(missing)) == (404, "user_not_found")
    for bad in ({"role": "admin"}, {"role": "admin", "reason": ""}, {"role": "admin", "reason": "   "},
                {"role": "admin", "reason": "x" * 201}, {"role": "wizard", "reason": "x"}, {"role": "admin", "reason": "x", "extra": 1}):
        assert (await client.post(f"{USERS}/{uid}/role", headers=h, json=bad)).status_code == 422, bad

    async with session_factory() as session, session.begin():  # an anonymised account stays as it is
        await session.execute(update(User).where(User.id == uid).values(status="anonymized"))
    gone = await client.post(f"{USERS}/{uid}/role", headers=h, json=role_body("content_editor"))
    assert (gone.status_code, code_of(gone)) == (409, "account_anonymized")
    assert (await row(session_factory, learner)).role == "student"


async def test_two_administrators_demoting_each_other_never_leave_none(
    client: AsyncClient, app: FastAPI, staff: dict[str, Any], mailbox: Mailbox, session_factory: Sessions
) -> None:
    other = await second_admin(app, client, mailbox)
    a, b = (await row(session_factory, staff)).id, (await row(session_factory, other)).id
    first, second = await asyncio.gather(
        client.post(f"{USERS}/{b}/role", headers=bearer(staff), json=role_body("student", "swap")),
        client.post(f"{USERS}/{a}/role", headers=bearer(other), json=role_body("student", "swap")),
    )
    assert sorted([first.status_code, second.status_code])[0] == 200 and not (first.status_code == second.status_code == 200)
    async with session_factory() as session:
        admins = await session.scalar(select(func.count()).where(User.role == "admin", User.status == "active"))
    assert admins == 1  # exactly one stays; the other request was refused
    loser = second if first.status_code == 200 else first
    assert loser.status_code in (403, 409)
    if loser.status_code == 409:
        assert code_of(loser) == "last_admin"


# ── suspending and restoring ────────────────────────────────────────────────────────────────────


async def test_a_suspended_account_is_shut_out_at_once_and_a_restored_one_signs_in_again(
    client: AsyncClient, staff: dict[str, Any], person: NewPerson, session_factory: Sessions
) -> None:
    learner = await person("suspend")
    email, uid = learner["user"]["email"], (await row(session_factory, learner)).id
    assert (await client.get("/api/v1/users/me", headers=bearer(learner))).status_code == 200

    done = await client.post(f"{USERS}/{uid}/status", headers=bearer(staff), json={"status": "suspended", "reason": "asked to close"})
    assert done.status_code == 200 and done.json()["status"] == "suspended"
    assert (await client.get("/api/v1/users/me", headers=bearer(learner))).status_code == 401  # the next request
    refresh = await client.post("/api/v1/auth/refresh", json={"refresh_token": learner["refresh_token"]})
    assert refresh.status_code == 401
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD})
    assert (login.status_code, code_of(login)) == (403, "account_suspended")
    async with session_factory() as session:
        live = await session.scalar(select(func.count()).where(AuthSession.user_id == uid, AuthSession.revoked_at.is_(None)))
    assert live == 0  # their sessions were ended

    back = await client.post(f"{USERS}/{uid}/status", headers=bearer(staff), json={"status": "active", "reason": "mistake"})
    assert back.status_code == 200 and back.json()["status"] == "active"
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD})
    assert login.status_code == 200, login.text
    assert (await client.get("/api/v1/users/me", headers=bearer(login.json()))).status_code == 200


async def test_a_status_change_is_refused_when_it_would_be_a_mistake(
    client: AsyncClient, staff: dict[str, Any], person: NewPerson, session_factory: Sessions
) -> None:
    h = bearer(staff)
    learner = await person("status")
    uid = (await row(session_factory, learner)).id
    me = (await row(session_factory, staff)).id
    own = await client.post(f"{USERS}/{me}/status", headers=h, json={"status": "suspended", "reason": "x"})
    assert (own.status_code, code_of(own)) == (409, "cannot_suspend_self")
    same = await client.post(f"{USERS}/{uid}/status", headers=h, json={"status": "active", "reason": "x"})
    assert (same.status_code, code_of(same)) == (409, "status_unchanged")
    for wanted in ("pending_verification", "anonymized"):  # not a staff decision
        refused = await client.post(f"{USERS}/{uid}/status", headers=h, json={"status": wanted, "reason": "x"})
        assert (refused.status_code, code_of(refused)) == (409, "status_not_changeable"), wanted
    missing = await client.post(f"{USERS}/{uuid.uuid4()}/status", headers=h, json={"status": "suspended", "reason": "x"})
    assert (missing.status_code, code_of(missing)) == (404, "user_not_found")
    for bad in ({"status": "suspended"}, {"status": "suspended", "reason": " "}, {"status": "gone", "reason": "x"}):
        assert (await client.post(f"{USERS}/{uid}/status", headers=h, json=bad)).status_code == 422, bad

    for state in ("pending_verification", "anonymized"):  # and those accounts cannot be moved by staff
        async with session_factory() as session, session.begin():
            await session.execute(update(User).where(User.id == uid).values(status=state))
        refused = await client.post(f"{USERS}/{uid}/status", headers=h, json={"status": "suspended", "reason": "x"})
        assert (refused.status_code, code_of(refused)) == (409, "status_not_changeable"), state


async def test_two_administrators_suspending_each_other_never_leave_none(
    client: AsyncClient, app: FastAPI, staff: dict[str, Any], mailbox: Mailbox, session_factory: Sessions
) -> None:
    other = await second_admin(app, client, mailbox)
    a, b = (await row(session_factory, staff)).id, (await row(session_factory, other)).id
    first, second = await asyncio.gather(
        client.post(f"{USERS}/{b}/status", headers=bearer(staff), json={"status": "suspended", "reason": "swap"}),
        client.post(f"{USERS}/{a}/status", headers=bearer(other), json={"status": "suspended", "reason": "swap"}),
    )
    assert not (first.status_code == second.status_code == 200)
    async with session_factory() as session:
        admins = await session.scalar(select(func.count()).where(User.role == "admin", User.status == "active"))
    assert admins == 1


# ── adding staff ────────────────────────────────────────────────────────────────────────────────


async def test_new_staff_get_an_email_to_set_a_password_and_can_then_work(
    client: AsyncClient, staff: dict[str, Any], mailbox: Mailbox, session_factory: Sessions
) -> None:
    email = unique_email("newhire").upper()  # stored lower-case
    made = await client.post(STAFF, headers=bearer(staff), json={"email": email, "full_name": "  Tara Newhire ", "role": "content_editor"})
    assert made.status_code == 201, made.text
    body = made.json()
    assert (body["email"], body["full_name"], body["role"], body["status"], body["email_verified"]) == (
        email.lower(), "Tara Newhire", "content_editor", "pending_verification", False)
    async with session_factory() as session:
        event = await session.scalar(select(OutboxEvent).where(OutboxEvent.event_type == "identity.verification_email_requested", OutboxEvent.aggregate_id == body["id"]))
    assert event is not None

    await mailbox.deliver()  # what the worker does
    activated = await client.post("/api/v1/auth/set-password", json={"token": mailbox.last_token(email.lower()), "password": STRONG_PASSWORD})
    assert activated.status_code == 200, activated.text
    hire = activated.json()
    assert hire["user"]["role"] == "content_editor"
    assert (await client.get("/api/v1/admin/exams", headers=bearer(hire))).status_code == 200  # an editor...
    assert (await client.get(USERS, headers=bearer(hire))).status_code == 403  # ...not an administrator


async def test_adding_staff_never_changes_someone_who_already_has_an_account(
    client: AsyncClient, staff: dict[str, Any], person: NewPerson, session_factory: Sessions
) -> None:
    h = bearer(staff)
    learner = await person("exists")
    email = learner["user"]["email"]
    taken = await client.post(STAFF, headers=h, json={"email": email.upper(), "full_name": "Someone", "role": "admin"})
    assert (taken.status_code, code_of(taken)) == (409, "email_taken")
    assert (await row(session_factory, learner)).role == "student"
    for bad in ({"email": "nobody@example.com", "full_name": "N", "role": "student"},
                {"email": "not-an-email", "full_name": "N", "role": "admin"},
                {"email": "n@example.com", "full_name": "   ", "role": "admin"},
                {"email": "n@example.com", "full_name": "N"},
                {"email": "n@example.com", "full_name": "N", "role": "admin", "extra": 1}):
        assert (await client.post(STAFF, headers=h, json=bad)).status_code == 422, bad


# ── who may use it ──────────────────────────────────────────────────────────────────────────────


async def test_only_administrators_can_use_the_people_routes(
    client: AsyncClient, staff: dict[str, Any], editor: dict[str, Any], student: dict[str, Any]
) -> None:
    some = uuid.uuid4()
    calls = (
        ("GET", USERS, None),
        ("POST", f"{USERS}/{some}/role", role_body("admin")),
        ("POST", f"{USERS}/{some}/status", {"status": "suspended", "reason": "x"}),
        ("POST", STAFF, {"email": "x@example.com", "full_name": "X", "role": "admin"}),
    )
    for method, path, payload in calls:
        assert (await client.request(method, path, json=payload)).status_code == 401, (method, path)
        assert (await client.request(method, path, headers=bearer(student), json=payload)).status_code == 403, (method, path)
        assert (await client.request(method, path, headers=bearer(editor), json=payload)).status_code == 403, (method, path)
    assert (await client.get(USERS, headers=bearer(staff))).status_code == 200
