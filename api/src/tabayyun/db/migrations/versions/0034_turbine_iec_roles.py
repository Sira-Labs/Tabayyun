"""Turbine IEC filter roles (spec 069).

`series_group_members.role` takes `air_pressure`, `wind_direction` and `status`: the optional
members of a `turbine` group the IEC 61400-12-1 filter of check 30 reads (at most one each,
checked by the service and the core). Only the role check constraint is replaced; the kinds
are those of 0027, and the roles `plant` and `reference` of 0033 stay in the check.

The downgrade refuses while a member with one of the new roles exists: the old constraint
cannot hold it, and deleting a user's group is not a migration's call. A downgrade that goes
on below 0003 drops both tables with every group in them, so there is nothing to hold and
nothing to refuse: it leaves the check as it is for 0003 to drop.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-21 06:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0034"
down_revision: str | None = "0033"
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
    "plant",
    "reference",
)
NEW_ROLES = ("air_pressure", "wind_direction", "status")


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
    """The role check with the three IEC filter roles."""
    op.drop_constraint(op.f(ROLE_CHECK), "series_group_members", type_="check")
    op.create_check_constraint(op.f(ROLE_CHECK), "series_group_members", _in("role", OLD_ROLES + NEW_ROLES))


def downgrade() -> None:
    """Back to the role check of 0033, unless a member has one of the new roles.

    Raises:
        RuntimeError: a member with role `air_pressure`, `wind_direction` or `status` exists.
    """
    conn = op.get_bind()
    members = conn.execute(
        sa.text(f"SELECT count(*) FROM series_group_members WHERE NOT ({_in('role', OLD_ROLES)})")  # noqa: S608
    ).scalar_one()
    if members:
        if _tables_go():
            return
        raise RuntimeError(
            f"cannot downgrade below 0034: {members} member(s) with role `air_pressure`, "
            "`wind_direction` or `status` exist. Remove those series from the turbine groups "
            "(PATCH /api/series-groups/{id}) and run the downgrade again."
        )
    op.drop_constraint(op.f(ROLE_CHECK), "series_group_members", type_="check")
    op.create_check_constraint(op.f(ROLE_CHECK), "series_group_members", _in("role", OLD_ROLES))
