"""readiness components only

Revision ID: cb6d9baaa011
Revises: 1680f3af18c8
Create Date: 2026-10-02 12:36:52.934605+00:00

Review checklist (plan §7.4): hand-reviewed autogenerate output · working downgrade (or an
explicit "irreversible because…") · CONCURRENTLY / NOT VALID for large tables · no data loss.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "cb6d9baaa011"
down_revision: str | None = "1680f3af18c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Existing snapshots are rewritten into the components-only shape (algorithm version 2) so they
# still verify: the weights leave the stored parameters, and the stored result loses `overall`,
# `band`, `data_completeness_pct` and each component's `weight`, gaining the two counts.
_REWRITE = """
UPDATE readiness_snapshots SET
  params = params - 'weights',
  result = jsonb_build_object(
    'components',
      (SELECT coalesce(jsonb_agg(c.value - 'weight' ORDER BY c.ordinality), '[]'::jsonb)
         FROM jsonb_array_elements(result -> 'components') WITH ORDINALITY AS c(value, ordinality)),
    'components_with_evidence',
      (SELECT count(*) FROM jsonb_array_elements(result -> 'components') AS c(value)
        WHERE c.value ->> 'score' IS NOT NULL),
    'components_total', jsonb_array_length(result -> 'components')
  ),
  algorithm_version = 2
WHERE algorithm_version = 1
"""


def upgrade() -> None:
    op.execute(_REWRITE)
    op.drop_constraint("overall_range", "readiness_snapshots", type_="check")
    op.drop_constraint("data_completeness_range", "readiness_snapshots", type_="check")
    op.drop_column("readiness_snapshots", "overall")
    op.drop_column("readiness_snapshots", "data_completeness_pct")
    op.drop_column("readiness_snapshots", "band")


def downgrade() -> None:
    """Restores the columns (empty) and their checks. The rewritten JSON is NOT reverted, so
    snapshots written under version 2 stay in the version 2 shape: this downgrade is for
    development databases, and no production data exists yet."""
    op.add_column("readiness_snapshots", sa.Column("band", sa.String(length=12), nullable=True))
    op.add_column(
        "readiness_snapshots",
        sa.Column(
            "data_completeness_pct",
            sa.Numeric(precision=5, scale=1),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "readiness_snapshots",
        sa.Column("overall", sa.Numeric(precision=5, scale=1), nullable=True),
    )
    op.create_check_constraint(
        "overall_range", "readiness_snapshots", "overall IS NULL OR overall BETWEEN 0 AND 100"
    )
    op.create_check_constraint(
        "data_completeness_range",
        "readiness_snapshots",
        "data_completeness_pct BETWEEN 0 AND 100",
    )
