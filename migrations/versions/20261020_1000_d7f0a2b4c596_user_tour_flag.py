"""remember whether a student has seen the website's guided tour

Revision ID: d7f0a2b4c596
Revises: c6e9f1a3b485
Create Date: 2026-10-20 10:00:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed · working downgrade · no data loss.

Adds one nullable column, `users.tour_completed_at`. Nullable with no default, so Postgres adds it
without rewriting the table. Existing students get NULL and will see the tour once.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7f0a2b4c596"
down_revision: str | None = "c6e9f1a3b485"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("tour_completed_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("users", "tour_completed_at")
