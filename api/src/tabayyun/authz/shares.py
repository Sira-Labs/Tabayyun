"""Who may read through a share, and what (spec 040, ADR-0020): the one place that decides.

A share opens its own read-only routes and no others. `resolve_link` (a token, no login) and
`resolve_grant` (the share's user, or a member of its team) answer with a `ShareAccess`: the
share's workspace, its resource and its scope, which was fixed when the share was made. Every
refusal is one `ShareNotFoundError`, whatever the reason, so that a guesser learns nothing
from it; the reason goes to the log, without the token. Neither function reads
`authorize()`, and a link's reader is not a `Principal`.

The scope and its window are parsed, normalised, resolved and clamped by the pure functions
at the top of this module.
"""

from __future__ import annotations

import hmac
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import unquote

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.authz.scope import Principal, Scope
from tabayyun.db.models import (
    FINDING_STATUSES,
    OrgMembership,
    Report,
    Series,
    Share,
    Team,
    TeamMember,
    User,
    Workspace,
)
from tabayyun.services import share_secrets

log = structlog.get_logger()

RESOURCE_TYPES = ("series", "findings", "overview", "report")
# The table of the row a share of the type names; the other types name the workspace.
RESOURCE_TABLES: dict[str, type[Series] | type[Report]] = {"series": Series, "report": Report}
LAYERS = ("raw", "corrected")
SEVERITIES = ("low", "medium", "high", "critical")
DEFAULT_STATUSES = ("open", "acked")
OVERVIEW_DAYS = (7, 30, 90)
DEFAULT_OVERVIEW_DAYS = 30
MAX_LAST_DAYS = 3650
MAX_CHECK_ID = 128
MAX_FINDINGS_ASSET = 512
MAX_OVERVIEW_ASSET = 200
DAY_NS = 86_400 * 10**9
# Window bounds are ns since the epoch within what the core and the database hold.
MIN_NS = 0
MAX_NS = 2**63 - 1

BY_TOKEN_SQL = text("SELECT id, org_id FROM tabayyun_share_by_token(:hash)")


class ShareNotFoundError(Exception):
    """The share does not exist for whoever asks: unknown, ended, expired, switched off, its
    resource gone, or not theirs. The API answers every one of them with the same 404."""


class PasswordRequiredError(Exception):
    """The link has a password and the request brought none: 401 `password_required`."""


class PasswordWrongError(Exception):
    """The request's password is not the link's: 401 `password_wrong`."""


class ScopeError(ValueError):
    """A scope that is refused at creation; `field` names the offending part."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


class OutsideScopeError(Exception):
    """A requested window that lies wholly outside the share's: 422 `outside_scope`."""


# Scope: typed, parsed from and written to the stored JSON


@dataclass(frozen=True)
class FixedWindow:
    """`[from_ns, to_ns)`, ns since the epoch."""

    from_ns: int
    to_ns: int


@dataclass(frozen=True)
class RelativeWindow:
    """The `last_days` days before the moment of reading."""

    last_days: int


WindowSpec = FixedWindow | RelativeWindow | None


@dataclass(frozen=True)
class SeriesScope:
    """A series share: the layer that is read and the window that may be seen."""

    layer: Literal["raw", "corrected"] = "raw"
    window: WindowSpec = None


@dataclass(frozen=True)
class StoredFilter:
    """The filter of a findings share. `statuses` None is every status."""

    series_id: uuid.UUID | None = None
    check_id: str | None = None
    severities: tuple[str, ...] | None = None
    statuses: tuple[str, ...] | None = DEFAULT_STATUSES
    asset: str | None = None
    source: uuid.UUID | None = None


@dataclass(frozen=True)
class FindingsScope:
    """A findings share: the list's filter and the window findings must overlap."""

    filter: StoredFilter = StoredFilter()
    window: WindowSpec = None


@dataclass(frozen=True)
class OverviewScope:
    """An overview share: the overview's parameters."""

    days: int = DEFAULT_OVERVIEW_DAYS
    asset: str | None = None
    source: uuid.UUID | None = None


@dataclass(frozen=True)
class ReportScope:
    """A report share (spec 049): the report with every issue it keeps. Nothing narrows it,
    so the scope has no key."""


ShareScope = SeriesScope | FindingsScope | OverviewScope | ReportScope


def _object(value: object, field: str, allowed: tuple[str, ...]) -> Mapping[str, Any]:
    """`value` as an object with no key outside `allowed`."""
    if not isinstance(value, Mapping):
        raise ScopeError(field, "must be an object")
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ScopeError(field, f"unknown keys: {', '.join(unknown)}")
    return value


def _integer(value: object, field: str) -> int:
    """A JSON integer; a boolean or a float is refused."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScopeError(field, "must be an integer")
    return value


def _uuid(value: object, field: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        raise ScopeError(field, "must be an id")
    try:
        return uuid.UUID(value)
    except ValueError:
        raise ScopeError(field, "must be an id") from None


def _text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScopeError(field, "must be a non-empty string")
    cleaned = value.strip()
    if len(cleaned) > limit:
        raise ScopeError(field, f"must have at most {limit} characters")
    if not cleaned.isprintable():
        # Control characters; a NUL could not even be stored in the scope's JSON.
        raise ScopeError(field, "must not contain control characters")
    return cleaned


def _choices(value: object, field: str, allowed: tuple[str, ...]) -> tuple[str, ...]:
    """A comma list or an array of `allowed` values, without repeats, in `allowed`'s order."""
    if isinstance(value, str):
        items: list[object] = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, list | tuple):
        items = list(value)
    else:
        raise ScopeError(field, f"must be a list of {', '.join(allowed)}")
    if not items or any(not isinstance(item, str) or item not in allowed for item in items):
        raise ScopeError(field, f"must be a list of {', '.join(allowed)}")
    return tuple(name for name in allowed if name in items)


def parse_window(value: object, field: str = "scope.window") -> WindowSpec:
    """`null`, `{"from_ns", "to_ns"}` or `{"last_days"}`.

    Raises:
        ScopeError: any other shape, bounds out of order or out of range.
    """
    if value is None:
        return None
    window = _object(value, field, ("from_ns", "to_ns", "last_days"))
    if set(window) == {"last_days"}:
        days = _integer(window["last_days"], f"{field}.last_days")
        if not 1 <= days <= MAX_LAST_DAYS:
            raise ScopeError(f"{field}.last_days", f"must be between 1 and {MAX_LAST_DAYS}")
        return RelativeWindow(last_days=days)
    if set(window) == {"from_ns", "to_ns"}:
        start = _integer(window["from_ns"], f"{field}.from_ns")
        end = _integer(window["to_ns"], f"{field}.to_ns")
        if not (MIN_NS <= start and end <= MAX_NS):
            raise ScopeError(field, "from_ns and to_ns must be ns since the epoch")
        if start >= end:
            raise ScopeError(field, "from_ns must be before to_ns")
        return FixedWindow(from_ns=start, to_ns=end)
    raise ScopeError(field, "must be null, {from_ns, to_ns} or {last_days}")


def _parse_filter(value: object) -> StoredFilter:
    field = "scope.filter"
    if value is None:
        return StoredFilter()
    raw = _object(value, field, ("series_id", "check_id", "severity", "status", "asset", "source"))
    statuses: tuple[str, ...] | None = DEFAULT_STATUSES
    if raw.get("status") is not None:
        statuses = (
            None if raw["status"] == "all" else _choices(raw["status"], f"{field}.status", FINDING_STATUSES)
        )
    return StoredFilter(
        series_id=None if raw.get("series_id") is None else _uuid(raw["series_id"], f"{field}.series_id"),
        check_id=None
        if raw.get("check_id") is None
        else _text(raw["check_id"], f"{field}.check_id", MAX_CHECK_ID),
        severities=(
            None
            if raw.get("severity") is None
            else _choices(raw["severity"], f"{field}.severity", SEVERITIES)
        ),
        statuses=statuses,
        asset=None if raw.get("asset") is None else _text(raw["asset"], f"{field}.asset", MAX_FINDINGS_ASSET),
        source=None if raw.get("source") is None else _uuid(raw["source"], f"{field}.source"),
    )


def parse_scope(resource_type: str, value: object) -> ShareScope:
    """The scope of a share of `resource_type`; a missing scope or key takes its default
    (the raw layer, no window, open and acknowledged findings, 30 days). A report's scope
    has no key at all.

    Raises:
        ScopeError: an unknown resource type, an unknown key, or a value that is refused.
    """
    raw: object = {} if value is None else value
    if resource_type == "series":
        scope = _object(raw, "scope", ("layer", "window"))
        layer = scope.get("layer", "raw")
        if layer not in LAYERS:
            raise ScopeError("scope.layer", f"must be one of {', '.join(LAYERS)}")
        return SeriesScope(layer=layer, window=parse_window(scope.get("window")))
    if resource_type == "findings":
        scope = _object(raw, "scope", ("filter", "window"))
        return FindingsScope(
            filter=_parse_filter(scope.get("filter")), window=parse_window(scope.get("window"))
        )
    if resource_type == "overview":
        scope = _object(raw, "scope", ("days", "asset", "source"))
        days = _integer(scope.get("days", DEFAULT_OVERVIEW_DAYS), "scope.days")
        if days not in OVERVIEW_DAYS:
            raise ScopeError("scope.days", f"must be one of {', '.join(map(str, OVERVIEW_DAYS))}")
        return OverviewScope(
            days=days,
            asset=None
            if scope.get("asset") is None
            else _text(scope["asset"], "scope.asset", MAX_OVERVIEW_ASSET),
            source=None if scope.get("source") is None else _uuid(scope["source"], "scope.source"),
        )
    if resource_type == "report":
        _object(raw, "scope", ())
        return ReportScope()
    raise ScopeError("resource_type", f"must be one of {', '.join(RESOURCE_TYPES)}")


def window_to_json(window: WindowSpec) -> dict[str, int] | None:
    if window is None:
        return None
    if isinstance(window, RelativeWindow):
        return {"last_days": window.last_days}
    return {"from_ns": window.from_ns, "to_ns": window.to_ns}


def scope_to_json(scope: ShareScope) -> dict[str, Any]:
    """The normalised scope as it is stored and shown; `parse_scope` reads it back unchanged."""
    if isinstance(scope, SeriesScope):
        return {"layer": scope.layer, "window": window_to_json(scope.window)}
    if isinstance(scope, FindingsScope):
        chosen = scope.filter
        stored: dict[str, Any] = {}
        if chosen.series_id is not None:
            stored["series_id"] = str(chosen.series_id)
        if chosen.check_id is not None:
            stored["check_id"] = chosen.check_id
        if chosen.severities is not None:
            stored["severity"] = list(chosen.severities)
        stored["status"] = "all" if chosen.statuses is None else list(chosen.statuses)
        if chosen.asset is not None:
            stored["asset"] = chosen.asset
        if chosen.source is not None:
            stored["source"] = str(chosen.source)
        return {"filter": stored, "window": window_to_json(scope.window)}
    if isinstance(scope, ReportScope):
        return {}
    overview: dict[str, Any] = {"days": scope.days}
    if scope.asset is not None:
        overview["asset"] = scope.asset
    if scope.source is not None:
        overview["source"] = str(scope.source)
    return overview


def window_of(scope: ShareScope) -> WindowSpec:
    """The window of a scope; an overview has none (its days are a parameter, not a limit),
    and neither has a report (each issue has its own)."""
    return None if isinstance(scope, OverviewScope | ReportScope) else scope.window


def resolve_window(window: WindowSpec, now_ns: int) -> tuple[int, int] | None:
    """The window as `[from_ns, to_ns)` at the moment `now_ns`; None is no limit."""
    if window is None:
        return None
    if isinstance(window, RelativeWindow):
        return max(MIN_NS, now_ns - window.last_days * DAY_NS), now_ns
    return window.from_ns, window.to_ns


def clamp_window(requested: tuple[int, int], allowed: tuple[int, int] | None) -> tuple[int, int]:
    """The part of `requested` inside `allowed` (all of it when nothing limits).

    Raises:
        OutsideScopeError: no part of the request lies inside the allowed window.
    """
    if allowed is None:
        return requested
    start, end = max(requested[0], allowed[0]), min(requested[1], allowed[1])
    if start >= end:
        raise OutsideScopeError
    return start, end


def window_inside(extent: tuple[int, int], allowed: tuple[int, int] | None) -> tuple[int, int] | None:
    """The part of `extent` (what exists) inside `allowed`; None when they do not meet."""
    try:
        return clamp_window(extent, allowed)
    except OutsideScopeError:
        return None


def trailing(window: tuple[int, int], span_ns: int) -> tuple[int, int]:
    """The last `span_ns` of `window`, or all of it when it is shorter."""
    return max(window[0], window[1] - span_ns), window[1]


# Access


@dataclass(frozen=True)
class ShareAccess:
    """What a resolved share lets its reader see: one resource of one workspace, in a scope."""

    share_id: uuid.UUID
    org_id: uuid.UUID
    workspace_id: uuid.UUID
    resource_type: str
    resource_id: uuid.UUID | None
    scope: ShareScope
    role: str
    subject_type: str
    expires_at: datetime | None

    @property
    def reader_scope(self) -> Scope:
        """The workspace the read services are called with."""
        return Scope(org_id=self.org_id, workspace_id=self.workspace_id)

    def window_at(self, now_ns: int) -> tuple[int, int] | None:
        """The scope's window at `now_ns`."""
        return resolve_window(window_of(self.scope), now_ns)


@dataclass(frozen=True)
class LinkRef:
    """The share a token names and its org: all that is known before the org's session opens."""

    share_id: uuid.UUID
    org_id: uuid.UUID
    token_hash: bytes


def _refuse(reason: str, **context: object) -> ShareNotFoundError:
    log.info("share.refused", reason=reason, **context)
    return ShareNotFoundError(reason)


def live(share: Share, now: datetime) -> bool:
    """Whether the share has neither ended nor passed its expiry (the job may not have run)."""
    return share.ended_at is None and (share.expires_at is None or share.expires_at > now)


async def _access(session: AsyncSession, share: Share, door: str) -> ShareAccess:
    """The access of a share that passed its door's checks: its workspace and its resource
    must still exist, and its stored scope must still parse."""
    context = {"share_id": str(share.id), "door": door}
    workspace = await session.scalar(
        select(Workspace.id).where(Workspace.id == share.workspace_id, Workspace.org_id == share.org_id)
    )
    if workspace is None:
        raise _refuse("workspace_gone", **context)
    table = RESOURCE_TABLES.get(share.resource_type)
    if table is not None:
        row = await session.scalar(
            select(table.id).where(table.id == share.resource_id, table.workspace_id == share.workspace_id)
        )
        if share.resource_id is None or row is None:
            raise _refuse("resource_gone", **context)
    elif share.resource_type not in RESOURCE_TYPES or share.resource_id is not None:
        raise _refuse("unknown_resource", **context)
    try:
        scope = parse_scope(share.resource_type, share.scope)
    except ScopeError:
        raise _refuse("scope_unreadable", **context) from None
    return ShareAccess(
        share_id=share.id,
        org_id=share.org_id,
        workspace_id=share.workspace_id,
        resource_type=share.resource_type,
        resource_id=share.resource_id,
        scope=scope,
        role=share.role,
        subject_type=share.subject_type,
        expires_at=share.expires_at,
    )


async def find_link(factory: async_sessionmaker[AsyncSession], secret: str | None, token: str) -> LinkRef:
    """The share and org a link token names, looked up by its keyed hash on a session without
    a tenant context. A token of another shape is not hashed, and without a session secret no
    link exists.

    Raises:
        ShareNotFoundError: no live link has this token.
    """
    if secret is None or not share_secrets.well_formed(token):
        raise _refuse("malformed" if secret is not None else "no_secret", door="link")
    hashed = share_secrets.link_token_hash(secret, token)
    async with factory() as session, session.begin():
        row = (await session.execute(BY_TOKEN_SQL, {"hash": hashed})).first()
    if row is None:
        raise _refuse("unknown_token", door="link")
    return LinkRef(share_id=row.id, org_id=row.org_id, token_hash=hashed)


async def resolve_link(
    session: AsyncSession, ref: LinkRef, *, now: datetime
) -> tuple[ShareAccess, str | None]:
    """The access a link gives and its password hash (None without a password), read in the
    org's session: the share must be the link the token named, live, in a workspace with
    links switched on, and its resource must exist. The password is the caller's next step
    (`check_password`), after the rate limits.

    Raises:
        ShareNotFoundError: any of these fails.
    """
    context = {"share_id": str(ref.share_id), "door": "link"}
    share = await session.scalar(
        select(Share).where(
            Share.id == ref.share_id, Share.org_id == ref.org_id, Share.subject_type == "link"
        )
    )
    if share is None or share.token_hash is None or share.subject_id is not None:
        raise _refuse("not_a_link", **context)
    if not hmac.compare_digest(share.token_hash, ref.token_hash):
        raise _refuse("token_mismatch", **context)
    # A link always expires: one without an expiry is refused rather than read as endless.
    if share.ended_at is not None or share.expires_at is None or share.expires_at <= now:
        raise _refuse("ended_or_expired", **context)
    links_on = await session.scalar(
        select(Workspace.public_links).where(
            Workspace.id == share.workspace_id, Workspace.org_id == share.org_id
        )
    )
    if links_on is not True:
        raise _refuse("links_disabled", **context)
    return await _access(session, share, "link"), share.password_hash


async def check_password(stored: str | None, presented: str | None) -> None:
    """Pass a link without a password, or one whose password was presented (as its header
    carries it: percent-encoded UTF-8, which plain ASCII without `%` already is).

    Raises:
        PasswordRequiredError: the link has a password and none was presented.
        PasswordWrongError: the presented password is not the link's.
    """
    if stored is None:
        return
    if presented is None or presented == "":
        raise PasswordRequiredError
    try:
        # A header carries ASCII: the password is sent as percent-encoded UTF-8.
        password = unquote(presented, errors="strict")
    except UnicodeDecodeError:
        raise PasswordWrongError from None
    if not await share_secrets.verify_password(stored, password):
        raise PasswordWrongError


async def _active_member(session: AsyncSession, principal: Principal) -> bool:
    """Whether the principal is a member of their org whose user is not disabled."""
    found = await session.scalar(
        select(OrgMembership.user_id)
        .join(User, User.id == OrgMembership.user_id)
        .where(
            OrgMembership.org_id == principal.org_id,
            OrgMembership.user_id == principal.user_id,
            User.disabled_at.is_(None),
        )
    )
    return found is not None


async def team_ids(session: AsyncSession, principal: Principal) -> list[uuid.UUID]:
    """The teams of the principal's org they are a member of."""
    rows = await session.scalars(
        select(TeamMember.team_id)
        .join(Team, Team.id == TeamMember.team_id)
        .where(TeamMember.user_id == principal.user_id, Team.org_id == principal.org_id)
    )
    return list(rows)


async def resolve_grant(
    session: AsyncSession, principal: Principal, share_id: uuid.UUID, *, now: datetime
) -> ShareAccess:
    """The access a grant gives the principal, read in their org's session: the share must be
    a grant of their org, live, and its subject the principal or one of their teams. No role
    in the workspace is needed, and none is given.

    Raises:
        ShareNotFoundError: any of these fails, or the share's resource is gone.
    """
    context = {"share_id": str(share_id), "door": "grant", "user_id": str(principal.user_id)}
    share = await session.scalar(
        select(Share).where(
            Share.id == share_id,
            Share.org_id == principal.org_id,
            Share.subject_type.in_(("user", "team")),
        )
    )
    if share is None or share.subject_id is None:
        raise _refuse("unknown_grant", **context)
    if not live(share, now):
        raise _refuse("ended_or_expired", **context)
    if not await _active_member(session, principal):
        raise _refuse("not_a_member", **context)
    if share.subject_type == "user":
        if share.subject_id != principal.user_id:
            raise _refuse("not_the_subject", **context)
    elif share.subject_id not in await team_ids(session, principal):
        raise _refuse("not_in_the_team", **context)
    return await _access(session, share, "grant")
