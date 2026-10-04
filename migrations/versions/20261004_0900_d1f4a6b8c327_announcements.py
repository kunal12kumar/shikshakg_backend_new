"""announcements

Revision ID: d1f4a6b8c327
Revises: c9e3f5a7b216
Create Date: 2026-10-04 09:00:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

One new table; nothing existing is touched, so the downgrade simply drops it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.migration_helpers import create_updated_at_trigger_sql, drop_updated_at_trigger_sql

revision: str = "d1f4a6b8c327"
down_revision: str | None = "c9e3f5a7b216"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "announcements",
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("deep_link", sa.String(length=500), nullable=True),
        sa.Column("exam_id", sa.Uuid(), nullable=True),
        sa.Column("send_push", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("status", sa.String(length=12), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("send_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recipients", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'scheduled', 'sending', 'sent', 'cancelled')",
            name=op.f("ck_announcements_status_valid"),
        ),
        sa.CheckConstraint(
            "char_length(title) > 0 AND char_length(body) > 0", name=op.f("ck_announcements_text_present")
        ),
        sa.CheckConstraint(
            "deep_link IS NULL OR (deep_link LIKE '/%' AND deep_link NOT LIKE '//%')",
            name=op.f("ck_announcements_deep_link_in_app"),
        ),
        sa.CheckConstraint(
            "(status = 'scheduled') = (send_at IS NOT NULL)", name=op.f("ck_announcements_scheduled_has_time")
        ),
        sa.CheckConstraint(
            "(status = 'sent') = (sent_at IS NOT NULL)", name=op.f("ck_announcements_sent_has_time")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_announcements_created_by_users"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["exam_id"], ["exams.id"], name=op.f("fk_announcements_exam_id_exams"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_announcements")),
    )
    op.create_index(
        "ix_announcements_due",
        "announcements",
        ["send_at"],
        unique=False,
        postgresql_where=sa.text("status = 'scheduled'"),
    )
    op.create_index(
        "ix_announcements_sending",
        "announcements",
        ["updated_at"],
        unique=False,
        postgresql_where=sa.text("status = 'sending'"),
    )
    op.create_index(
        "ix_announcements_status_id", "announcements", ["status", sa.text("id DESC")], unique=False
    )
    op.execute(create_updated_at_trigger_sql("announcements"))


def downgrade() -> None:
    op.execute(drop_updated_at_trigger_sql("announcements"))
    op.drop_index("ix_announcements_status_id", table_name="announcements")
    op.drop_index(
        "ix_announcements_sending", table_name="announcements", postgresql_where=sa.text("status = 'sending'")
    )
    op.drop_index(
        "ix_announcements_due", table_name="announcements", postgresql_where=sa.text("status = 'scheduled'")
    )
    op.drop_table("announcements")
