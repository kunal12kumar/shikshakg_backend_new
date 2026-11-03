"""Shared test configuration.

Unit tests need nothing running. Integration tests (tests/integration) need PostgreSQL and
Redis: `docker compose up -d db redis`. Tests never read the developer's `.env`.
"""

import asyncio
import os
import sys

import pytest

from app.core.config import Settings

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://shikshag:shikshag@localhost:5442/shikshag_test"
)
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6390/15")
TEST_JWT_SECRET = "test-only-jwt-secret-never-used-outside-the-test-suite-0123456789"


if sys.platform == "win32":
    # psycopg's async mode cannot run on Windows' default Proactor event loop.
    def pytest_asyncio_loop_factories(
        config: pytest.Config, item: pytest.Item
    ) -> dict[str, object]:
        return {"selector": asyncio.SelectorEventLoop}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.integration)


# A deployed (staging or production) configuration that passes every launch gate. Tests that
# need a deployed Settings start from this and change the one thing they are about.
SAFE_DEPLOYED: dict[str, object] = {
    "DATABASE_URL": TEST_DATABASE_URL + "?sslmode=require",
    "REDIS_URL": "rediss://:token@cache.example:6379/0",
    "JWT_SECRET_KEY": "k9Zq4vLm" * 8,
    "EMAIL_PROVIDER": "resend",
    "RESEND_API_KEY": "re_test_key",
    "FRONTEND_URL": "https://shikshag.example",
    "CORS_ORIGINS": "https://shikshag.example,https://admin.shikshag.example",
    "TRUSTED_PROXY_HOPS": 1,
    "CLAMAV_HOST": "clamav",
    "UPLOAD_SCAN_REQUIRED": True,
    "STORAGE_BACKEND": "s3",
    "STORAGE_S3_BUCKET": "shikshag-test-bucket",
    "METRICS_TOKEN": "m" * 24,
    "RAZORPAY_KEY_ID": "rzp_live_abcdef123456",
    "RAZORPAY_KEY_SECRET": "s" * 24,
    "RAZORPAY_WEBHOOK_SECRET": "w" * 24,
}


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "ENV": "test",
        "DATABASE_URL": TEST_DATABASE_URL,
        "REDIS_URL": TEST_REDIS_URL,
        "JWT_SECRET_KEY": TEST_JWT_SECRET,
        "LOG_JSON": False,
        "LOG_LEVEL": "WARNING",
        # Tests make many requests from one address; the baseline limit has its own tests.
        "BASELINE_LIMIT_PER_TOKEN": 0,
        "BASELINE_LIMIT_PER_IP": 0,
        "AWS_ACCESS_KEY_ID": None,
        "AWS_SECRET_ACCESS_KEY": None,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


@pytest.fixture(scope="session")
def settings() -> Settings:
    return make_settings()
