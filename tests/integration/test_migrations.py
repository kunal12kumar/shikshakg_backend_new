import asyncio

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.migration_helpers import create_updated_at_trigger_sql
from app.model_registry import Base


async def test_required_extensions_are_installed(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        installed = set(
            (await connection.execute(text("SELECT extname FROM pg_extension"))).scalars()
        )
    assert {"vector", "btree_gist", "pg_trgm"} <= installed


async def test_orm_models_match_the_migrated_schema(engine: AsyncEngine) -> None:
    """The same check as `alembic check`: models and migrations must not drift (plan §7.4)."""

    def diff(sync_connection: Connection) -> list[object]:
        context = MigrationContext.configure(sync_connection, opts={"compare_type": True})
        return list(compare_metadata(context, Base.metadata))

    async with engine.connect() as connection:
        differences = await connection.run_sync(diff)
    assert differences == []


async def test_constraint_names_follow_the_convention(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        names = set(
            (
                await connection.execute(
                    text(
                        "SELECT conname FROM pg_constraint WHERE conrelid = 'outbox_events'::regclass"
                    )
                )
            ).scalars()
        )
    assert names == {
        "pk_outbox_events",
        "ck_outbox_events_attempts_non_negative",
        "ck_outbox_events_single_terminal_state",
    }


async def test_check_constraints_are_enforced_by_postgres(engine: AsyncEngine) -> None:
    with pytest.raises(IntegrityError, match="ck_outbox_events_attempts_non_negative"):
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO outbox_events (id, event_type, aggregate_type, aggregate_id, attempts) "
                    "VALUES (gen_random_uuid(), 'system.ping', 'system', 'x', -1)"
                )
            )


async def test_updated_at_trigger_maintains_the_column(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE TABLE trigger_probe (id int PRIMARY KEY, note text, "
                "updated_at timestamptz NOT NULL DEFAULT now())"
            )
        )
        await connection.execute(text(create_updated_at_trigger_sql("trigger_probe")))
        await connection.execute(text("INSERT INTO trigger_probe (id, note) VALUES (1, 'a')"))
    try:
        async with engine.connect() as connection:
            before = (
                await connection.execute(text("SELECT updated_at FROM trigger_probe"))
            ).scalar_one()
        await asyncio.sleep(0.01)
        async with engine.begin() as connection:
            # The update does not mention updated_at; the trigger must set it.
            await connection.execute(text("UPDATE trigger_probe SET note = 'b' WHERE id = 1"))
            after = (
                await connection.execute(text("SELECT updated_at FROM trigger_probe"))
            ).scalar_one()
        assert after > before
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DROP TABLE trigger_probe"))


async def test_every_updated_at_column_has_its_trigger(engine: AsyncEngine) -> None:
    """A table with updated_at but no trigger would silently keep stale timestamps."""
    async with engine.connect() as connection:
        tables = set(
            (
                await connection.execute(
                    text(
                        "SELECT table_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND column_name = 'updated_at'"
                    )
                )
            ).scalars()
        )
        triggered = set(
            (
                await connection.execute(
                    text(
                        "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                        "WHERE NOT t.tgisinternal AND t.tgname = 'trg_' || c.relname || "
                        "'_set_updated_at'"
                    )
                )
            ).scalars()
        )
    assert "questions" in tables
    assert tables == triggered
