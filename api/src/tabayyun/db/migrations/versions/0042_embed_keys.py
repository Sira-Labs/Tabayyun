"""Embed keys (spec 088, ADR-0035).

- `embed_keys`: a key of one workspace with the origins that may frame its charts. The table
  holds no secret: a key's secret is derived from the session secret and the key's id
  (`services/embeds.py`), so nothing here can sign a token. A revoked key keeps its row; a
  name is unique among the workspace's keys that are not revoked.
- `tabayyun_embed_key(id)`: a frame is asked for before any org is known, so a `SECURITY
  DEFINER` function names, for a key id, the key's org, workspace and origins and whether it
  is revoked, and nothing else.

The table carries row-level security by `org_id`. `tabayyun_app` gets DML on it through the
default privileges of 0004.

The downgrade drops the function and the table: every embed key ends for good.

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-25 10:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"

# Four columns of the key and nothing else: no name, no creator, no time of use. Whether the
# key may be used is one flag; the caller treats every refusal alike. A key whose workspace
# is not in its org (no route writes one) is not found.
LOOKUP_FUNCTION = """
CREATE FUNCTION tabayyun_embed_key(p_id uuid)
RETURNS TABLE (org_id uuid, workspace_id uuid, origins text[], revoked boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT k.org_id, k.workspace_id, k.origins, k.revoked_at IS NOT NULL
      FROM embed_keys k
      JOIN workspaces w ON w.id = k.workspace_id AND w.org_id = k.org_id
     WHERE k.id = p_id
$$;
REVOKE ALL ON FUNCTION tabayyun_embed_key(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_embed_key(uuid) TO tabayyun_app;
"""


def upgrade() -> None:
    """The table with its policy and the lookup."""
    op.create_table(
        "embed_keys",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("origins", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.UUID(), nullable=True),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name=op.f("ck_embed_keys_name")),
        sa.CheckConstraint("cardinality(origins) BETWEEN 1 AND 10", name=op.f("ck_embed_keys_origins")),
        sa.CheckConstraint(
            "(revoked_at IS NOT NULL) OR (revoked_by IS NULL)", name=op.f("ck_embed_keys_revoked")
        ),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_embed_keys_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_embed_keys_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_embed_keys_created_by_users"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by"], ["users.id"], name=op.f("fk_embed_keys_revoked_by_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_embed_keys")),
    )
    # A name is free again once its key is revoked.
    op.create_index(
        "uq_embed_keys_workspace_id_name_live",
        "embed_keys",
        ["workspace_id", "name"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.execute("ALTER TABLE embed_keys ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant ON embed_keys "
        f"USING (org_id = {CURRENT_ORG}) WITH CHECK (org_id = {CURRENT_ORG})"
    )
    op.execute(LOOKUP_FUNCTION)


def downgrade() -> None:
    """Drop the lookup and the table; every embed key ends for good."""
    op.execute("DROP FUNCTION tabayyun_embed_key(uuid)")
    op.drop_index("uq_embed_keys_workspace_id_name_live", table_name="embed_keys")
    op.drop_table("embed_keys")
