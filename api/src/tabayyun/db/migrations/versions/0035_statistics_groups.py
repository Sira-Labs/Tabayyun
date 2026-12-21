"""Statistics groups (spec 071).

`series_groups.kind` takes `statistics` and `series_group_members.role` takes `mean`, `min`,
`max` and `std`: the two check constraints are replaced, as 0026 did for irradiance groups,
0027 for turbine groups, 0033 for reference groups and 0034 for the turbine IEC filter
roles. Which roles a kind takes, and how many of each, is checked by the service and the
core.

The downgrade refuses while a statistics group or a member with one of the new roles exists:
the old constraints cannot hold them, and deleting a user's groups is not a migration's call.
A downgrade that goes on below 0003 drops both tables with every group in them, so there is
nothing to hold and nothing to refuse: it leaves the checks as they are for 0003 to drop.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-21 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND_CHECK = "ck_series_groups_kind"
ROLE_CHECK = "ck_series_group_members_role"
OLD_KINDS = ("related", "redundant", "balance", "metering", "irradiance", "turbine", "reference")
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
)
NEW_KINDS = ("statistics",)
NEW_ROLES = ("mean", "min", "max", "std")


def _in(column: str, values: tuple[str, ...]) -> str:
    """`column IN ('a', 'b')` for a check constraint."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _replace_checks(kinds: tuple[str, ...], roles: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(KIND_CHECK), "series_groups", type_="check")
    op.create_check_constraint(op.f(KIND_CHECK), "series_groups", _in("kind", kinds))
    op.drop_constraint(op.f(ROLE_CHECK), "series_group_members", type_="check")
    op.create_check_constraint(op.f(ROLE_CHECK), "series_group_members", _in("role", roles))


def _tables_go() -> bool:
    """Whether this downgrade ends below 0003, whose downgrade drops the two tables.

    `env.py` resolves where the command ends (`config.attributes["destination"]`), so a
    relative target such as `-30` or `head-30` counts as the revision it reaches. Without it
    (another environment), the target as typed decides.
    """
    resolved = context.config.attributes.get("destination")
    destination = resolved[0] if resolved else context.get_revision_argument()
    return destination in (None, "base", "0001", "0002")


def upgrade() -> None:
    """Both checks with the new values."""
    _replace_checks(OLD_KINDS + NEW_KINDS, OLD_ROLES + NEW_ROLES)


def downgrade() -> None:
    """Back to the checks of 0033, unless rows use the new values.

    Raises:
        RuntimeError: statistics groups, or members with a statistics role, exist.
    """
    # Counted as "what the old checks cannot hold", not as "what this revision added": on the
    # way below 0003 a later revision leaves its own kinds in place, and they are in the way too.
    conn = op.get_bind()
    groups = conn.execute(
        sa.text(f"SELECT count(*) FROM series_groups WHERE NOT ({_in('kind', OLD_KINDS)})")  # noqa: S608
    ).scalar_one()
    members = conn.execute(
        sa.text(f"SELECT count(*) FROM series_group_members WHERE NOT ({_in('role', OLD_ROLES)})")  # noqa: S608
    ).scalar_one()
    if groups or members:
        if _tables_go():
            return
        raise RuntimeError(
            f"cannot downgrade below 0035: {groups} statistics group(s) and {members} member(s) with "
            "a statistics role exist. Delete the statistics groups (DELETE /api/series-groups/{id}) "
            "and run the downgrade again."
        )
    _replace_checks(OLD_KINDS, OLD_ROLES)
