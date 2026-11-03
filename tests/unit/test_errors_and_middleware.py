from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field

from app.api.middleware import RequestContextMiddleware
from app.core.errors import ConflictError, RateLimitedError, install_exception_handlers
from app.core.ids import uuid7

LEAKY_MESSAGE = "SELECT password_hash FROM users WHERE email='a@b.c' -- hunter2"


class SignupBody(BaseModel):
    email: str
    password: str = Field(min_length=12)


def build_app() -> FastAPI:
    app = FastAPI()
    install_exception_handlers(app)
    app.add_middleware(RequestContextMiddleware, metrics_enabled=False)

    @app.post("/signup")
    async def signup(body: SignupBody) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/conflict")
    async def conflict() -> None:
        raise ConflictError(
            "You already own this product.", details={"product": "SSC_CGL_COMBO_2027"}
        )

    @app.get("/limited")
    async def limited() -> None:
        raise RateLimitedError(headers={"Retry-After": "7"})

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError(LEAKY_MESSAGE)

    @app.get("/files/{token}")
    async def file(token: str) -> None:
        raise RuntimeError("storage failed")

    return app


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=build_app(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def test_app_errors_use_the_envelope_with_request_id(client: AsyncClient) -> None:
    response = await client.get("/conflict")
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "conflict"
    assert error["message"] == "You already own this product."
    assert error["details"] == {"product": "SSC_CGL_COMBO_2027"}
    assert error["request_id"] == response.headers["X-Request-ID"]


async def test_validation_errors_never_echo_submitted_values(client: AsyncClient) -> None:
    secret_password = "tooshort"
    response = await client.post("/signup", json={"email": "a@b.c", "password": secret_password})
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"][0]["loc"] == ["body", "password"]
    assert secret_password not in response.text


async def test_unhandled_exceptions_return_generic_500_without_internals(
    client: AsyncClient,
) -> None:
    response = await client.get("/boom")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "hunter2" not in response.text
    assert "SELECT" not in response.text
    assert response.headers["X-Request-ID"]


async def test_unknown_routes_and_methods_use_the_envelope(client: AsyncClient) -> None:
    missing = await client.get("/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    wrong_method = await client.get("/signup")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"]["code"] == "method_not_allowed"


async def test_error_headers_are_preserved(client: AsyncClient) -> None:
    response = await client.get("/limited")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "7"


async def test_well_formed_incoming_request_id_is_echoed(client: AsyncClient) -> None:
    incoming = str(uuid7())
    response = await client.get("/conflict", headers={"X-Request-ID": incoming})
    assert response.headers["X-Request-ID"] == incoming
    assert response.json()["error"]["request_id"] == incoming


@pytest.mark.parametrize("bad_id", ["short", "has space in it", "x" * 65, 'abc<script>{}"quote'])
async def test_malformed_request_ids_are_replaced(client: AsyncClient, bad_id: str) -> None:
    response = await client.get("/conflict", headers={"X-Request-ID": bad_id})
    assert response.headers["X-Request-ID"] != bad_id


async def test_a_crash_is_logged_by_route_template_never_with_a_signed_link_in_it(
    client: AsyncClient,
) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        await client.get("/files/SIGNED-TOKEN-1234567890")
    crashed = [entry for entry in logs if entry["event"] == "http.unhandled_exception"]
    assert [entry["path"] for entry in crashed] == ["/files/{token}"]
    assert "SIGNED-TOKEN" not in str(logs)


async def test_metrics_need_the_token_when_one_is_set_and_say_nothing_otherwise() -> None:
    from types import SimpleNamespace

    from pydantic import SecretStr

    from app.api.metrics import metrics_endpoint

    app = FastAPI()
    app.add_route("/metrics", metrics_endpoint)
    app.state.settings = SimpleNamespace(METRICS_TOKEN=SecretStr("scrape-secret"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        assert (await http.get("/metrics")).status_code == 404
        assert (await http.get("/metrics", headers={"Authorization": "Bearer wrong"})).status_code == 404
        assert (await http.get("/metrics", headers={"Authorization": "Basic scrape-secret"})).status_code == 404
        ok = await http.get("/metrics", headers={"Authorization": "Bearer scrape-secret"})
        assert ok.status_code == 200 and "shikshag_http_requests_total" in ok.text
        app.state.settings = SimpleNamespace(METRICS_TOKEN=None)  # local development: open
        assert (await http.get("/metrics")).status_code == 200
