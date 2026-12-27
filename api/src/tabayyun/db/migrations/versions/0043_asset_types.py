"""Asset types (spec 089, ADR-0036).

- `asset_types`: a kind of series of one workspace ("Centrifugal pump, discharge pressure")
  with thresholds for its checks, `{"<check id>": {"<param>": value}}`. A name is unique
  within its workspace, compared without case. `version` counts the changes of the
  thresholds; a run snapshots name, version and values into its `checks`.
- `series.asset_type_id`: the one asset type a series is of, or none. Deleting the type
  leaves its series without one.

The table carries row-level security by `org_id`. `tabayyun_app` gets DML on it through the
default privileges of 0004.

The downgrade drops the column and the table: every asset type ends for good, and with it
which series was of which. Runs keep the snapshot they took.

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-26 10:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    """The table with its policy, and the series' column."""
    op.create_table(
        "asset_types",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("thresholds", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name=op.f("ck_asset_types_name")),
        sa.CheckConstraint(
            "description IS NULL OR char_length(description) <= 500",
            name=op.f("ck_asset_types_description"),
        ),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_asset_types_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_asset_types_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"], ["users.id"], name=op.f("fk_asset_types_updated_by_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_asset_types")),
    )
    # Names are compared without case within a workspace.
    op.create_index(
        "uq_asset_types_workspace_id_lower_name",
        "asset_types",
        ["workspace_id", sa.text("lower(name)")],
        unique=True,
    )
    op.execute("ALTER TABLE asset_types ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant ON asset_types "
        f"USING (org_id = {CURRENT_ORG}) WITH CHECK (org_id = {CURRENT_ORG})"
    )
    op.add_column("series", sa.Column("asset_type_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        op.f("fk_series_asset_type_id_asset_types"),
        "series",
        "asset_types",
        ["asset_type_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_series_asset_type_id"), "series", ["asset_type_id"])


def downgrade() -> None:
    """Drop the series' column and the table; every asset type ends for good."""
    op.drop_index(op.f("ix_series_asset_type_id"), table_name="series")
    op.drop_constraint(op.f("fk_series_asset_type_id_asset_types"), "series", type_="foreignkey")
    op.drop_column("series", "asset_type_id")
    op.drop_index("uq_asset_types_workspace_id_lower_name", table_name="asset_types")
    op.drop_table("asset_types")
