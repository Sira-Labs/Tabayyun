"""Where a licence is enforced (spec 095): the refusals and the questions behind them.

Every function here takes a `Status` (or the process's `Licensing`) and answers at once when
licensing is off: no query, no refusal. The limits count afresh in the caller's transaction
through `tabayyun_licence_usage()` (migration 0047): the counts are of the whole install,
which a tenant's session cannot see by itself. Two requests that race at a limit can pass it
by what each creates; that is accepted (spec 095, behaviour 3).
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun import core
from tabayyun.licence.state import OFF, Licensing, Status

REQUIRED = "licence_required"
LIMIT = "licence_limit"
# The reason a run gives for a check it did not run (`stats.skipped_checks`).
SKIP_REASON = "licence"
# The transaction-local setting `tabayyun_accept_invitations` reads the seat limit from, and
# the one it answers through when it left an invitation open for lack of a seat (0047).
SEAT_LIMIT_SETTING = "tabayyun.max_seats"
SEAT_REFUSED_SETTING = "tabayyun.seats_refused"

USAGE_SQL = text("SELECT series, seats, invited FROM tabayyun_licence_usage()")
SET_SEAT_LIMIT_SQL = text("SELECT set_config('tabayyun.max_seats', :limit, true)")
SEAT_REFUSED_SQL = text("SELECT nullif(current_setting('tabayyun.seats_refused', true), '')")

Limit = Literal["max_series", "max_seats"]


class LicenceRefusedError(Exception):
    """A request the licence does not allow: 403 with `detail` (`create_app` maps it).

    `detail` is `{"code": "licence_required", "feature": name}` for a feature or a pack, and
    `{"code": "licence_limit", "limit": name, "allowed": n, "used": m}` for a limit.
    """

    status = 403

    def __init__(self, detail: dict[str, Any]) -> None:
        super().__init__(detail["code"])
        self.detail = detail

    @classmethod
    def required(cls, feature: str) -> LicenceRefusedError:
        return cls({"code": REQUIRED, "feature": feature})

    @classmethod
    def limit(cls, limit: Limit, allowed: int, used: int) -> LicenceRefusedError:
        return cls({"code": LIMIT, "limit": limit, "allowed": allowed, "used": used})


def licensing_of(request: Request) -> Licensing | None:
    """The api's licensing (`create_app` sets it); None for an app that has none."""
    found: Licensing | None = getattr(request.app.state, "licence", None)
    return found


def status_of(request: Request) -> Status:
    """The licence's state for this request; off for an app without licensing."""
    licensing = licensing_of(request)
    return OFF if licensing is None else licensing.status()


def require_feature(status: Status, feature: str) -> None:
    """Pass when the feature may be used.

    Raises:
        LicenceRefusedError: `licence_required`.
    """
    if not status.allows_feature(feature):
        raise LicenceRefusedError.required(feature)


def feature_gate(feature: str, *, listed: bool = False) -> Callable[[Request], Awaitable[None]]:
    """The dependency of a feature's routes: 403 `licence_required` unless the licence names
    the feature. `create_app` adds it only when licensing is on, so an install without it has
    no dependency that can refuse. `DELETE` passes in every state: what exists can always be
    taken away (a token revoked, a key, a report or a flow deleted), whatever the licence.
    With `listed`, `GET` passes too: the routes only list what exists (embed keys, service
    accounts and their tokens), which an admin must see to take it away."""

    async def gate(request: Request) -> None:
        if request.method == "DELETE" or (listed and request.method in ("GET", "HEAD")):
            return
        require_feature(status_of(request), feature)

    return gate


@dataclass(frozen=True)
class Usage:
    """Counts of the whole install: series, seats (people who are a member of an org and
    not disabled; no service account, not the bootstrap user), and invited people who would
    take a seat on accepting."""

    series: int
    seats: int
    invited: int


async def usage(session: AsyncSession) -> Usage:
    """The counts now, as the session's transaction sees them (its own rows included)."""
    row = (await session.execute(USAGE_SQL)).one()
    return Usage(series=int(row.series), seats=int(row.seats), invited=int(row.invited))


# How long the admin page's counts may be old (spec 095, behaviour 3); a limit check at a
# creation never reads these.
USAGE_CACHE_S = 30.0


async def shown_usage(session: AsyncSession, licensing: Licensing) -> Usage:
    """The counts for the admin page: those of the last 30 seconds when this process has
    them, else counted now."""
    now = time.monotonic()
    cached = licensing.usage_cache
    if cached is not None and 0 <= now - cached[0] < USAGE_CACHE_S and isinstance(cached[1], Usage):
        return cached[1]
    counted = await usage(session)
    licensing.usage_cache = (now, counted)
    return counted


async def check_new_series(session: AsyncSession, status: Status, new: int) -> None:
    """Pass when `new` more series fit the licence; nothing is asked of the database when
    licensing is off, when the licence has no limit, or when nothing would be created.

    Raises:
        LicenceRefusedError: `licence_limit` with `max_series`; the whole batch is refused.
    """
    allowed = status.limit("max_series")
    if allowed is None or new <= 0:
        return
    used = (await usage(session)).series
    if used + new > allowed:
        raise LicenceRefusedError.limit("max_series", allowed, used)


async def set_seat_limit(session: AsyncSession, status: Status) -> bool:
    """Tell the database's invitation function the seat limit for the rest of the session's
    transaction; whether it was told one. Nothing is sent when licensing is off or the
    licence has no seat limit: the function then accepts as it always did."""
    allowed = status.limit("max_seats")
    if allowed is None:
        return False
    await session.execute(SET_SEAT_LIMIT_SQL, {"limit": str(allowed)})
    return True


async def seats_refused(session: AsyncSession) -> int | None:
    """After a sign-in or an acceptance under a seat limit: the seats in use when an
    invitation was left open for lack of one, or None when none was."""
    found = (await session.execute(SEAT_REFUSED_SQL)).scalar_one_or_none()
    return None if found is None else int(found)


# Checks


@dataclass(frozen=True)
class Checks:
    """A run's checks after the licence: what the core runs and what was left out."""

    configs: list[dict[str, Any]] | None
    denied: tuple[str, ...] = ()

    @property
    def skipped(self) -> list[dict[str, str]]:
        """The entries of a series' skipped checks, as a plugin check that did not run has."""
        return [{"check": check_id, "reason": SKIP_REASON} for check_id in self.denied]


def default_checks(*, groups: bool) -> list[dict[str, Any]]:
    """The core's default set written out, as it builds it when it is given no configs: every
    single-series check with its default parameters, and with `groups` (a dataset run) the
    checks across series after them."""
    ids = [c["id"] for c in core.check_catalogue()] if groups else core.builtin_checks()
    return [{"id": check_id, "params": None} for check_id in ids]


def builtin_checks(status: Status, configs: list[dict[str, Any]] | None, *, groups: bool = True) -> Checks:
    """The built-in checks a run may run. `configs` None is the core's default set
    (`default_checks`). Unchanged (the same object, None included) when licensing is off or
    every check is allowed; otherwise the allowed ones, and the ids that were left out in
    their order."""
    if not status.enforced:
        return Checks(configs)
    wanted = configs if configs is not None else default_checks(groups=groups)
    denied = tuple(dict.fromkeys(c["id"] for c in wanted if not status.allows_check(c["id"])))
    if not denied:
        return Checks(configs)
    return Checks([c for c in wanted if c["id"] not in denied], denied)


def denied_ids(status: Status, check_ids: Iterable[str]) -> list[str]:
    """Those of the ids the licence does not allow, in their order, each once."""
    if not status.enforced:
        return []
    return list(dict.fromkeys(i for i in check_ids if not status.allows_check(i)))


def mark_catalogue(status: Status, catalogue: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The check catalogue for the suite editor: with licensing on, every check the licence
    does not allow carries `licensed: false`. Off, the entries are as they were."""
    if not status.enforced:
        return [dict(c) for c in catalogue]
    return [dict(c) if status.allows_check(str(c["id"])) else {**c, "licensed": False} for c in catalogue]


__all__ = [
    "LIMIT",
    "OFF",
    "REQUIRED",
    "SKIP_REASON",
    "Checks",
    "LicenceRefusedError",
    "Usage",
    "builtin_checks",
    "check_new_series",
    "denied_ids",
    "feature_gate",
    "licensing_of",
    "mark_catalogue",
    "require_feature",
    "seats_refused",
    "set_seat_limit",
    "shown_usage",
    "status_of",
    "usage",
]
