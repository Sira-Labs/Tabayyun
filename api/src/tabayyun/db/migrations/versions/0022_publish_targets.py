"""Publish targets (spec 038, ADR-0019).

- `publish_targets`: where a workspace's corrected series are copied to: a folder of Parquet
  files under the publish root (a folder belongs to one target of a workspace), or the
  table below;
- `publications`: one attempt to write a series' corrected layer to a target, with the
  version written and how it ended;
- `published_samples`: the rows of the `sql_table` targets.

All three carry row-level security by `org_id`. `tabayyun_app` gets DML on them through the
default privileges of 0004. A consumer outside Tabayyun reads `published_samples` with a
role of its own (`deploy/README.md`); no migration creates it.

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-29 10:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
TABLES = ("publish_targets", "publications", "published_samples")


def _tenant(table: str) -> list[sa.schema.SchemaItem]:
    """`org_id` and `workspace_id` with their foreign keys."""
    return [
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f(f"fk_{table}_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name=op.f(f"fk_{table}_workspace_id_workspaces")
        ),
    ]


def upgrade() -> None:
    """The three tables with their policies."""
    op.create_table(
        "publish_targets",
        *_tenant("publish_targets"),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("config", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("type IN ('parquet', 'sql_table')", name=op.f("ck_publish_targets_type")),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name=op.f("ck_publish_targets_name")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_publish_targets_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_publish_targets")),
        sa.UniqueConstraint("workspace_id", "name", name=op.f("uq_publish_targets_workspace_id_name")),
    )
    # A folder belongs to one Parquet target of a workspace.
    op.create_index(
        "uq_publish_targets_workspace_id_folder",
        "publish_targets",
        ["workspace_id", sa.text("(config ->> 'folder')")],
        unique=True,
        postgresql_where=sa.text("type = 'parquet'"),
    )
    op.create_table(
        "publications",
        *_tenant("publications"),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("target_id", sa.UUID(), nullable=False),
        sa.Column("series_id", sa.UUID(), nullable=False),
        sa.Column("correction_id", sa.UUID(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), server_default="queued", nullable=False),
        sa.Column("rows", sa.BigInteger(), nullable=True),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("requested_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'published', 'failed')", name=op.f("ck_publications_status")
        ),
        sa.ForeignKeyConstraint(
            ["target_id"],
            ["publish_targets.id"],
            name=op.f("fk_publications_target_id_publish_targets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["series_id"], ["series.id"], name=op.f("fk_publications_series_id_series"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["correction_id"],
            ["corrections.id"],
            name=op.f("fk_publications_correction_id_corrections"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by"],
            ["users.id"],
            name=op.f("fk_publications_requested_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_publications")),
    )
    op.create_index(
        "ix_publications_series_id_created_at", "publications", ["series_id", sa.text("created_at DESC")]
    )
    op.create_table(
        "published_samples",
        *_tenant("published_samples"),
        sa.Column("target_id", sa.UUID(), nullable=False),
        sa.Column("series_id", sa.UUID(), nullable=False),
        sa.Column("ts_ns", sa.BigInteger(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("value", sa.Double(), nullable=True),
        sa.Column("quality", sa.SmallInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["target_id"],
            ["publish_targets.id"],
            name=op.f("fk_published_samples_target_id_publish_targets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["series_id"],
            ["series.id"],
            name=op.f("fk_published_samples_series_id_series"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("target_id", "series_id", "ts_ns", name=op.f("pk_published_samples")),
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant ON {table} USING (org_id = {CURRENT_ORG}) "
            f"WITH CHECK (org_id = {CURRENT_ORG})"
        )


def downgrade() -> None:
    """Drop the three tables: targets, their history and the published rows are gone; the
    Parquet files under the publish root stay."""
    op.drop_table("published_samples")
    op.drop_table("publications")
    op.drop_table("publish_targets")
