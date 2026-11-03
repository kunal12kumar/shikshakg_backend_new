"""Integration fixtures: a real PostgreSQL database (recreated and migrated once per session)
and a real Redis database. PostgreSQL behaviour (constraints, locks, SKIP LOCKED, ON CONFLICT)
is never mocked (plan §15)."""

import uuid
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
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.redis import create_redis
from app.db.session import create_engine, create_session_factory
from app.main import create_app
from app.model_registry import Base
from app.modules.catalog.seed import seed_catalog
from app.modules.commerce.admin import CommerceAdminService
from app.modules.commerce.service import CommerceService
from app.modules.identity.models import Role
from app.modules.questions.seed import seed_pyq_sharing
from app.platform.payments import PaymentGatewayError
from tests.helpers import (
    GOOGLE_CLIENT_IDS,
    Mailbox,
    new_rsa_key,
    register_and_activate,
    unique_email,
)

RAZORPAY_TEST_KEY_ID = "rzp_test_key_id"
RAZORPAY_TEST_KEY_SECRET = "rzp_test_key_secret"
RAZORPAY_TEST_WEBHOOK_SECRET = "whsec_test_webhook_secret"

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
async def editor(app: FastAPI, client: AsyncClient, mailbox: Mailbox) -> dict[str, Any]:
    """An activated content-editor account: staff, but not an admin."""
    email = unique_email("editor")
    tokens = await register_and_activate(client, mailbox, email)
    await app.state.identity.grant_role(email, "Editor", Role.CONTENT_EDITOR)
    return tokens


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


# ── commerce: a fake Razorpay gateway, never the real network ─────────────────────────────────


class FakeGateway:
    """A scriptable stand-in for `RazorpayGateway` (plan §15: payments faked at the adapter
    boundary, Postgres itself never mocked). Tests seed `payments`/`order_payments` before
    calling the service, and can flip a `fail_*` flag to exercise the gateway-error paths."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.payments: dict[str, dict[str, Any]] = {}
        self.order_payments: dict[str, list[dict[str, Any]]] = {}
        self.refunds: dict[str, dict[str, Any]] = {}
        self.fail_create_order = False
        self.fail_fetch_payment = False
        self.fail_fetch_order_payments = False
        self.fail_create_refund = False
        self.create_order_calls: list[dict[str, Any]] = []
        self.create_refund_calls: list[dict[str, Any]] = []

    def create_order(
        self, *, amount_paise: int, currency: str, receipt: str, notes: dict[str, str]
    ) -> dict[str, Any]:
        self.create_order_calls.append(
            {"amount_paise": amount_paise, "currency": currency, "receipt": receipt}
        )
        if self.fail_create_order:
            raise PaymentGatewayError("simulated gateway failure")
        order_id = f"order_{uuid.uuid4().hex[:16]}"
        order = {"id": order_id, "amount": amount_paise, "currency": currency, "notes": notes}
        self.orders[order_id] = order
        return order

    def fetch_payment(self, payment_id: str) -> dict[str, Any]:
        if self.fail_fetch_payment:
            raise PaymentGatewayError("simulated gateway failure")
        payment = self.payments.get(payment_id)
        if payment is None:
            raise PaymentGatewayError("razorpay returned 404", status_code=404)
        return payment

    def fetch_order_payments(self, order_id: str) -> list[dict[str, Any]]:
        if self.fail_fetch_order_payments:
            raise PaymentGatewayError("simulated gateway failure")
        return self.order_payments.get(order_id, [])

    def create_refund(
        self, payment_id: str, *, amount_paise: int | None, notes: dict[str, str]
    ) -> dict[str, Any]:
        self.create_refund_calls.append({"payment_id": payment_id, "amount_paise": amount_paise})
        if self.fail_create_refund:
            raise PaymentGatewayError("simulated gateway failure")
        refund_id = f"rfnd_{uuid.uuid4().hex[:16]}"
        refund = {"id": refund_id, "payment_id": payment_id, "amount": amount_paise}
        self.refunds[refund_id] = refund
        return refund

    def payment_captured(
        self,
        *,
        order_id: str,
        amount_paise: int,
        currency: str = "INR",
        method: str = "upi",
        payment_id: str | None = None,
    ) -> dict[str, Any]:
        """Registers a payment the gateway will report as `captured`, for both `fetch_payment`
        (verify fast path) and `fetch_order_payments` (reconciliation)."""
        payment_id = payment_id or f"pay_{uuid.uuid4().hex[:16]}"
        payment = {
            "id": payment_id,
            "order_id": order_id,
            "amount": amount_paise,
            "currency": currency,
            "status": "captured",
            "method": method,
            "created_at": 1_700_000_000,
        }
        self.payments[payment_id] = payment
        self.order_payments.setdefault(order_id, []).append(payment)
        return payment


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def commerce_settings(app_settings: Settings) -> Settings:
    return app_settings.model_copy(
        update={
            "RAZORPAY_KEY_ID": RAZORPAY_TEST_KEY_ID,
            "RAZORPAY_KEY_SECRET": SecretStr(RAZORPAY_TEST_KEY_SECRET),
            "RAZORPAY_WEBHOOK_SECRET": SecretStr(RAZORPAY_TEST_WEBHOOK_SECRET),
            # The concurrency tests open ~2 sessions per in-flight request (order creation opens
            # a second one to record the provider order id); a generous pool avoids the pool
            # itself throttling what's meant to be a database-level concurrency test.
            "API_DB_POOL_SIZE": 30,
            "API_DB_MAX_OVERFLOW": 30,
        }
    )


@pytest.fixture
async def commerce_app(
    commerce_settings: Settings,
    migrated_database: str,
    redis_client: Redis,
    google_key: rsa.RSAPrivateKey,
    gateway: FakeGateway,
) -> AsyncIterator[FastAPI]:
    """The same app as `app`, except commerce is wired to `FakeGateway` instead of the real
    Razorpay HTTP client, and Razorpay credentials are set so signature checks behave."""
    public_key = google_key.public_key()
    application = create_app(commerce_settings, google_key_resolver=lambda _token: public_key)
    async with LifespanManager(application):
        session_factory = application.state.session_factory
        application.state.commerce = CommerceService(
            session_factory,
            gateway,
            razorpay_key_id=RAZORPAY_TEST_KEY_ID,
            razorpay_key_secret=RAZORPAY_TEST_KEY_SECRET,
            order_pending_ttl_minutes=commerce_settings.ORDER_PENDING_TTL_MINUTES,
            refund_request_window_days=commerce_settings.REFUND_REQUEST_WINDOW_DAYS,
        )
        application.state.commerce_admin = CommerceAdminService(session_factory, gateway)
        yield application


@pytest.fixture
async def commerce_client(commerce_app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=commerce_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


# ── test engine: the same app with a pool large enough for 20-way races ─────────────────────


@pytest.fixture
async def pooled_app(
    app_settings: Settings,
    migrated_database: str,
    redis_client: Redis,
    google_key: rsa.RSAPrivateKey,
) -> AsyncIterator[FastAPI]:
    settings = app_settings.model_copy(update={"API_DB_POOL_SIZE": 30, "API_DB_MAX_OVERFLOW": 30})
    public_key = google_key.public_key()
    application = create_app(settings, google_key_resolver=lambda _token: public_key)
    async with LifespanManager(application):
        yield application


@pytest.fixture
async def pooled_client(pooled_app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=pooled_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
