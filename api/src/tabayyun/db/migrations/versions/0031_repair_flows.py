"""Repair flows (spec 059, ADR-0010).

- `repair_flows`: a workspace's pipeline of repair blocks over a dataset, with a cron
  schedule, an optional suite whose successful runs trigger it, and an approval policy
  (`auto` the flow approves what it computed, `editor` an editor decides);
- `repair_flow_runs`: one firing of a flow (a schedule, a suite run or a person) and what it
  did per series;
- `tabayyun_claim_due_repair_flows(now)`: the scheduler crosses orgs, so it claims due flows
  through a SECURITY DEFINER function as `tabayyun_claim_due_suites` (0012) and
  `tabayyun_claim_due_reports` (0028) do. A claim moves `next_run_at` ten minutes ahead as a
  lease; the scheduler then sets the real next firing.

Both tables carry row-level security by `org_id`. `tabayyun_app` gets DML on them through the
default privileges of 0004.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-19 06:30:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
TABLES = ("repair_flows", "repair_flow_runs")
CLAIM_FUNCTION = """
CREATE FUNCTION tabayyun_claim_due_repair_flows(p_now timestamptz)
RETURNS TABLE (flow_id uuid, org_id uuid, workspace_id uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    UPDATE repair_flows f SET next_run_at = p_now + interval '10 minutes'
     WHERE f.enabled AND f.schedule IS NOT NULL AND f.next_run_at <= p_now
    RETURNING f.id, f.org_id, f.workspace_id
$$;
REVOKE ALL ON FUNCTION tabayyun_claim_due_repair_flows(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_claim_due_repair_flows(timestamptz) TO tabayyun_app;
"""


def upgrade() -> None:
    """Both tables with their checks, indexes and policies, and the claim function."""
    op.create_table(
        "repair_flows",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("dataset_id", sa.UUID(), nullable=True),
        sa.Column("after_suite_id", sa.UUID(), nullable=True),
        sa.Column("schedule", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("steps", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("approval_policy", sa.Text(), server_default="editor", nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "approval_policy IN ('auto', 'editor')", name=op.f("ck_repair_flows_approval_policy")
        ),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name=op.f("ck_repair_flows_name")),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_repair_flows_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name=op.f("fk_repair_flows_workspace_id_workspaces")
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["datasets.id"],
            name=op.f("fk_repair_flows_dataset_id_datasets"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["after_suite_id"],
            ["check_suites.id"],
            name=op.f("fk_repair_flows_after_suite_id_check_suites"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_repair_flows_created_by_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repair_flows")),
    )
    op.create_index(
        "uq_repair_flows_workspace_id_lower_name",
        "repair_flows",
        ["workspace_id", sa.text("lower(name)")],
        unique=True,
    )
    op.create_index(
        "ix_repair_flows_next_run_at", "repair_flows", ["next_run_at"], postgresql_where=sa.text("enabled")
    )
    op.create_table(
        "repair_flow_runs",
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("flow_id", sa.UUID(), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="running", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("summary", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "trigger IN ('schedule', 'manual', 'after_suite')", name=op.f("ck_repair_flow_runs_trigger")
        ),
        sa.CheckConstraint(
            "status IN ('running', 'done', 'failed')", name=op.f("ck_repair_flow_runs_status")
        ),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_repair_flow_runs_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name=op.f("fk_repair_flow_runs_workspace_id_workspaces")
        ),
        sa.ForeignKeyConstraint(
            ["flow_id"],
            ["repair_flows.id"],
            name=op.f("fk_repair_flow_runs_flow_id_repair_flows"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_repair_flow_runs_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repair_flow_runs")),
    )
    op.create_index(
        "ix_repair_flow_runs_flow_id_created_at",
        "repair_flow_runs",
        ["flow_id", sa.text("created_at DESC"), "id"],
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant ON {table} USING (org_id = {CURRENT_ORG}) "
            f"WITH CHECK (org_id = {CURRENT_ORG})"
        )
    op.execute(CLAIM_FUNCTION)


def downgrade() -> None:
    """Drop the function and both tables: every flow and every run is gone."""
    op.execute("DROP FUNCTION tabayyun_claim_due_repair_flows(timestamptz)")
    op.drop_table("repair_flow_runs")
    op.drop_table("repair_flows")
