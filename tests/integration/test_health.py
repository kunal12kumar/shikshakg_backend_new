from collections.abc import AsyncIterator

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.core.config import Settings
from app.main import create_app


async def test_live(client: AsyncClient) -> None:
    response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Request-ID"]


async def test_ready_checks_database_and_redis(client: AsyncClient) -> None:
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": "ok", "redis": "ok"}}


@pytest.fixture
async def client_without_redis(
    settings: Settings, migrated_database: str
) -> AsyncIterator[AsyncClient]:
    broken = settings.model_copy(update={"REDIS_URL": SecretStr("redis://127.0.0.1:1/0")})
    application = create_app(broken)
    async with LifespanManager(application):
        transport = ASGITransport(app=application, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            yield http


async def test_ready_reports_503_without_leaking_details(client_without_redis: AsyncClient) -> None:
    response = await client_without_redis.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "checks": {"database": "ok", "redis": "error"}}
    assert "Connection" not in response.text


async def test_metrics_use_full_route_templates(client: AsyncClient) -> None:
    await client.get("/health/live")
    await client.get("/api/v1/exams/some-exam")  # nested router: /api/v1 + /exams/{exam_slug}
    await client.get("/no/such/route/123")
    metrics = (await client.get("/metrics")).text
    assert 'route="/health/live"' in metrics
    assert 'route="/api/v1/exams/{exam_slug}"' in metrics
    assert 'route="unmatched"' in metrics
    assert "/no/such/route/123" not in metrics
    assert "some-exam" not in metrics
