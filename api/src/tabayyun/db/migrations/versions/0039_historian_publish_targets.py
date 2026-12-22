"""Historian publish targets (spec 085, ADR-0033).

`publish_targets.type` takes `pi_web_api` and `opc_ua`: a target that writes a series'
corrected layer into a tag of its own on a PI or OPC UA source. The type check constraint is
replaced; nothing else changes (`config` is JSON, `publications.location` and `.error` are text).

The downgrade refuses while a target of one of the new types exists: the old constraint
cannot hold it, and deleting a workspace's targets with their publication history is not a
migration's call. A downgrade that goes on below 0022 drops the table with every target in
it, so there is nothing to hold and nothing to refuse.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-22 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0039"
# Another open pull request (#196) also adds a 0039: whichever merges second takes the next
# number and re-points its `down_revision`.
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TYPE_CHECK = "ck_publish_targets_type"
OLD_TYPES = ("parquet", "sql_table")
NEW_TYPES = ("pi_web_api", "opc_ua")


def _in(column: str, values: tuple[str, ...]) -> str:
    """`column IN ('a', 'b')` for a check constraint."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _replace_type_check(types: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(TYPE_CHECK), "publish_targets", type_="check")
    op.create_check_constraint(op.f(TYPE_CHECK), "publish_targets", _in("type", types))


def _table_goes() -> bool:
    """Whether this downgrade ends below 0022, whose downgrade drops the table."""
    resolved = context.config.attributes.get("destination")
    destination = resolved[0] if resolved else context.get_revision_argument()
    if destination in (None, "base"):
        return True
    return isinstance(destination, str) and destination.isdigit() and int(destination) < 22


def upgrade() -> None:
    """The type check with `pi_web_api` and `opc_ua`."""
    _replace_type_check(OLD_TYPES + NEW_TYPES)


def downgrade() -> None:
    """Back to the types of 0022, unless a historian target exists.

    Raises:
        RuntimeError: a target of the type `pi_web_api` or `opc_ua` exists.
    """
    conn = op.get_bind()
    targets = conn.execute(
        sa.text("SELECT count(*) FROM publish_targets WHERE type IN ('pi_web_api', 'opc_ua')")
    ).scalar_one()
    if targets:
        if _table_goes():
            return
        raise RuntimeError(
            f"cannot downgrade below 0039: {targets} publish target(s) of the type `pi_web_api` or "
            "`opc_ua` exist. Delete those targets (DELETE /api/publish-targets/{id}) and run the "
            "downgrade again."
        )
    _replace_type_check(OLD_TYPES)
