"""current affairs

Revision ID: a4c7d9e1f263
Revises: f3b6c8d0e549
Create Date: 2026-10-04 11:30:00.000000+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.

Three new tables (ADR 001); nothing existing is touched, so the downgrade simply drops them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.migration_helpers import create_updated_at_trigger_sql, drop_updated_at_trigger_sql

revision: str = "a4c7d9e1f263"
down_revision: str | None = "f3b6c8d0e549"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "current_affairs_items",
        sa.Column("importance", sa.SmallInteger(), nullable=False),
        sa.Column("topic_id", sa.Uuid(), nullable=True),
        sa.Column("source_name", sa.String(length=80), nullable=False),
        sa.Column("source_url", sa.String(length=2000), nullable=False),
        sa.Column("published_on", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=12), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("importance BETWEEN 1 AND 3", name=op.f("ck_current_affairs_items_importance_range")),
        sa.CheckConstraint(
            "status IN ('draft', 'in_review', 'published', 'retired')",
            name=op.f("ck_current_affairs_items_status_valid"),
        ),
        sa.CheckConstraint("source_url LIKE 'https://%'", name=op.f("ck_current_affairs_items_source_url_https")),
        sa.CheckConstraint(
            "char_length(source_name) > 0", name=op.f("ck_current_affairs_items_source_name_present")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_current_affairs_items_created_by_users"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by"], ["users.id"], name=op.f("fk_current_affairs_items_reviewed_by_users"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["topic_id"], ["topics.id"], name=op.f("fk_current_affairs_items_topic_id_topics"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_current_affairs_items")),
    )
    op.create_index(
        "ix_current_affairs_items_feed",
        "current_affairs_items",
        [sa.text("published_on DESC"), sa.text("id DESC")],
        unique=False,
        postgresql_where=sa.text("status = 'published'"),
    )
    op.create_index(
        "ix_current_affairs_items_status_id", "current_affairs_items", ["status", sa.text("id DESC")], unique=False
    )
    op.execute(create_updated_at_trigger_sql("current_affairs_items"))

    op.create_table(
        "current_affairs_item_exams",
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("exam_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["exam_id"], ["exams.id"], name=op.f("fk_current_affairs_item_exams_exam_id_exams"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["current_affairs_items.id"],
            name=op.f("fk_current_affairs_item_exams_item_id_current_affairs_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("item_id", "exam_id", name=op.f("pk_current_affairs_item_exams")),
    )
    op.create_index(
        "ix_current_affairs_item_exams_exam_id_item_id",
        "current_affairs_item_exams",
        ["exam_id", "item_id"],
        unique=False,
    )

    op.create_table(
        "current_affairs_translations",
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("language", sa.String(length=2), nullable=False),
        sa.Column("headline", sa.String(length=200), nullable=False),
        sa.Column("summary", sa.String(length=600), nullable=False),
        sa.CheckConstraint("language IN ('en', 'hi')", name=op.f("ck_current_affairs_translations_language_valid")),
        sa.CheckConstraint(
            "char_length(headline) > 0 AND char_length(summary) > 0",
            name=op.f("ck_current_affairs_translations_text_present"),
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["current_affairs_items.id"],
            name=op.f("fk_current_affairs_translations_item_id_current_affairs_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("item_id", "language", name=op.f("pk_current_affairs_translations")),
    )


def downgrade() -> None:
    op.drop_table("current_affairs_translations")
    op.drop_index("ix_current_affairs_item_exams_exam_id_item_id", table_name="current_affairs_item_exams")
    op.drop_table("current_affairs_item_exams")
    op.execute(drop_updated_at_trigger_sql("current_affairs_items"))
    op.drop_index("ix_current_affairs_items_status_id", table_name="current_affairs_items")
    op.drop_index(
        "ix_current_affairs_items_feed",
        table_name="current_affairs_items",
        postgresql_where=sa.text("status = 'published'"),
    )
    op.drop_table("current_affairs_items")
