"""Authorisation, tried for real on every route (phase 21 security pass).

`test_route_policies` reads the dependency list of each route. This sends actual requests, so it
also catches what a list cannot: an auth check that runs after body validation (a 422 would leak
that the route exists and what it expects), or a route whose guard is there but is bypassed.

For every /api/v1 route that is not public:
  * a request with no token is 401, never a 422 or a 404;
  * a student is 403 on every /admin route;
  * a content editor is 403 on every administrator-only prefix.
Bodies are deliberately empty or wrong, and ids are made up: the guard must answer first.
"""

import re
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from httpx import AsyncClient

from tests.helpers import bearer
from tests.unit.test_route_policies import ADMIN_ONLY_PREFIXES, PUBLIC_ROUTES

pytestmark = pytest.mark.usefixtures("seeded")
_PARAM = re.compile(r"\{[^}]+\}")


def routes_of(app: FastAPI) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if not context.path or not context.path.startswith("/api/v1") or not isinstance(route, APIRoute):
            continue
        found.extend((method, context.path) for method in sorted(context.methods or set()) if method != "HEAD")
    return found


async def call(client: AsyncClient, method: str, path: str, headers: dict[str, str] | None = None) -> int:
    url = _PARAM.sub(lambda _: str(uuid.uuid4()), path)
    body: dict[str, Any] = {"unexpected": True}
    response = await client.request(method, url, headers=headers or {}, json=body if method in ("POST", "PUT", "PATCH") else None)
    return response.status_code


async def test_no_token_means_401_on_every_route_that_is_not_public(app: FastAPI, client: AsyncClient) -> None:
    wrong = []
    checked = 0
    for method, path in routes_of(app):
        if (method, path) in PUBLIC_ROUTES:
            continue
        checked += 1
        status = await call(client, method, path)
        if status != 401:
            wrong.append(f"{method} {path} -> {status}")
    assert checked > 200
    assert wrong == []


async def test_a_student_is_refused_on_every_admin_route(
    app: FastAPI, client: AsyncClient, student: dict[str, Any]
) -> None:
    wrong = []
    checked = 0
    for method, path in routes_of(app):
        if not path.startswith("/api/v1/admin"):
            continue
        checked += 1
        status = await call(client, method, path, bearer(student))
        if status != 403:
            wrong.append(f"{method} {path} -> {status}")
    assert checked > 100
    assert wrong == []


async def test_a_content_editor_is_refused_on_every_administrator_only_route(
    app: FastAPI, client: AsyncClient, editor: dict[str, Any]
) -> None:
    wrong = []
    checked = 0
    for method, path in routes_of(app):
        if not path.startswith(ADMIN_ONLY_PREFIXES):
            continue
        checked += 1
        status = await call(client, method, path, bearer(editor))
        if status != 403:
            wrong.append(f"{method} {path} -> {status}")
    assert checked > 25
    assert wrong == []


async def test_an_editor_reaches_the_editing_routes_and_a_student_does_not(
    app: FastAPI, client: AsyncClient, editor: dict[str, Any], student: dict[str, Any]
) -> None:
    """The guard is not simply 'deny everyone': staff routes open for the right role."""
    assert (await client.get("/api/v1/admin/current-affairs", headers=bearer(editor))).status_code == 200
    assert (await client.get("/api/v1/admin/current-affairs", headers=bearer(student))).status_code == 403
    assert (await client.get("/api/v1/admin/dashboard/stats", headers=bearer(editor))).status_code == 200
