"""Threshold suggestions (spec 039).

- `threshold_suggestions`: a check that people contradict often enough on one series, with
  the counts behind it; one open suggestion per series and check, dismissed ones stay;
- `tabayyun_orgs_with_feedback(since)`: the job that writes them crosses orgs, so it asks a
  `SECURITY DEFINER` function which orgs have something to count, as the function of 0015
  opens expired mutes. The work itself runs inside each org's row-level security.

The table carries row-level security by `org_id`. `tabayyun_app` gets DML on it through the
default privileges of 0004.

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-30 10:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
TABLE = "threshold_suggestions"
# The orgs with a signal since `p_since` (a false-positive mark, or a decided correction that
# answers a finding), and those with an open suggestion: one whose signals are all gone is
# removed by the job, which must therefore visit its org.
ORGS_FUNCTION = """
CREATE FUNCTION tabayyun_orgs_with_feedback(p_since timestamptz)
RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT org_id FROM findings
     WHERE feedback = 'false_positive' AND feedback_at >= p_since
    UNION
    SELECT org_id FROM corrections
     WHERE status IN ('approved', 'rejected') AND finding_id IS NOT NULL AND decided_at >= p_since
    UNION
    SELECT org_id FROM threshold_suggestions WHERE status = 'open'
$$;
REVOKE ALL ON FUNCTION tabayyun_orgs_with_feedback(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_orgs_with_feedback(timestamptz) TO tabayyun_app;
"""


def upgrade() -> None:
    """The table with its indexes and policy, and the function."""
    op.create_table(
        TABLE,
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("series_id", sa.UUID(), nullable=False),
        sa.Column("check_id", sa.Text(), nullable=False),
        sa.Column("direction", sa.Text(), server_default="loosen", nullable=False),
        sa.Column("status", sa.Text(), server_default="open", nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("param", sa.Text(), nullable=True),
        sa.Column("current_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("suggested_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("decided_by", sa.UUID(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.CheckConstraint("direction IN ('loosen')", name=op.f("ck_threshold_suggestions_direction")),
        sa.CheckConstraint("status IN ('open', 'dismissed')", name=op.f("ck_threshold_suggestions_status")),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_threshold_suggestions_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name=op.f("fk_threshold_suggestions_workspace_id_workspaces")
        ),
        sa.ForeignKeyConstraint(
            ["series_id"],
            ["series.id"],
            name=op.f("fk_threshold_suggestions_series_id_series"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name=op.f("fk_threshold_suggestions_decided_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_threshold_suggestions")),
    )
    # One open suggestion per series and check: two runs of the job at once make one.
    op.create_index(
        "uq_threshold_suggestions_series_id_check_id_open",
        TABLE,
        ["series_id", "check_id"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.create_index(
        "ix_threshold_suggestions_workspace_id_status_created_at",
        TABLE,
        ["workspace_id", "status", "created_at"],
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant ON {TABLE} USING (org_id = {CURRENT_ORG}) WITH CHECK (org_id = {CURRENT_ORG})"
    )
    op.execute(ORGS_FUNCTION)


def downgrade() -> None:
    """Drop the function and the table: the suggestions and who dismissed them are gone; the
    findings' feedback and the corrections they were counted from stay."""
    op.execute("DROP FUNCTION tabayyun_orgs_with_feedback(timestamptz)")
    op.drop_table(TABLE)
