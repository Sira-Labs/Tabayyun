"""Quality reports (spec 048, ADR-0026).

- `reports`: the overview of the last 7, 30 or 90 full days of a workspace, optionally for an
  asset path prefix or one source, made on request and optionally on a cron schedule, with the
  addresses it is emailed to;
- `report_issues`: the numbers of one making of a report, stored once and never changed, and
  what became of its email;
- `tabayyun_claim_due_reports(now)`: the scheduler crosses orgs, so it claims due reports
  through a SECURITY DEFINER function, as `tabayyun_claim_due_suites` does for suites (0012).
  A claim moves `next_run_at` ten minutes ahead as a lease; the scheduler then sets the real
  next firing. A worker lost in between leaves the lease, and the report fires again.

Both tables carry row-level security by `org_id`. `tabayyun_app` gets DML on them through the
default privileges of 0004.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-13 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
TABLES = ("reports", "report_issues")
CLAIM_FUNCTION = """
CREATE FUNCTION tabayyun_claim_due_reports(p_now timestamptz)
RETURNS TABLE (report_id uuid, org_id uuid, workspace_id uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    UPDATE reports r SET next_run_at = p_now + interval '10 minutes'
     WHERE r.enabled AND r.schedule IS NOT NULL AND r.next_run_at <= p_now
    RETURNING r.id, r.org_id, r.workspace_id
$$;
REVOKE ALL ON FUNCTION tabayyun_claim_due_reports(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_claim_due_reports(timestamptz) TO tabayyun_app;
"""


def upgrade() -> None:
    """The two tables with their checks, indexes and policies, and the claim function."""
    op.create_table(
        "reports",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("days", sa.Integer(), nullable=False),
        sa.Column("asset", sa.Text(), nullable=True),
        sa.Column("source_id", sa.UUID(), nullable=True),
        sa.Column("schedule", sa.Text(), nullable=True),
        sa.Column("recipients", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 120", name=op.f("ck_reports_name")),
        sa.CheckConstraint("days IN (7, 30, 90)", name=op.f("ck_reports_days")),
        sa.CheckConstraint("asset IS NULL OR char_length(asset) <= 200", name=op.f("ck_reports_asset")),
        sa.CheckConstraint(
            "schedule IS NULL OR char_length(schedule) <= 256", name=op.f("ck_reports_schedule")
        ),
        sa.CheckConstraint("cardinality(recipients) <= 10", name=op.f("ck_reports_recipients")),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_reports_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name=op.f("fk_reports_workspace_id_workspaces")
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["sources.id"], name=op.f("fk_reports_source_id_sources"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_reports_created_by_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reports")),
    )
    op.create_index(
        "uq_reports_workspace_id_lower_name", "reports", ["workspace_id", sa.text("lower(name)")], unique=True
    )
    op.create_index("ix_reports_next_run_at", "reports", ["next_run_at"], postgresql_where=sa.text("enabled"))
    op.create_table(
        "report_issues",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("report_id", sa.UUID(), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("window_start", sa.Date(), nullable=False),
        sa.Column("window_end", sa.Date(), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("mail_status", sa.Text(), server_default="none", nullable=False),
        sa.Column("mail_error", sa.Text(), nullable=True),
        sa.Column("mail_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("trigger IN ('schedule', 'manual')", name=op.f("ck_report_issues_trigger")),
        sa.CheckConstraint(
            "mail_status IN ('none', 'queued', 'sent', 'failed', 'skipped')",
            name=op.f("ck_report_issues_mail_status"),
        ),
        sa.CheckConstraint(
            "mail_error IS NULL OR char_length(mail_error) <= 300", name=op.f("ck_report_issues_mail_error")
        ),
        sa.CheckConstraint("window_start <= window_end", name=op.f("ck_report_issues_window")),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_report_issues_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name=op.f("fk_report_issues_workspace_id_workspaces")
        ),
        sa.ForeignKeyConstraint(
            ["report_id"],
            ["reports.id"],
            name=op.f("fk_report_issues_report_id_reports"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_report_issues_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_report_issues")),
    )
    op.create_index(
        "ix_report_issues_report_id_created_at",
        "report_issues",
        ["report_id", sa.text("created_at DESC"), "id"],
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant ON {table} USING (org_id = {CURRENT_ORG}) "
            f"WITH CHECK (org_id = {CURRENT_ORG})"
        )
    op.execute(CLAIM_FUNCTION)


def downgrade() -> None:
    """Drop the function and both tables: every report and every stored issue is gone."""
    op.execute("DROP FUNCTION tabayyun_claim_due_reports(timestamptz)")
    op.drop_table("report_issues")
    op.drop_table("reports")
