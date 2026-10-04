"""user search indexes

Revision ID: f3b6c8d0e549
Revises: e2a5b7c9d438
Create Date: 2026-10-04 10:00:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

Trigram indexes so staff can search people by part of an email or name without scanning the table.
`pg_trgm` is installed by the foundation migration. A plain (not CONCURRENTLY) build is fine while
the table is small; build these CONCURRENTLY by hand on a large production table.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "f3b6c8d0e549"
down_revision: str | None = "e2a5b7c9d438"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_users_email_trgm",
        "users",
        ["email"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"email": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_users_full_name_trgm",
        "users",
        ["full_name"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"full_name": "gin_trgm_ops"},
    )


def downgrade() -> None:
    op.drop_index("ix_users_full_name_trgm", table_name="users")
    op.drop_index("ix_users_email_trgm", table_name="users")
