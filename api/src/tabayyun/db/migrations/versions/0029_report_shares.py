"""Shares of a report (spec 049).

- `shares.resource_type` also takes `report`, and such a share names its report in
  `resource_id`, as a series share names its series;
- `tabayyun_expire_shares(now)` also ends a live report share whose report is gone
  (`resource_deleted`). Deleting a report through the API ends its shares in the same
  transaction; the function is for whatever else removes a report.

The function is replaced in place, so it keeps its owner and the grants of 0024.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-14 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "shares"
TYPES = "ck_shares_resource_type"
RESOURCE = "ck_shares_resource"
# A share whose series or report is gone ends as `resource_deleted` even when it has also
# expired. `{orphan}` is the condition that says so.
EXPIRE_FUNCTION = """
CREATE OR REPLACE FUNCTION tabayyun_expire_shares(p_now timestamptz)
RETURNS integer
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    WITH ended AS (
        UPDATE shares s
           SET ended_at = p_now,
               ended_reason = CASE WHEN {orphan} THEN 'resource_deleted' ELSE 'expired' END,
               token_hash = NULL, password_hash = NULL, updated_at = p_now
         WHERE s.ended_at IS NULL
           AND ((s.expires_at IS NOT NULL AND s.expires_at <= p_now) OR {orphan})
        RETURNING 1)
    SELECT count(*)::integer FROM ended
$$;
"""
GONE = "(s.resource_type = '{kind}' AND NOT EXISTS (SELECT 1 FROM {table} x WHERE x.id = s.resource_id))"
SERIES_GONE = GONE.format(kind="series", table="series")
REPORT_GONE = GONE.format(kind="report", table="reports")


def _checks(types: str, with_id: str) -> None:
    """Replace the two CHECKs on what a share names, without validating them: a validating
    ADD CONSTRAINT would scan `shares` while its lock keeps every reader and writer out."""
    op.drop_constraint(op.f(TYPES), TABLE, type_="check")
    op.drop_constraint(op.f(RESOURCE), TABLE, type_="check")
    op.create_check_constraint(op.f(TYPES), TABLE, f"resource_type IN ({types})", postgresql_not_valid=True)
    op.create_check_constraint(
        op.f(RESOURCE), TABLE, f"({with_id}) = (resource_id IS NOT NULL)", postgresql_not_valid=True
    )


def _validate() -> None:
    """Validate the two CHECKs after the rest has committed, outside a transaction: the scan
    then lets reads and writes of `shares` go on. New rows are checked from the moment the
    constraints exist. Validating a valid constraint does nothing, and the steps before it
    can be repeated, so an upgrade interrupted here is simply run again."""
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE {TABLE} VALIDATE CONSTRAINT {TYPES}")
        op.execute(f"ALTER TABLE {TABLE} VALIDATE CONSTRAINT {RESOURCE}")


def upgrade() -> None:
    """`report` joins the resource types and names a row; the job's function looks for
    reports that are gone."""
    _checks("'series', 'findings', 'overview', 'report'", "resource_type IN ('series', 'report')")
    op.execute(EXPIRE_FUNCTION.format(orphan=f"({SERIES_GONE} OR {REPORT_GONE})"))
    _validate()


def downgrade() -> None:
    """The table of 0024 cannot hold a report share: they are deleted, live or ended (a
    link's token cannot be restored by a later upgrade). Then the CHECKs and the function
    are as 0024 made them."""
    op.execute("DELETE FROM shares WHERE resource_type = 'report'")
    _checks("'series', 'findings', 'overview'", "resource_type = 'series'")
    op.execute(EXPIRE_FUNCTION.format(orphan=SERIES_GONE))
    _validate()
