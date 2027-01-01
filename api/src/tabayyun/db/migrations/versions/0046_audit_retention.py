"""Audit-log retention (spec 094, ADR-0041): the one way a row leaves `audit_events`.

The app role keeps what migration 0006 left it on `audit_events`: SELECT and INSERT, no
UPDATE, DELETE or TRUNCATE. Two functions are added, both `SECURITY DEFINER` and the
owner's, with a pinned `search_path`, `EXECUTE` revoked from PUBLIC and granted to the app
role; neither takes SQL text.

- `tabayyun_purge_audit_events(p_org, p_before)` deletes the events of one org older than
  `p_before` and returns their number. When it removed any it writes the event
  `audit.purged` itself (the system as actor; details `removed`, `older_than` and
  `retention_days`, the days between the cutoff and now, rounded), so no call that removes
  events can leave the log without saying so, and the two cannot commit apart. It refuses
  (SQLSTATE 22023) a cutoff later than
  `now() - 90 days`, whatever the setting `TABAYYUN_AUDIT_RETENTION_DAYS` says, so no caller
  can empty the log. Row-level security is enabled but not forced on the table (0004), so
  the function, which runs as the table's owner, is not held to the tenant policy: it
  filters by `org_id` itself, and it refuses (SQLSTATE 42501) an org other than the one in
  the caller's tenant context (`app.org_id`), so a session of one org cannot purge another's.
- `tabayyun_orgs_with_audit_before(p_before)` names the orgs that have something to purge:
  the daily job crosses orgs to find them, as `tabayyun_orgs_with_feedback` (0023) does, and
  then works inside each org's context.

The downgrade drops both; no row is touched either way.

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-31 09:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0046"
down_revision: str | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PURGE_SIGNATURE = "tabayyun_purge_audit_events(uuid, timestamptz)"
ORGS_SIGNATURE = "tabayyun_orgs_with_audit_before(timestamptz)"

# The floor of 90 days is written into the function: the setting's own floor
# (`settings.AUDIT_RETENTION_MIN_DAYS`) is a second check, not the source of this one.
PURGE_FUNCTION = """
CREATE FUNCTION tabayyun_purge_audit_events(p_org uuid, p_before timestamptz) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    removed bigint;
BEGIN
    IF p_org IS NULL OR p_before IS NULL THEN
        RAISE EXCEPTION 'tabayyun_purge_audit_events needs an org and a cutoff'
              USING ERRCODE = '22023';
    END IF;
    IF p_org IS DISTINCT FROM nullif(current_setting('app.org_id', true), '')::uuid THEN
        RAISE EXCEPTION 'audit events are purged in their own org''s context only'
              USING ERRCODE = '42501';
    END IF;
    IF p_before > now() - interval '90 days' THEN
        RAISE EXCEPTION 'audit events younger than 90 days are never purged'
              USING ERRCODE = '22023';
    END IF;
    DELETE FROM audit_events WHERE org_id = p_org AND created_at < p_before;
    GET DIAGNOSTICS removed = ROW_COUNT;
    IF removed > 0 THEN
        INSERT INTO audit_events (id, org_id, actor_user_id, action, target_type, target_id, details)
        VALUES (gen_random_uuid(), p_org, NULL, 'audit.purged', 'org', p_org::text,
                jsonb_build_object(
                    'removed', removed,
                    'older_than', to_char(p_before AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                    'retention_days', round(extract(epoch FROM now() - p_before) / 86400)::int));
    END IF;
    RETURN removed;
END
$$;
REVOKE ALL ON FUNCTION tabayyun_purge_audit_events(uuid, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_purge_audit_events(uuid, timestamptz) TO tabayyun_app;
"""

ORGS_FUNCTION = """
CREATE FUNCTION tabayyun_orgs_with_audit_before(p_before timestamptz) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT o.id FROM orgs o
     WHERE EXISTS (SELECT 1 FROM audit_events e WHERE e.org_id = o.id AND e.created_at < p_before)
$$;
REVOKE ALL ON FUNCTION tabayyun_orgs_with_audit_before(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_orgs_with_audit_before(timestamptz) TO tabayyun_app;
"""


def upgrade() -> None:
    """The purge function and the function that names the orgs it has work in."""
    op.execute(PURGE_FUNCTION)
    op.execute(ORGS_FUNCTION)


def downgrade() -> None:
    """Drop both: from here down, no row leaves `audit_events` again."""
    op.execute(f"DROP FUNCTION {ORGS_SIGNATURE}")
    op.execute(f"DROP FUNCTION {PURGE_SIGNATURE}")
