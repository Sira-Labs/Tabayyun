"""API tokens and service accounts (spec 087, ADR-0034).

- `users.kind` (`person` | `service`): a service user has no email (`email` becomes nullable,
  and a check ties the two), so no login can ever match it;
- `service_accounts`: a service user bound to one workspace. Its user row follows it through
  `tabayyun_service_account_user()`, a `SECURITY DEFINER` trigger (the app login cannot write
  `users`): an insert makes the user and its org membership as `member`, a rename renames
  the user, a delete (also through its workspace) retires the user: no membership, disabled,
  the row kept so that what it did stays attributed. The trigger runs after the row is
  written, so row-level security has decided first; the account's foreign key to its user is
  therefore deferred to the end of the transaction;
- `api_tokens`: of a token only the keyed hash and a short prefix; expiry is required;
- `tabayyun_api_token(hash)`: a token is looked up before any org is known, so a `SECURITY
  DEFINER` function names, for a hash, the token, its account's org, workspace and user, the
  token's role and whether it is expired, revoked or its account disabled, and nothing else;
- `tabayyun_person_only()`: a trigger that keeps a service user out of what is a person's:
  sessions, identities at the identity provider and teams are refused, its org role stays
  `member`, and its only workspace role is `viewer` or `editor` in its own workspace.

Both tables carry row-level security by `org_id`. `tabayyun_app` gets DML on them through
the default privileges of 0004.

The downgrade deletes every token and service account, and then the service users
themselves, because `users.email` is required again: what a service account created stays,
without a creator, and its audit events stay without an actor.

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-24 10:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_ORG = "nullif(current_setting('app.org_id', true), '')::uuid"
TENANT_TABLES = ("service_accounts", "api_tokens")
# The tables a service user must stay out of, or may be in only as `tabayyun_person_only` says.
GUARDED_TABLES = ("sessions", "user_identities", "team_members", "org_memberships", "workspace_memberships")

# The user row of a service account. `users` has no row-level security and the app login may
# not write it, so the function runs as the owner. It is an AFTER trigger: the row-level
# security of `service_accounts` has already decided that the app may write this account's
# row, and a row it refuses never gets here.
ACCOUNT_USER_FUNCTION = """
CREATE FUNCTION tabayyun_service_account_user() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NOT EXISTS (
            SELECT 1 FROM workspaces w WHERE w.id = NEW.workspace_id AND w.org_id = NEW.org_id
        ) THEN
            RAISE EXCEPTION 'service_accounts: the workspace is not in the org' USING ERRCODE = '23514';
        END IF;
        INSERT INTO users (id, kind, email, display_name) VALUES (NEW.user_id, 'service', NULL, NEW.name);
        INSERT INTO org_memberships (org_id, user_id, role) VALUES (NEW.org_id, NEW.user_id, 'member');
        RETURN NULL;
    ELSIF TG_OP = 'UPDATE' THEN
        IF (NEW.user_id, NEW.org_id, NEW.workspace_id)
           IS DISTINCT FROM (OLD.user_id, OLD.org_id, OLD.workspace_id) THEN
            RAISE EXCEPTION 'service_accounts: user, org and workspace are fixed' USING ERRCODE = '23514';
        END IF;
        UPDATE users SET display_name = NEW.name
         WHERE id = NEW.user_id AND kind = 'service' AND display_name IS DISTINCT FROM NEW.name;
        RETURN NULL;
    ELSE
        DELETE FROM workspace_memberships m USING users u
         WHERE m.user_id = OLD.user_id AND u.id = m.user_id AND u.kind = 'service';
        DELETE FROM org_memberships m USING users u
         WHERE m.user_id = OLD.user_id AND u.id = m.user_id AND u.kind = 'service';
        UPDATE users SET disabled_at = coalesce(disabled_at, now())
         WHERE id = OLD.user_id AND kind = 'service';
        RETURN NULL;
    END IF;
END
$$;
REVOKE ALL ON FUNCTION tabayyun_service_account_user() FROM PUBLIC;
"""

# Runs with the rights of whoever writes the row (the app login reads `users`, and reads
# `service_accounts` inside its org).
PERSON_ONLY_FUNCTION = """
CREATE FUNCTION tabayyun_person_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v_kind text;
BEGIN
    SELECT u.kind INTO v_kind FROM users u WHERE u.id = NEW.user_id;
    IF v_kind IS DISTINCT FROM 'service' THEN
        RETURN NEW;
    END IF;
    -- One statement per table: an expression is planned as a whole, and only these two
    -- tables have the columns theirs names.
    IF TG_TABLE_NAME = 'org_memberships' THEN
        IF NEW.role = 'member' THEN
            RETURN NEW;
        END IF;
    ELSIF TG_TABLE_NAME = 'workspace_memberships' THEN
        IF NEW.role IN ('viewer', 'editor') AND EXISTS (
            SELECT 1 FROM service_accounts a
             WHERE a.user_id = NEW.user_id AND a.workspace_id = NEW.workspace_id
        ) THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'a service account cannot have this row in %', TG_TABLE_NAME USING ERRCODE = '23514';
END
$$;
"""

# The org and workspace are the account's, not the token row's own columns. Whether the token
# may be used is three flags; the caller treats every refusal alike.
LOOKUP_FUNCTION = """
CREATE FUNCTION tabayyun_api_token(p_hash bytea)
RETURNS TABLE (token_id uuid, org_id uuid, workspace_id uuid, user_id uuid, role text,
               expired boolean, revoked boolean, disabled boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT t.id, a.org_id, a.workspace_id, a.user_id, t.role,
           t.expires_at <= now(), t.revoked_at IS NOT NULL,
           a.disabled_at IS NOT NULL OR u.disabled_at IS NOT NULL OR u.kind <> 'service'
      FROM api_tokens t
      JOIN service_accounts a ON a.user_id = t.service_account_id
      JOIN users u ON u.id = a.user_id
     WHERE t.token_hash = p_hash
$$;
REVOKE ALL ON FUNCTION tabayyun_api_token(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_api_token(bytea) TO tabayyun_app;
"""


def upgrade() -> None:
    """The user kind, the two tables with their policies, the triggers and the lookup."""
    op.add_column("users", sa.Column("kind", sa.Text(), server_default="person", nullable=False))
    op.alter_column("users", "email", existing_type=sa.Text(), nullable=True)
    op.create_check_constraint(op.f("ck_users_kind"), "users", "kind IN ('person', 'service')")
    op.create_check_constraint(op.f("ck_users_person_email"), "users", "(kind = 'service') = (email IS NULL)")
    op.create_table(
        "service_accounts",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name=op.f("ck_service_accounts_name")),
        # Deferred: the trigger makes the user after the account's row is in.
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_service_accounts_user_id_users"),
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_service_accounts_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_service_accounts_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_service_accounts_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_service_accounts")),
        sa.UniqueConstraint("workspace_id", "name", name=op.f("uq_service_accounts_workspace_id_name")),
    )
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("service_account_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.UUID(), nullable=True),
        sa.CheckConstraint("role IN ('viewer', 'editor')", name=op.f("ck_api_tokens_role")),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 100", name=op.f("ck_api_tokens_name")),
        sa.CheckConstraint(
            "(revoked_at IS NOT NULL) OR (revoked_by IS NULL)", name=op.f("ck_api_tokens_revoked")
        ),
        sa.ForeignKeyConstraint(["org_id"], ["orgs.id"], name=op.f("fk_api_tokens_org_id_orgs")),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_api_tokens_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["service_account_id"],
            ["service_accounts.user_id"],
            name=op.f("fk_api_tokens_service_account_id_service_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_api_tokens_created_by_users"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by"], ["users.id"], name=op.f("fk_api_tokens_revoked_by_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_tokens")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_api_tokens_token_hash")),
    )
    op.create_index("ix_api_tokens_service_account_id", "api_tokens", ["service_account_id"])
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant ON {table} "
            f"USING (org_id = {CURRENT_ORG}) WITH CHECK (org_id = {CURRENT_ORG})"
        )
    op.execute(ACCOUNT_USER_FUNCTION)
    op.execute(
        "CREATE TRIGGER service_account_user AFTER INSERT OR UPDATE OR DELETE ON service_accounts "
        "FOR EACH ROW EXECUTE FUNCTION tabayyun_service_account_user()"
    )
    op.execute(PERSON_ONLY_FUNCTION)
    for table in GUARDED_TABLES:
        op.execute(
            f"CREATE TRIGGER person_only BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION tabayyun_person_only()"
        )
    op.execute(LOOKUP_FUNCTION)


def downgrade() -> None:
    """Drop the lookup, the triggers and the tables; every token and service account ends
    for good, and the service users go with them (an email is required again): what they
    created keeps no creator and their audit events no actor."""
    op.execute("DROP FUNCTION tabayyun_api_token(bytea)")
    for table in GUARDED_TABLES:
        op.execute(f"DROP TRIGGER person_only ON {table}")
    op.execute("DROP FUNCTION tabayyun_person_only()")
    op.execute("DROP TRIGGER service_account_user ON service_accounts")
    op.execute("DROP FUNCTION tabayyun_service_account_user()")
    op.drop_index("ix_api_tokens_service_account_id", table_name="api_tokens")
    op.drop_table("api_tokens")
    op.drop_table("service_accounts")
    op.execute("DELETE FROM users WHERE kind = 'service'")
    op.drop_constraint(op.f("ck_users_person_email"), "users", type_="check")
    op.drop_constraint(op.f("ck_users_kind"), "users", type_="check")
    op.alter_column("users", "email", existing_type=sa.Text(), nullable=False)
    op.drop_column("users", "kind")
