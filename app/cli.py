"""Operator commands. Run inside the API container (or locally with a .env):

    python -m app.cli seed-catalog
    python -m app.cli create-admin --email ops@example.com --full-name "Ops Admin" [--role content_editor]

`create-admin` promotes an existing account, or creates a pending one and queues its activation
email (the password is set through the emailed link; it never passes through this command).
"""

import argparse
import asyncio
import sys
from collections.abc import Coroutine
from typing import Any

from app.container import build_container
from app.core.config import ProcessRole, get_settings
from app.core.logging import configure_logging
from app.modules.catalog.seed import seed_catalog
from app.modules.identity.models import Role
from app.modules.questions.seed import seed_pyq_sharing


async def _seed() -> int:
    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        report = await seed_catalog(container.session_factory)
        sharing = await seed_pyq_sharing(container.session_factory)
        await container.catalog.invalidate_cache()
    finally:
        await container.close()
    print(f"Catalog seeded (rows inserted): {report}")
    print(f"PYQ sharing seeded (rows inserted): {sharing}")
    return 0


async def _create_admin(email: str, full_name: str, role: str) -> int:
    container = build_container(get_settings(), role=ProcessRole.WORKER)
    try:
        user_id, created = await container.identity.grant_role(email, full_name, Role(role))
    finally:
        await container.close()
    if created:
        print(f"Created {role} {user_id}. An activation email is queued; the worker sends it.")
    else:
        print(f"Granted role '{role}' to existing account {user_id}.")
    return 0


def _run(coro: Coroutine[Any, Any, int]) -> int:
    # psycopg's async mode needs a selector loop on Windows.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(coro, loop_factory=loop_factory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli", description="Shikshag operator commands"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed-catalog", help="insert missing starter catalog data (idempotent)")
    admin = commands.add_parser("create-admin", help="create or promote a staff account")
    admin.add_argument("--email", required=True)
    admin.add_argument("--full-name", required=True)
    admin.add_argument(
        "--role", choices=[Role.ADMIN.value, Role.CONTENT_EDITOR.value], default=Role.ADMIN.value
    )
    args = parser.parse_args(argv)

    configure_logging(get_settings())
    if args.command == "seed-catalog":
        return _run(_seed())
    return _run(_create_admin(args.email, args.full_name, args.role))


if __name__ == "__main__":
    raise SystemExit(main())
