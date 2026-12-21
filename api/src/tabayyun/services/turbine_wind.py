"""The wind speed `impute.power_curve` estimates a turbine's power from (spec 066).

A correction names no wind-speed series: it is the `wind_speed` member of the `turbine` group
(spec 044) in which the corrected series is the `power` member. The lookup runs in the
caller's session, so the org's row-level security applies to the groups, the members and the
series it reads, and it filters on the scope's workspace as every read of a series does: a
group or a series of another org or another workspace is never found.

The id of the series found is stored with the correction's parameters under
`wind_speed_series_id`, so that a later reader sees what the estimate came from. A client may
not send that key, and the core never sees it.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.authz.scope import Scope
from tabayyun.db.models import Series, SeriesGroup, SeriesGroupMember

POWER_CURVE = "impute.power_curve"
PRECEDENCE = "impute.precedence"
WIND_SPEED_KEY = "wind_speed_series_id"
TURBINE_KIND = "turbine"
POWER_ROLE = "power"
WIND_SPEED_ROLE = "wind_speed"
NOT_A_TURBINE = "the series is not the power member of a turbine group with a wind speed"
KEY_NOT_ALLOWED = f"{WIND_SPEED_KEY} is set by the server and may not be sent"
GROUP_CHANGED = "the wind speed of the turbine group changed since this was proposed; propose it again"


def _steps(params: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The steps of an `impute.precedence`, as far as they are operations."""
    steps = params.get("steps")
    return [s for s in steps if isinstance(s, Mapping)] if isinstance(steps, list) else []


def needs_wind_speed(method: str, params: Mapping[str, Any]) -> bool:
    """Whether the operation, or a step of it, is `impute.power_curve`."""
    if method == POWER_CURVE:
        return True
    return method == PRECEDENCE and any(s.get("method") == POWER_CURVE for s in _steps(params))


def names_wind_speed(params: Mapping[str, Any]) -> bool:
    """Whether the parameters, or those of a step, hold `wind_speed_series_id`."""
    return WIND_SPEED_KEY in params or any(WIND_SPEED_KEY in s for s in _steps(params))


def recorded(method: str, params: Mapping[str, Any], wind_speed_id: uuid.UUID) -> dict[str, Any]:
    """The parameters with the wind-speed series' id beside every `impute.power_curve`: on
    the operation itself, or on each such step of a precedence."""
    if method == POWER_CURVE:
        return {**params, WIND_SPEED_KEY: str(wind_speed_id)}
    out = dict(params)
    if isinstance(out.get("steps"), list):
        out["steps"] = [
            {**s, WIND_SPEED_KEY: str(wind_speed_id)}
            if isinstance(s, Mapping) and s.get("method") == POWER_CURVE
            else s
            for s in out["steps"]
        ]
    return out


def recorded_id(method: str, params: Mapping[str, Any]) -> str | None:
    """The wind-speed series' id stored with the parameters, None when there is none."""
    holders = [params] if method == POWER_CURVE else _steps(params)
    found = [s.get(WIND_SPEED_KEY) for s in holders if WIND_SPEED_KEY in s]
    return str(found[0]) if found else None


def for_core(params: Mapping[str, Any]) -> dict[str, Any]:
    """The parameters as the core takes them: without the recorded wind-speed series."""
    out = {k: v for k, v in params.items() if k != WIND_SPEED_KEY}
    if isinstance(out.get("steps"), list):
        out["steps"] = [
            {k: v for k, v in s.items() if k != WIND_SPEED_KEY} if isinstance(s, Mapping) else s
            for s in out["steps"]
        ]
    return out


async def wind_speed_of(session: AsyncSession, scope: Scope, series_id: uuid.UUID) -> Series | None:
    """The wind-speed series of the turbine whose power `series_id` is, or None.

    The series must be a series of the scope's workspace and the `power` member of exactly
    one `turbine` group of that workspace, and the group must have a `wind_speed` member
    that is a series of the same workspace. Anything else is None: no such group, more than
    one, or a group or a member that is not in the workspace.
    """
    groups = (
        await session.execute(
            select(SeriesGroup.id)
            .join(SeriesGroupMember, SeriesGroupMember.group_id == SeriesGroup.id)
            .join(Series, Series.id == SeriesGroupMember.series_id)
            .where(
                SeriesGroup.org_id == scope.org_id,
                SeriesGroup.workspace_id == scope.workspace_id,
                SeriesGroup.kind == TURBINE_KIND,
                SeriesGroupMember.series_id == series_id,
                SeriesGroupMember.role == POWER_ROLE,
                Series.org_id == scope.org_id,
                Series.workspace_id == scope.workspace_id,
            )
            .limit(2)
        )
    ).scalars()
    found = list(groups)
    if len(found) != 1:
        return None
    members = (
        await session.execute(
            select(Series)
            .join(SeriesGroupMember, SeriesGroupMember.series_id == Series.id)
            .where(
                SeriesGroupMember.group_id == found[0],
                SeriesGroupMember.role == WIND_SPEED_ROLE,
                Series.org_id == scope.org_id,
                Series.workspace_id == scope.workspace_id,
            )
            .limit(2)
        )
    ).scalars()
    wind = list(members)
    return wind[0] if len(wind) == 1 else None
