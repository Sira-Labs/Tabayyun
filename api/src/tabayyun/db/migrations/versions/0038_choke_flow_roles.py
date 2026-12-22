"""Choke and flow roles for well groups (spec 077).

`series_group_members.role` takes `choke` and `flow`: the opening of a well's choke and the
flow it controls (check `tby.choke_flow`, spec 077). The role check constraint is replaced;
the kinds of 0037 and every role up to 0037 (`signal`, `state` included) stay in it. Which
roles a kind takes, and how many of each, is checked by the service and the core.

The downgrade refuses while a member with one of the new roles exists: the old constraint
cannot hold it, and deleting a user's groups is not a migration's call. A downgrade that
goes on below 0003 drops both tables with every group in them, so there is nothing to hold
and nothing to refuse.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-22 03:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND_CHECK = "ck_series_groups_kind"
ROLE_CHECK = "ck_series_group_members_role"
KINDS = (
    "related",
    "redundant",
    "balance",
    "metering",
    "irradiance",
    "turbine",
    "reference",
    "statistics",
    "well",
)
OLD_ROLES = (
    "member",
    "input",
    "output",
    "interval",
    "register",
    "reactive",
    "ghi",
    "dni",
    "dhi",
    "power",
    "wind_speed",
    "temperature",
    "air_pressure",
    "wind_direction",
    "status",
    "plant",
    "reference",
    "mean",
    "min",
    "max",
    "std",
    "event_log",
    "signal",
    "state",
)
NEW_ROLES = ("choke", "flow")


def _in(column: str, values: tuple[str, ...]) -> str:
    """`column IN ('a', 'b')` for a check constraint."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _replace_role_check(roles: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(ROLE_CHECK), "series_group_members", type_="check")
    op.create_check_constraint(op.f(ROLE_CHECK), "series_group_members", _in("role", roles))


def _tables_go() -> bool:
    """Whether this downgrade ends below 0003, whose downgrade drops the two tables."""
    resolved = context.config.attributes.get("destination")
    destination = resolved[0] if resolved else context.get_revision_argument()
    return destination in (None, "base", "0001", "0002")


def upgrade() -> None:
    """The role check with `choke` and `flow` (the kind check of 0037 is unchanged)."""
    _replace_role_check(OLD_ROLES + NEW_ROLES)


def downgrade() -> None:
    """Back to the roles of 0037, unless a member with a new role exists.

    Raises:
        RuntimeError: a member with the role `choke` or `flow` exists.
    """
    conn = op.get_bind()
    members = conn.execute(
        sa.text(f"SELECT count(*) FROM series_group_members WHERE NOT ({_in('role', OLD_ROLES)})")  # noqa: S608
    ).scalar_one()
    if members:
        if _tables_go():
            return
        raise RuntimeError(
            f"cannot downgrade below 0038: {members} member(s) with the role `choke` or `flow` "
            "exist. Delete those members (PATCH /api/series-groups/{id}) and run the downgrade again."
        )
    _replace_role_check(OLD_ROLES)
