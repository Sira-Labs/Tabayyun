"""Turbine event-log role (spec 072).

`series_group_members.role` takes `event_log`: the optional member of a `turbine` group
that holds the turbine controller's event log, the sparse series of event codes check 39
(`energy.wind.event_log`) matches stoppages against (at most one, checked by the service
and the core). Only the role check constraint is replaced; the kinds are those of 0027 and
0035, and every role of 0033 (`plant`, `reference`), 0034 (`air_pressure`, `wind_direction`,
`status`) and 0035 (`mean`, `min`, `max`, `std`) stays in the check.

The downgrade refuses while a member with the new role exists: the old constraint cannot
hold it, and deleting a user's group is not a migration's call. A downgrade that goes on
below 0003 drops both tables with every group in them, so there is nothing to hold and
nothing to refuse: it leaves the check as it is for 0003 to drop.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-21 15:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE_CHECK = "ck_series_group_members_role"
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
)
NEW_ROLES = ("event_log",)


def _in(column: str, values: tuple[str, ...]) -> str:
    """`column IN ('a', 'b')` for a check constraint."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _tables_go() -> bool:
    """Whether this downgrade ends below 0003, whose downgrade drops the two tables.

    `env.py` resolves where the command ends (`config.attributes["destination"]`), so a
    relative target such as `-31` or `head-31` counts as the revision it reaches. Without it
    (another environment), the target as typed decides.
    """
    resolved = context.config.attributes.get("destination")
    destination = resolved[0] if resolved else context.get_revision_argument()
    return destination in (None, "base", "0001", "0002")


def upgrade() -> None:
    """The role check with the event-log role."""
    op.drop_constraint(op.f(ROLE_CHECK), "series_group_members", type_="check")
    op.create_check_constraint(op.f(ROLE_CHECK), "series_group_members", _in("role", OLD_ROLES + NEW_ROLES))


def downgrade() -> None:
    """Back to the role check of 0035, unless a member has the new role.

    Raises:
        RuntimeError: a member with role `event_log` exists.
    """
    conn = op.get_bind()
    members = conn.execute(
        sa.text(f"SELECT count(*) FROM series_group_members WHERE NOT ({_in('role', OLD_ROLES)})")  # noqa: S608
    ).scalar_one()
    if members:
        if _tables_go():
            return
        raise RuntimeError(
            f"cannot downgrade below 0036: {members} member(s) with role `event_log` exist. "
            "Remove the event log from the turbine group (PATCH /api/series-groups/{id}) and "
            "run the downgrade again."
        )
    op.drop_constraint(op.f(ROLE_CHECK), "series_group_members", type_="check")
    op.create_check_constraint(op.f(ROLE_CHECK), "series_group_members", _in("role", OLD_ROLES))
