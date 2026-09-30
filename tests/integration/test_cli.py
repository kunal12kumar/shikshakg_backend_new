"""Operator CLI: seed-catalog and create-admin, run as the real command entry point."""

import asyncio

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import cli
from app.core.config import Settings
from app.modules.catalog.models import Exam
from app.modules.identity.models import User
from app.platform.audit import AdminAuditLog
from app.platform.outbox.models import OutboxEvent

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _cli_uses_test_settings(monkeypatch: pytest.MonkeyPatch, app_settings: Settings) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: app_settings)


async def _run(*argv: str) -> int:
    # The CLI owns its event loop (asyncio.run), so run it off this test's loop.
    return await asyncio.to_thread(cli.main, list(argv))


async def test_seed_catalog_command(
    session_factory: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _run("seed-catalog") == 0
    assert "Catalog seeded" in capsys.readouterr().out
    async with session_factory() as session:
        assert (
            await session.scalar(select(func.count()).select_from(Exam))
        ) == 29  # 9 categories, 29 exams


async def test_create_admin_creates_a_pending_account_and_queues_activation(
    session_factory: Sessions,
) -> None:
    assert await _run("create-admin", "--email", "Ops@Example.com", "--full-name", "Ops Admin") == 0
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == "ops@example.com"))
        events = await session.scalar(select(func.count()).select_from(OutboxEvent))
        audit = await session.scalar(
            select(AdminAuditLog).where(AdminAuditLog.action == "user.role_granted")
        )
    assert user is not None
    assert (user.role, user.status) == ("admin", "pending_verification")
    assert events == 1  # the activation email; the password never passes through the CLI
    assert audit is not None
    assert audit.actor_user_id is None  # operator action, not a signed-in admin


async def test_create_admin_promotes_an_existing_account(session_factory: Sessions) -> None:
    await _run(
        "create-admin",
        "--email",
        "editor@example.com",
        "--full-name",
        "Editor",
        "--role",
        "content_editor",
    )
    await _run(
        "create-admin", "--email", "editor@example.com", "--full-name", "Editor", "--role", "admin"
    )
    async with session_factory() as session:
        roles = (
            await session.scalars(select(User.role).where(User.email == "editor@example.com"))
        ).all()
    assert roles == ["admin"]
