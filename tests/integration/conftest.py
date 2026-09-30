"""Integration fixtures: a real PostgreSQL database (recreated and migrated once per session)
and a real Redis database. PostgreSQL behaviour (constraints, locks, SKIP LOCKED, ON CONFLICT)
is never mocked (plan §15)."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from psycopg import sql
from redis.asyncio import Redis
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.redis import create_redis
from app.db.session import create_engine, create_session_factory
from app.main import create_app
from app.model_registry import Base
from app.modules.catalog.seed import seed_catalog
from app.modules.identity.models import Role
from app.modules.questions.seed import seed_pyq_sharing
from tests.helpers import (
    GOOGLE_CLIENT_IDS,
    Mailbox,
    new_rsa_key,
    register_and_activate,
    unique_email,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
START_HINT = "Start them with: docker compose up -d db redis"


def _libpq_url(sqlalchemy_url: str, *, database: str | None = None) -> str:
    url = make_url(sqlalchemy_url).set(drivername="postgresql")
    if database is not None:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def migrated_database(settings: Settings) -> str:
    """Drop, recreate and migrate the test database once per session, which also proves the
    migrations apply cleanly to an empty database."""
    database_url = settings.DATABASE_URL.get_secret_value()
    name = make_url(database_url).database
    assert name, "TEST_DATABASE_URL must name a database"
    assert name.endswith("_test"), "refusing to recreate a database not named *_test"
    try:
        with psycopg.connect(
            _libpq_url(database_url, database="postgres"), autocommit=True, connect_timeout=3
        ) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    except psycopg.OperationalError as exc:
        pytest.exit(
            f"PostgreSQL is not reachable ({type(exc).__name__}). {START_HINT}", returncode=3
        )

    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")
    return database_url


@pytest.fixture
async def engine(settings: Settings, migrated_database: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(settings)
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(engine)


@pytest.fixture(autouse=True)
async def _clean_tables(engine: AsyncEngine) -> None:
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} CASCADE"))


@pytest.fixture
async def redis_client(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.REDIS_URL.get_secret_value())
    try:
        await client.flushdb()
    except Exception as exc:
        await client.aclose()
        pytest.exit(f"Redis is not reachable ({type(exc).__name__}). {START_HINT}", returncode=3)
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture(scope="session")
def google_key() -> rsa.RSAPrivateKey:
    return new_rsa_key()


@pytest.fixture
def app_settings(settings: Settings, tmp_path: Path) -> Settings:
    return settings.model_copy(
        update={
            "GOOGLE_CLIENT_ID": GOOGLE_CLIENT_IDS,
            "STORAGE_LOCAL_ROOT": str(tmp_path / "files"),  # never the repository's var/
            "PDF_ASSIST_ENABLED": False,
        }
    )


@pytest.fixture
async def app(
    app_settings: Settings,
    migrated_database: str,
    redis_client: Redis,  # flushed per test: rate limits, cooldowns and caches start empty
    google_key: rsa.RSAPrivateKey,
) -> AsyncIterator[FastAPI]:
    public_key = google_key.public_key()
    application = create_app(app_settings, google_key_resolver=lambda _token: public_key)
    async with LifespanManager(application):
        yield application


@pytest.fixture
def mailbox(session_factory: async_sessionmaker[AsyncSession], app_settings: Settings) -> Mailbox:
    return Mailbox(session_factory=session_factory, settings=app_settings)


@pytest.fixture
async def seeded(session_factory: async_sessionmaker[AsyncSession]) -> None:
    await seed_catalog(session_factory)
    await seed_pyq_sharing(session_factory)


@pytest.fixture
async def student(client: AsyncClient, mailbox: Mailbox) -> dict[str, Any]:
    """An activated student account: the /auth/set-password response (tokens + user)."""
    return await register_and_activate(client, mailbox, unique_email("student"))


@pytest.fixture
async def staff(app: FastAPI, client: AsyncClient, mailbox: Mailbox) -> dict[str, Any]:
    """An activated admin account."""
    email = unique_email("admin")
    tokens = await register_and_activate(client, mailbox, email)
    await app.state.identity.grant_role(email, "Admin", Role.ADMIN)
    return tokens


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
