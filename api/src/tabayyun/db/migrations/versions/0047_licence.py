"""Offline licensing (spec 095, ADR-0042): the last licence state the api saw, the counts a
licence limits, and the seat limit at the one place a person becomes a member.

- `licence_state` holds at most one row: the state and the licence id the api last saw,
  with the key id and the end of the period. The app role may read it and nothing else;
  `tabayyun_record_licence_state` is its only writer.
- `tabayyun_record_licence_state(p_state, p_licence_id, p_key_id, p_expires_at)` compares
  what it is given with that row under an advisory lock and, when the state or the licence
  id differs (or there is no row yet), writes the row and one audit event `licence.changed`
  in every org (the system as actor), in one statement's transaction; it returns whether it
  did. Several api processes that see the same change write it once.
- `tabayyun_licence_usage()` counts, for the whole install, the series, the seats (people
  who are a member of any org and not disabled: no service account, not the bootstrap user)
  and the invited emails that would take a seat on accepting. Tenant tables are under
  row-level security, so a tenant's session cannot count these itself; the function runs as
  the owner and returns three numbers, no row of any tenant.
- `tabayyun_accept_invitations(p_user)` is replaced by one that reads the seat limit from
  the transaction-local setting `tabayyun.max_seats`. Unset or empty (licensing off, or a
  licence without a seat limit) it does what it did. With a limit, an invitation that would
  make a person a member for the first time is left open while the seats in use have
  reached the limit, and the function says so through the transaction-local setting
  `tabayyun.seats_refused` (the seats in use). A person who is a member of an org already
  holds a seat and accepts as before. The first owner (`TABAYYUN_ADMIN_EMAIL`, made by
  `tabayyun_login` itself) is not held to the limit: an install must be able to get its
  administrator.

All three functions are `SECURITY DEFINER` and the owner's, with a pinned `search_path`,
`EXECUTE` revoked from PUBLIC and granted to the app role; none takes SQL text.

The downgrade puts the invitation function of 0006 back and drops the rest; no tenant row is
touched either way.

Revision ID: 0047
Revises: 0046
Create Date: 2027-01-01 09:00:00+00:00
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0047"
down_revision: str | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "tabayyun_app"
BOOTSTRAP_USER_ID = "00000000-0000-0000-0000-000000000003"
STATES = ("valid", "expiring", "grace", "expired", "not_yet_valid", "invalid", "missing")
_STATE_LIST = ", ".join(f"'{state}'" for state in STATES)

# Only module constants are interpolated.
USAGE_FUNCTION = f"""
CREATE FUNCTION tabayyun_licence_usage() RETURNS TABLE (series bigint, seats bigint, invited bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT (SELECT count(*) FROM series),
           (SELECT count(DISTINCT m.user_id)
              FROM org_memberships m JOIN users u ON u.id = m.user_id
             WHERE u.kind = 'person' AND u.disabled_at IS NULL AND u.id <> '{BOOTSTRAP_USER_ID}'),
           (SELECT count(DISTINCT i.email)
              FROM invitations i
             WHERE i.accepted_at IS NULL AND i.revoked_at IS NULL AND i.expires_at > now()
               AND NOT EXISTS (
                   SELECT 1 FROM users u JOIN org_memberships m ON m.user_id = u.id
                    WHERE u.email = i.email))
$$;
REVOKE ALL ON FUNCTION tabayyun_licence_usage() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_licence_usage() TO {APP_ROLE};
"""  # noqa: S608

RECORD_FUNCTION = f"""
CREATE FUNCTION tabayyun_record_licence_state(
    p_state text, p_licence_id text, p_key_id text, p_expires_at timestamptz
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_state text;
    v_id text;
    v_found boolean;
BEGIN
    IF p_state IS NULL OR p_state NOT IN ({_STATE_LIST}) THEN
        RAISE EXCEPTION 'tabayyun_record_licence_state: not a licence state' USING ERRCODE = '22023';
    END IF;
    -- One writer at a time: api processes that see the same change must write it once.
    PERFORM pg_advisory_xact_lock(hashtext('tabayyun.licence_state'));
    SELECT s.state, s.licence_id INTO v_state, v_id FROM licence_state s WHERE s.singleton;
    v_found := FOUND;
    IF v_found AND v_state = p_state AND v_id IS NOT DISTINCT FROM p_licence_id THEN
        RETURN false;
    END IF;
    INSERT INTO licence_state (singleton, state, licence_id, key_id, expires_at, changed_at)
    VALUES (true, p_state, p_licence_id, p_key_id, p_expires_at, now())
    ON CONFLICT ON CONSTRAINT pk_licence_state DO UPDATE
       SET state = EXCLUDED.state, licence_id = EXCLUDED.licence_id, key_id = EXCLUDED.key_id,
           expires_at = EXCLUDED.expires_at, changed_at = EXCLUDED.changed_at;
    INSERT INTO audit_events (id, org_id, actor_user_id, action, target_type, target_id, details)
    SELECT gen_random_uuid(), o.id, NULL, 'licence.changed', 'licence', coalesce(p_licence_id, 'none'),
           jsonb_build_object(
               'state', p_state,
               'licence_id', p_licence_id,
               'key_id', p_key_id,
               'expires_at', to_char(p_expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
               'previous_state', v_state,
               'previous_licence_id', v_id)
      FROM orgs o;
    RETURN true;
END
$$;
REVOKE ALL ON FUNCTION tabayyun_record_licence_state(text, text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_record_licence_state(text, text, text, timestamptz) TO {APP_ROLE};
"""  # noqa: S608

# The function of 0006 with the seat limit before the first membership. `CREATE OR REPLACE`
# keeps its grants; `tabayyun_login` calls it by name.
ACCEPT_WITH_SEATS = """
CREATE OR REPLACE FUNCTION tabayyun_accept_invitations(p_user uuid) RETURNS SETOF uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_email text;
    v_limit integer := nullif(current_setting('tabayyun.max_seats', true), '')::integer;
    v_used bigint;
    r record;
BEGIN
    SELECT u.email INTO v_email FROM users u WHERE u.id = p_user AND u.disabled_at IS NULL;
    IF v_email IS NULL THEN
        RETURN;
    END IF;
    FOR r IN
        SELECT i.id, i.org_id, i.org_role, i.workspace_id, i.workspace_role, i.invited_by
          FROM invitations i
         WHERE i.email = v_email AND i.accepted_at IS NULL AND i.revoked_at IS NULL
           AND i.expires_at > now()
         ORDER BY i.created_at
           FOR UPDATE
    LOOP
        -- A licence's seat limit (spec 095): a person who is a member of no org yet takes a
        -- new seat. With none free the invitation stays open, to be accepted at a later
        -- sign-in, and the caller is told how many seats are in use.
        IF v_limit IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM org_memberships m WHERE m.user_id = p_user) THEN
            SELECT u.seats INTO v_used FROM tabayyun_licence_usage() u;
            IF v_used >= v_limit THEN
                PERFORM set_config('tabayyun.seats_refused', v_used::text, true);
                CONTINUE;
            END IF;
        END IF;
        -- An existing membership keeps its role unless the invitation's is higher.
        INSERT INTO org_memberships AS m (org_id, user_id, role)
        VALUES (r.org_id, p_user, r.org_role)
        ON CONFLICT ON CONSTRAINT pk_org_memberships DO UPDATE SET role = EXCLUDED.role
         WHERE array_position(ARRAY['member', 'admin', 'owner'], m.role)
             < array_position(ARRAY['member', 'admin', 'owner'], EXCLUDED.role);
        IF r.workspace_id IS NOT NULL THEN
            INSERT INTO workspace_memberships AS w (org_id, workspace_id, user_id, role)
            VALUES (r.org_id, r.workspace_id, p_user, r.workspace_role)
            ON CONFLICT ON CONSTRAINT pk_workspace_memberships DO UPDATE SET role = EXCLUDED.role
             WHERE array_position(ARRAY['viewer', 'editor', 'admin'], w.role)
                 < array_position(ARRAY['viewer', 'editor', 'admin'], EXCLUDED.role);
        END IF;
        UPDATE invitations SET accepted_at = now(), accepted_user_id = p_user WHERE id = r.id;
        INSERT INTO audit_events (id, org_id, workspace_id, actor_user_id, action, target_type,
                                  target_id, details)
        VALUES (gen_random_uuid(), r.org_id, r.workspace_id, NULL, 'member.joined', 'user',
                p_user::text, jsonb_build_object(
                    'email', v_email, 'invitation_id', r.id, 'invited_by', r.invited_by,
                    'org_role', r.org_role, 'workspace_role', r.workspace_role));
        RETURN NEXT r.org_id;
    END LOOP;
END
$$;
"""


def _accept_function_0006() -> str:
    """The invitation function as migration 0006 made it, as a replacement of this one."""
    module = importlib.import_module("tabayyun.db.migrations.versions.0006_invitations_and_audit")
    body = str(module.ACCEPT_FUNCTION)
    start = "\nCREATE FUNCTION tabayyun_accept_invitations"
    if not body.startswith(start):
        raise RuntimeError("tabayyun_accept_invitations of 0006 changed shape; update migration 0047")
    return "\nCREATE OR REPLACE FUNCTION tabayyun_accept_invitations" + body[len(start) :]


def upgrade() -> None:
    """The state table, the three functions."""
    op.create_table(
        "licence_state",
        sa.Column("singleton", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("licence_id", sa.Text(), nullable=True),
        sa.Column("key_id", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("singleton", name=op.f("ck_licence_state_singleton")),
        sa.CheckConstraint(f"state IN ({_STATE_LIST})", name=op.f("ck_licence_state_state")),
        sa.PrimaryKeyConstraint("singleton", name=op.f("pk_licence_state")),
    )
    # Read by the app role, written through the function only.
    op.execute(f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON licence_state FROM {APP_ROLE}")
    op.execute(USAGE_FUNCTION)
    op.execute(RECORD_FUNCTION)
    op.execute(ACCEPT_WITH_SEATS)


def downgrade() -> None:
    """The invitation function of 0006 again; the rest is dropped."""
    op.execute(_accept_function_0006())
    op.execute("DROP FUNCTION tabayyun_record_licence_state(text, text, text, timestamptz)")
    op.execute("DROP FUNCTION tabayyun_licence_usage()")
    op.drop_table("licence_state")
