"""Shares (spec 040, ADR-0020).

- `shares`: a grant to read one series, one findings list or the overview of a workspace
  without a role in it, to a user or a team of the org or to the holder of a link. Of a
  link's token and password only hashes are stored; an ended share has neither;
- `workspaces.public_links`: whether link shares work in the workspace;
- `tabayyun_share_by_token(hash)`: a link is read before any org is known, so a `SECURITY
  DEFINER` function names the share and its org for a token hash and nothing else about it;
  the share itself is then read inside that org's row-level security;
- `tabayyun_expire_shares(now)`: the periodic task crosses orgs, as the function of 0015.

The table carries row-level security by `org_id`. `tabayyun_app` gets DML on it through the
default privileges of 0004.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-01 10:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
TABLE = "shares"
# Only live links carry a token hash (the table's checks), so a hash that is found names a
# share that has not ended; expiry, the workspace's switch and the resource are checked by
# the caller inside the org.
LOOKUP_FUNCTION = """
CREATE FUNCTION tabayyun_share_by_token(p_hash bytea)
RETURNS TABLE (id uuid, org_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT s.id, s.org_id FROM shares s
     WHERE s.token_hash = p_hash AND s.subject_type = 'link' AND s.ended_at IS NULL
$$;
REVOKE ALL ON FUNCTION tabayyun_share_by_token(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_share_by_token(bytea) TO tabayyun_app;
"""
# A share whose series is gone ends as `resource_deleted` even when it has also expired.
EXPIRE_FUNCTION = """
CREATE FUNCTION tabayyun_expire_shares(p_now timestamptz)
RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    WITH ended AS (
        UPDATE shares s
           SET ended_at = p_now,
               ended_reason = CASE WHEN s.resource_type = 'series' AND NOT EXISTS (
                                       SELECT 1 FROM series x WHERE x.id = s.resource_id)
                                   THEN 'resource_deleted' ELSE 'expired' END,
               token_hash = NULL, password_hash = NULL, updated_at = p_now
         WHERE s.ended_at IS NULL
           AND ((s.expires_at IS NOT NULL AND s.expires_at <= p_now)
                OR (s.resource_type = 'series' AND NOT EXISTS (
                        SELECT 1 FROM series x WHERE x.id = s.resource_id)))
        RETURNING 1)
    SELECT count(*)::integer FROM ended
$$;
REVOKE ALL ON FUNCTION tabayyun_expire_shares(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_expire_shares(timestamptz) TO tabayyun_app;
"""


def upgrade() -> None:
    """The workspace switch, the table with its checks, indexes and policy, the functions."""
    op.add_column(
        "workspaces", sa.Column("public_links", sa.Boolean(), server_default="true", nullable=False)
    )
    op.create_table(
        TABLE,
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("resource_type", sa.Text(), nullable=False),
        sa.Column("resource_id", sa.UUID(), nullable=True),
        sa.Column("subject_type", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.UUID(), nullable=True),
        sa.Column("role", sa.Text(), server_default="viewer", nullable=False),
        sa.Column("scope", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("token_hash", sa.LargeBinary(), nullable=True),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("view_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("last_viewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "resource_type IN ('series', 'findings', 'overview')", name=op.f("ck_shares_resource_type")
        ),
        sa.CheckConstraint(
            "(resource_type = 'series') = (resource_id IS NOT NULL)", name=op.f("ck_shares_resource")
        ),
        sa.CheckConstraint("subject_type IN ('user', 'team', 'link')", name=op.f("ck_shares_subject_type")),
        sa.CheckConstraint("(subject_type = 'link') = (subject_id IS NULL)", name=op.f("ck_shares_subject")),
        sa.CheckConstraint("role IN ('viewer', 'editor')", name=op.f("ck_shares_role")),
        sa.CheckConstraint("label IS NULL OR char_length(label) <= 120", name=op.f("ck_shares_label")),
        sa.CheckConstraint(
            "subject_type <> 'link' OR expires_at IS NOT NULL", name=op.f("ck_shares_link_expires")
        ),
        sa.CheckConstraint(
            "ended_reason IS NULL OR ended_reason IN ('revoked', 'expired', 'resource_deleted')",
            name=op.f("ck_shares_ended_reason"),
        ),
        sa.CheckConstraint("(ended_at IS NULL) = (ended_reason IS NULL)", name=op.f("ck_shares_ended")),
        sa.CheckConstraint(
            "(token_hash IS NULL AND password_hash IS NULL) OR (subject_type = 'link' AND ended_at IS NULL)",
            name=op.f("ck_shares_hashes"),
        ),
        sa.CheckConstraint(
            "subject_type <> 'link' OR ended_at IS NOT NULL OR token_hash IS NOT NULL",
            name=op.f("ck_shares_link_token"),
        ),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_shares_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name=op.f("fk_shares_workspace_id_workspaces")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_shares_created_by_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shares")),
    )
    op.create_index(
        "uq_shares_token_hash",
        TABLE,
        ["token_hash"],
        unique=True,
        postgresql_where=sa.text("token_hash IS NOT NULL"),
    )
    # One live grant per subject and resource. Nulls are not distinct (PostgreSQL 15+): the
    # resource id of a findings or overview share is null and still counts as a value.
    op.create_index(
        "uq_shares_live_grant",
        TABLE,
        ["workspace_id", "resource_type", "resource_id", "subject_type", "subject_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL AND subject_type <> 'link'"),
        postgresql_nulls_not_distinct=True,
    )
    op.create_index("ix_shares_workspace_id_created_at", TABLE, ["workspace_id", "created_at"])
    op.create_index(
        "ix_shares_subject_type_subject_id",
        TABLE,
        ["subject_type", "subject_id"],
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant ON {TABLE} USING (org_id = {CURRENT_ORG}) WITH CHECK (org_id = {CURRENT_ORG})"
    )
    op.execute(LOOKUP_FUNCTION)
    op.execute(EXPIRE_FUNCTION)


def downgrade() -> None:
    """Drop the functions, the table and the workspace switch: every share ends for good (a
    link's token cannot be restored), and workspaces forget whether links were off."""
    op.execute("DROP FUNCTION tabayyun_expire_shares(timestamptz)")
    op.execute("DROP FUNCTION tabayyun_share_by_token(bytea)")
    op.drop_table(TABLE)
    op.drop_column("workspaces", "public_links")
