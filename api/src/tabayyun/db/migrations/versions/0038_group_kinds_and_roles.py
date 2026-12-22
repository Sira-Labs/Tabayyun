"""Proving and alarm groups and the choke, flow and factor roles (specs 077, 082).

`series_groups.kind` takes `proving` and `alarm` (spec 082, ADR-0032) and
`series_group_members.role` takes `choke` and `flow` (spec 077) and `factor` (spec 082): the
opening of a well's choke and the flow it controls (check `tby.choke_flow`), a meter's proving
history (the meter factor of each proving and the lowest and highest factor of its runs; check
`tby.meter_factor_drift`) and the alarm state series of one operator area (check
`tby.alarm_kpis`, the `alarm` kind reuses the `member` role). Both check constraints are
replaced; the kinds and roles of 0033 (`plant`, `reference`), 0034 (`air_pressure`,
`wind_direction`, `status`), 0035 (`mean`, `min`, `max`, `std`), 0036 (`event_log`) and 0037
(`well`, `signal`, `state`) stay in them. Which roles a kind takes, and how many of each, is
checked by the service and the core.

The downgrade refuses while a proving or alarm group, or a member with the role `choke`,
`flow` or `factor`, exists: the old constraints cannot hold them, and deleting a user's
groups is not a migration's call. A downgrade that goes on below 0003 drops both tables with
every group in them, so there is nothing to hold and nothing to refuse: it leaves the checks
as they are for 0003 to drop.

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
OLD_KINDS = (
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
NEW_KINDS = ("proving", "alarm")
NEW_ROLES = ("choke", "flow", "factor")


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
    relative target such as `-32` or `head-32` counts as the revision it reaches. Without it
    (another environment), the target as typed decides.
    """
    resolved = context.config.attributes.get("destination")
    destination = resolved[0] if resolved else context.get_revision_argument()
    return destination in (None, "base", "0001", "0002")


def upgrade() -> None:
    """Both checks with the new values."""
    _replace_checks(OLD_KINDS + NEW_KINDS, OLD_ROLES + NEW_ROLES)


def downgrade() -> None:
    """Back to the checks of 0037, unless rows use the new values.

    Raises:
        RuntimeError: proving or alarm groups, or members with the choke, flow or factor role,
            exist.
    """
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
            f"cannot downgrade below 0038: {groups} proving or alarm group(s) and {members} "
            "member(s) with the role `choke`, `flow` or `factor` exist. Delete those groups or "
            "members and run the downgrade again."
        )
    _replace_checks(OLD_KINDS, OLD_ROLES)
