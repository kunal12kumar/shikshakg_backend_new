"""Check that the Phase 10 table sketches are valid SQL against the real schema.

    python -m uv run python -m scripts.check_phase10_sketches

Runs docs/adr/phase-10-table-sketches.sql inside one transaction on a migrated database and rolls
it back, so nothing is created. It proves the sketches parse and that every table they reference
exists. It does not prove the designs are right.
"""

import asyncio
import selectors
import sys
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings

SKETCHES = Path(__file__).resolve().parent.parent / "docs" / "adr" / "phase-10-table-sketches.sql"


async def main() -> int:
    engine = create_async_engine(get_settings().DATABASE_URL.get_secret_value())
    sql = SKETCHES.read_text(encoding="utf-8")
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            driver = raw.driver_connection
            if driver is None:
                raise RuntimeError("no driver connection")
            await driver.execute(sql)  # psycopg runs the multi-statement script
            await connection.rollback()
            tables = sql.count("CREATE TABLE ")
    finally:
        await engine.dispose()
    print(f"ok: {tables} sketched tables parse and reference real tables (rolled back)")
    return 0


if __name__ == "__main__":
    sys.exit(
        asyncio.run(
            main(), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())
        )
    )
