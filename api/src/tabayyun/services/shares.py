"""Shares of a workspace (spec 040, ADR-0020; of a report, spec 049): making, listing,
changing and ending them, the view of a link, the caller's own grants and the job that ends
what has expired.

A share's scope, subject and resource never change after creation. An ended share keeps its
row and loses its hashes. Every change writes its audit event in the caller's transaction;
no event, log line or result of this module carries a token, a password or a hash, except
the token `create` hands back once for the response that shows it.

Who may read through a share is `authz/shares.py`'s decision, not this module's.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import structlog
from sqlalchemy import and_, func, or_, select, text, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.authz import shares as access
from tabayyun.authz.scope import Principal, Scope
from tabayyun.db.models import (
    BOOTSTRAP_USER_ID,
    PERSON,
    SHARE_LABEL_MAX,
    OrgMembership,
    Report,
    Series,
    Share,
    Source,
    Team,
    User,
    Workspace,
)
from tabayyun.services import share_secrets
from tabayyun.services.admin import audit
from tabayyun.services.pagination import decode_keyset, encode_keyset

log = structlog.get_logger()

PAGE = 50
# How many users and how many teams a subject search answers with.
SUBJECTS_LIMIT = 20
SUPPORTED_ROLE = "viewer"
LIVE_GRANT_INDEX = "uq_shares_live_grant"
StateFilter = Literal["active", "ended", "all"]

EXPIRE_SQL = text("SELECT tabayyun_expire_shares(:now)")


class ShareError(Exception):
    """A refused share request: `status` and the `detail` code the API answers, and for a
    value that is refused the field and why."""

    status = 400
    code = "invalid"

    def __init__(
        self, code: str | None = None, *, field: str | None = None, message: str | None = None
    ) -> None:
        self.code = code or type(self).code
        super().__init__(self.code)
        self.errors = None if field is None else [{"field": field, "message": message or ""}]


class NotFoundError(ShareError):
    """No such share, or no such resource, in the caller's workspace: 404."""

    status = 404
    code = "not found"


class InvalidShareError(ShareError):
    """A value of the request is refused: 422 with a code and the field."""

    status = 422
    code = "invalid_share"


class UnknownSubjectError(ShareError):
    """The user is not an active member of the org, or the team is not one of its teams."""

    status = 422
    code = "unknown_subject"


class RoleNotSupportedError(ShareError):
    """A role other than `viewer` (ADR-0020: no share route writes yet)."""

    status = 422
    code = "role_not_supported"


class AlreadySharedError(ShareError):
    """The subject already has a live grant for the resource."""

    status = 409
    code = "already_shared"


class LinksDisabledError(ShareError):
    """Link shares are switched off in the workspace."""

    status = 409
    code = "links_disabled"


class LinksUnavailableError(ShareError):
    """No session secret is set (dev mode without one), so no token hash can be made."""

    status = 409
    code = "links_unavailable"


class EndedError(ShareError):
    """The share has ended or expired; it cannot be changed."""

    status = 409
    code = "ended"


@dataclass(frozen=True)
class NewShare:
    """The body of a creation, as the request gave it."""

    resource_type: str
    resource_id: uuid.UUID | None
    subject_type: str
    subject_id: uuid.UUID | None
    role: str = SUPPORTED_ROLE
    scope: object = None
    label: str | None = None
    expires_at: datetime | None = None
    password: str | None = None


@dataclass(frozen=True)
class LinkPolicy:
    """What the settings say about links: the key of token hashes and the two durations."""

    secret: str | None
    ttl: timedelta
    max_ttl: timedelta


class _Unset:
    """Marks a field a change request did not send (null is a value there)."""


UNSET = _Unset()


@dataclass(frozen=True)
class Change:
    """The fields a `PATCH` sent."""

    label: str | None | _Unset = UNSET
    expires_at: datetime | None | _Unset = UNSET
    password: str | None | _Unset = UNSET


@dataclass(frozen=True)
class Described:
    """A share with the names its API shape shows."""

    share: Share
    resource_name: str | None
    subject_name: str | None
    creator_name: str | None


def state_of(share: Share, now: datetime) -> str:
    """`active`, `expired`, `revoked` or `resource_deleted`. A share past its expiry is
    `expired` before the job has ended it."""
    if share.ended_reason is not None:
        return share.ended_reason
    return "active" if access.live(share, now) else "expired"


# Validation


def _clean_label(label: str | None) -> str | None:
    if label is None or not label.strip():
        return None
    cleaned = label.strip()
    if len(cleaned) > SHARE_LABEL_MAX:
        raise InvalidShareError(
            "invalid_label", field="label", message=f"at most {SHARE_LABEL_MAX} characters"
        )
    return cleaned


def _checked_password(password: str) -> str:
    if not share_secrets.password_acceptable(password):
        raise InvalidShareError(
            "invalid_password",
            field="password",
            message=(
                f"{share_secrets.PASSWORD_MIN} to {share_secrets.PASSWORD_MAX} characters, "
                "no control characters"
            ),
        )
    return password


def _checked_expiry(expires_at: datetime, now: datetime, *, limit: timedelta | None) -> datetime:
    """An expiry in the future and, for a link, within the longest one allowed."""
    if expires_at <= now:
        raise InvalidShareError("invalid_expiry", field="expires_at", message="must be in the future")
    if limit is not None and expires_at > now + limit:
        raise InvalidShareError(
            "invalid_expiry", field="expires_at", message="beyond the longest expiry a link may have"
        )
    return expires_at


async def _series_in(session: AsyncSession, scope: Scope, series_id: uuid.UUID) -> Series | None:
    return await session.scalar(
        select(Series).where(Series.id == series_id, Series.workspace_id == scope.workspace_id)
    )


async def _checked_scope(session: AsyncSession, scope: Scope, new: NewShare) -> access.ShareScope:
    """The parsed scope; a series or source it names must be in the workspace."""
    try:
        parsed = access.parse_scope(new.resource_type, new.scope)
    except access.ScopeError as exc:
        raise InvalidShareError("invalid_scope", field=exc.field, message=exc.message) from exc
    series_id = parsed.filter.series_id if isinstance(parsed, access.FindingsScope) else None
    if series_id is not None and await _series_in(session, scope, series_id) is None:
        raise InvalidShareError("invalid_scope", field="scope.filter.series_id", message="unknown series")
    source_id = None
    if isinstance(parsed, access.FindingsScope):
        source_id, field = parsed.filter.source, "scope.filter.source"
    elif isinstance(parsed, access.OverviewScope):
        source_id, field = parsed.source, "scope.source"
    if source_id is not None:
        known = await session.scalar(
            select(Source.id).where(Source.id == source_id, Source.workspace_id == scope.workspace_id)
        )
        if known is None:
            raise InvalidShareError("invalid_scope", field=field, message="unknown source")
    return parsed


async def _subject_name(session: AsyncSession, org_id: uuid.UUID, new: NewShare) -> str | None:
    """The subject's name; refuses a subject that is not of the org.

    Raises:
        InvalidShareError: an unknown subject type, or an id where none belongs.
        UnknownSubjectError: the user or team is not the org's.
    """
    if new.subject_type == "link":
        if new.subject_id is not None:
            raise InvalidShareError("invalid_subject", field="subject.id", message="a link has no subject id")
        return None
    if new.subject_type not in ("user", "team"):
        raise InvalidShareError("invalid_subject", field="subject.type", message="user, team or link")
    if new.subject_id is None:
        raise UnknownSubjectError
    if new.subject_type == "team":
        team = await session.scalar(select(Team.name).where(Team.id == new.subject_id, Team.org_id == org_id))
        if team is None:
            raise UnknownSubjectError
        return str(team)
    user = await session.scalar(
        select(User.display_name)
        .join(OrgMembership, OrgMembership.user_id == User.id)
        .where(
            User.id == new.subject_id,
            OrgMembership.org_id == org_id,
            User.disabled_at.is_(None),
            User.id != BOOTSTRAP_USER_ID,
            # A share is for a person: never a service account (spec 087).
            User.kind == PERSON,
        )
    )
    if user is None:
        raise UnknownSubjectError
    return str(user)


async def _resource_name(session: AsyncSession, scope: Scope, new: NewShare) -> str | None:
    """The name of the series or report a share of that type names (404 when it is not in
    the workspace); the other resource types name no row.

    A report is read with a share lock: deleting a report locks its row and then ends its
    shares (`end_for_resource`), so a share made at the same moment is either seen and ended
    by the deletion, or finds the report gone."""
    if new.resource_type not in access.RESOURCE_TYPES:
        raise InvalidShareError(
            "invalid_resource", field="resource_type", message="series, findings, overview or report"
        )
    table = access.RESOURCE_TABLES.get(new.resource_type)
    if table is None:
        if new.resource_id is not None:
            raise InvalidShareError(
                "invalid_resource",
                field="resource_id",
                message="only a series share or a report share names a resource",
            )
        return None
    if new.resource_id is None:
        raise NotFoundError
    stmt = select(table.name).where(table.id == new.resource_id, table.workspace_id == scope.workspace_id)
    if table is Report:
        stmt = stmt.with_for_update(read=True)
    name = await session.scalar(stmt)
    if name is None:
        raise NotFoundError
    return str(name)


async def _free_of_live_grant(session: AsyncSession, scope: Scope, new: NewShare, now: datetime) -> None:
    """Refuse a second live grant for the subject and resource. One that is past its expiry
    but not yet ended by the job is ended here, so that it does not block its successor."""
    same_resource = (
        Share.resource_id.is_(None) if new.resource_id is None else Share.resource_id == new.resource_id
    )
    existing = await session.scalar(
        select(Share)
        .where(
            Share.workspace_id == scope.workspace_id,
            Share.resource_type == new.resource_type,
            same_resource,
            Share.subject_type == new.subject_type,
            Share.subject_id == new.subject_id,
            Share.ended_at.is_(None),
        )
        .with_for_update()
    )
    if existing is None:
        return
    if access.live(existing, now):
        raise AlreadySharedError
    _end(existing, "expired", now)
    await session.flush()


def _end(share: Share, reason: str, now: datetime) -> None:
    """End the share: it keeps its row and loses both hashes."""
    share.ended_at = now
    share.ended_reason = reason
    share.token_hash = None
    share.password_hash = None
    share.updated_at = now


# Management


async def create(
    session: AsyncSession,
    scope: Scope,
    actor: audit.Actor,
    new: NewShare,
    *,
    links: LinkPolicy,
    now: datetime,
) -> tuple[Share, str | None]:
    """Make a share in the caller's workspace. Returns it and, for a link, its token: the
    only time the token leaves this module.

    Raises:
        NotFoundError: the series or report is not in the workspace.
        ShareError: any other refusal, with its status and code.
    """
    resource_name = await _resource_name(session, scope, new)
    subject_name = await _subject_name(session, scope.org_id, new)
    if new.role != SUPPORTED_ROLE:
        raise RoleNotSupportedError
    label = _clean_label(new.label)
    parsed = await _checked_scope(session, scope, new)
    is_link = new.subject_type == "link"
    token: str | None = None
    token_hash: bytes | None = None
    password_hash: str | None = None
    if is_link:
        workspace = await session.scalar(
            select(Workspace).where(Workspace.id == scope.workspace_id, Workspace.org_id == scope.org_id)
        )
        if workspace is None:
            raise NotFoundError
        if not workspace.public_links:
            raise LinksDisabledError
        if links.secret is None:
            raise LinksUnavailableError
        expires_at: datetime | None = _checked_expiry(
            new.expires_at if new.expires_at is not None else now + links.ttl, now, limit=links.max_ttl
        )
        if new.password is not None:
            password_hash = await share_secrets.hash_password(_checked_password(new.password))
        token = share_secrets.new_link_token()
        token_hash = share_secrets.link_token_hash(links.secret, token)
    else:
        if new.password is not None:
            raise InvalidShareError(
                "invalid_password", field="password", message="only a link has a password"
            )
        expires_at = None if new.expires_at is None else _checked_expiry(new.expires_at, now, limit=None)
        await _free_of_live_grant(session, scope, new, now)
    share = Share(
        id=uuid.uuid4(),
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        resource_type=new.resource_type,
        resource_id=new.resource_id,
        subject_type=new.subject_type,
        subject_id=new.subject_id,
        role=SUPPORTED_ROLE,
        scope=access.scope_to_json(parsed),
        label=label,
        expires_at=expires_at,
        token_hash=token_hash,
        password_hash=password_hash,
        created_by=actor.user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(share)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Two requests at once for the same subject and resource: the index decides.
        if LIVE_GRANT_INDEX in str(exc.orig):
            raise AlreadySharedError from exc
        raise
    await session.refresh(share)
    await audit.record(
        session,
        actor,
        "share.created",
        "share",
        share.id,
        workspace_id=scope.workspace_id,
        details={
            "resource_type": share.resource_type,
            "resource_id": None if share.resource_id is None else str(share.resource_id),
            "resource_name": resource_name,
            "subject_type": share.subject_type,
            "subject_id": None if share.subject_id is None else str(share.subject_id),
            "subject_name": subject_name,
            "role": share.role,
            "scope": share.scope,
            "label": share.label,
            "expires_at": _iso(share.expires_at),
            "has_password": password_hash is not None,
        },
    )
    log.info(
        "share.created",
        share_id=str(share.id),
        workspace_id=str(scope.workspace_id),
        resource_type=share.resource_type,
        subject_type=share.subject_type,
        has_password=password_hash is not None,
    )
    return share, token


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


async def get(session: AsyncSession, scope: Scope, share_id: uuid.UUID, *, lock: bool = False) -> Share:
    """The share in the caller's workspace.

    Raises:
        NotFoundError: no such share there (another workspace's or org's included).
    """
    stmt = select(Share).where(
        Share.id == share_id, Share.workspace_id == scope.workspace_id, Share.org_id == scope.org_id
    )
    if lock:
        stmt = stmt.with_for_update()
    share = await session.scalar(stmt)
    if share is None:
        raise NotFoundError
    return share


async def list_shares(
    session: AsyncSession,
    scope: Scope,
    *,
    now: datetime,
    resource_type: str | None = None,
    resource_id: uuid.UUID | None = None,
    subject_type: str | None = None,
    state: StateFilter = "active",
    cursor: str | None = None,
) -> tuple[list[Share], str | None]:
    """One page of the workspace's shares, newest first, and the next page's cursor.

    Raises:
        ValueError: a cursor that is not one of this list's.
    """
    stmt = select(Share).where(Share.workspace_id == scope.workspace_id, Share.org_id == scope.org_id)
    if resource_type is not None:
        stmt = stmt.where(Share.resource_type == resource_type)
    if resource_id is not None:
        stmt = stmt.where(Share.resource_id == resource_id)
    if subject_type is not None:
        stmt = stmt.where(Share.subject_type == subject_type)
    is_live = and_(Share.ended_at.is_(None), or_(Share.expires_at.is_(None), Share.expires_at > now))
    if state == "active":
        stmt = stmt.where(is_live)
    elif state == "ended":
        stmt = stmt.where(~is_live)
    if cursor:
        created_at, share_id = decode_keyset(cursor)
        stmt = stmt.where(tuple_(Share.created_at, Share.id) < (created_at, share_id))
    rows = list(
        await session.scalars(stmt.order_by(Share.created_at.desc(), Share.id.desc()).limit(PAGE + 1))
    )
    last = rows[PAGE - 1] if len(rows) > PAGE else None
    return rows[:PAGE], None if last is None else encode_keyset(last.created_at, last.id)


async def describe(session: AsyncSession, shares: Sequence[Share]) -> list[Described]:
    """The shares with the names of their series or reports, subjects and creators, in one
    query per table that is named."""
    team_ids = {s.subject_id for s in shares if s.subject_type == "team" and s.subject_id}
    user_ids = {s.subject_id for s in shares if s.subject_type == "user" and s.subject_id}
    user_ids |= {s.created_by for s in shares if s.created_by is not None}
    resources: dict[uuid.UUID, str] = {}
    teams: dict[uuid.UUID, str] = {}
    users: dict[uuid.UUID, str] = {}
    for resource_type, table in access.RESOURCE_TABLES.items():
        ids = {s.resource_id for s in shares if s.resource_type == resource_type and s.resource_id}
        if ids:
            found = await session.execute(select(table.id, table.name).where(table.id.in_(ids)))
            resources |= {row_id: name for row_id, name in found}
    if team_ids:
        found = await session.execute(select(Team.id, Team.name).where(Team.id.in_(team_ids)))
        teams = {row_id: name for row_id, name in found}
    if user_ids:
        found = await session.execute(select(User.id, User.display_name).where(User.id.in_(user_ids)))
        users = {row_id: name for row_id, name in found}
    described = []
    for share in shares:
        subject = None
        if share.subject_id is not None:
            subject = (teams if share.subject_type == "team" else users).get(share.subject_id)
        described.append(
            Described(
                share=share,
                resource_name=None if share.resource_id is None else resources.get(share.resource_id),
                subject_name=subject,
                creator_name=None if share.created_by is None else users.get(share.created_by),
            )
        )
    return described


@dataclass(frozen=True)
class Subjects:
    """Who a grant can go to: users `(id, name, email)` and teams `(id, name)` of the org."""

    users: list[tuple[uuid.UUID, str, str]]
    teams: list[tuple[uuid.UUID, str]]


def _contains(q: str) -> str:
    """`q` as a LIKE pattern that matches it literally anywhere (escape character `\\`)."""
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def subjects(session: AsyncSession, org_id: uuid.UUID, q: str | None) -> Subjects:
    """The org's active people (not disabled, not the bootstrap user, no service account) and its teams whose
    name or email contains `q`, case-insensitively; without `q`, the first of each. By name
    (whatever its case), at most `SUBJECTS_LIMIT` of each: the same people and teams `create` accepts."""
    users = (
        select(User.id, User.display_name, User.email)
        .join(OrgMembership, OrgMembership.user_id == User.id)
        .where(
            OrgMembership.org_id == org_id,
            User.disabled_at.is_(None),
            User.id != BOOTSTRAP_USER_ID,
            User.kind == PERSON,
        )
    )
    teams = select(Team.id, Team.name).where(Team.org_id == org_id)
    wanted = (q or "").strip()
    if wanted:
        pattern = _contains(wanted)
        users = users.where(
            or_(User.display_name.ilike(pattern, escape="\\"), User.email.ilike(pattern, escape="\\"))
        )
        teams = teams.where(Team.name.ilike(pattern, escape="\\"))
    found_users = await session.execute(
        users.order_by(func.lower(User.display_name), User.email, User.id).limit(SUBJECTS_LIMIT)
    )
    found_teams = await session.execute(teams.order_by(func.lower(Team.name), Team.id).limit(SUBJECTS_LIMIT))
    return Subjects(
        users=[(row_id, name, email or "") for row_id, name, email in found_users],
        teams=[(row_id, name) for row_id, name in found_teams],
    )


async def change(
    session: AsyncSession,
    scope: Scope,
    actor: audit.Actor,
    share_id: uuid.UUID,
    requested: Change,
    *,
    links: LinkPolicy,
    now: datetime,
) -> Share:
    """Change the label, the expiry or the password of a live share, under a row lock.
    Unchanged values write no event.

    Raises:
        NotFoundError: no such share in the workspace.
        EndedError: the share has ended or expired.
        InvalidShareError: a value is refused.
    """
    share = await get(session, scope, share_id, lock=True)
    if not access.live(share, now):
        raise EndedError
    is_link = share.subject_type == "link"
    changed: dict[str, Any] = {}
    if not isinstance(requested.label, _Unset):
        label = _clean_label(requested.label)
        if label != share.label:
            changed["label"] = audit.change(share.label, label)
            share.label = label
    if not isinstance(requested.expires_at, _Unset):
        expires_at = requested.expires_at
        if expires_at is None and is_link:
            raise InvalidShareError("invalid_expiry", field="expires_at", message="a link always expires")
        if expires_at is not None and expires_at != share.expires_at:
            _checked_expiry(expires_at, now, limit=links.max_ttl if is_link else None)
        if expires_at != share.expires_at:
            changed["expires_at"] = audit.change(_iso(share.expires_at), _iso(expires_at))
            share.expires_at = expires_at
    if not isinstance(requested.password, _Unset):
        if not is_link:
            raise InvalidShareError(
                "invalid_password", field="password", message="only a link has a password"
            )
        if requested.password is None:
            if share.password_hash is not None:
                changed["password"] = "removed"  # noqa: S105  (what happened, not a password)
                share.password_hash = None
        else:
            share.password_hash = await share_secrets.hash_password(_checked_password(requested.password))
            changed["password"] = "set"  # noqa: S105  (what happened, not a password)
    if not changed:
        return share
    share.updated_at = now
    await session.flush()
    await audit.record(
        session, actor, "share.updated", "share", share.id, workspace_id=scope.workspace_id, details=changed
    )
    log.info("share.updated", share_id=str(share.id), fields=sorted(changed))
    return share


async def revoke(
    session: AsyncSession, scope: Scope, actor: audit.Actor, share_id: uuid.UUID, *, now: datetime
) -> None:
    """End the share as `revoked`, under a row lock; an ended share is left as it is.

    Raises:
        NotFoundError: no such share in the workspace.
    """
    share = await get(session, scope, share_id, lock=True)
    if share.ended_at is not None:
        return
    _end(share, "revoked", now)
    await session.flush()
    await audit.record(
        session,
        actor,
        "share.revoked",
        "share",
        share.id,
        workspace_id=scope.workspace_id,
        details={
            "resource_type": share.resource_type,
            "resource_id": None if share.resource_id is None else str(share.resource_id),
            "subject_type": share.subject_type,
            "subject_id": None if share.subject_id is None else str(share.subject_id),
            "label": share.label,
        },
    )
    log.info("share.revoked", share_id=str(share.id), workspace_id=str(scope.workspace_id))


async def end_for_resource(
    session: AsyncSession, scope: Scope, resource_type: str, resource_id: uuid.UUID, *, now: datetime
) -> int:
    """End every live share of a resource that is being deleted, as `resource_deleted`, in
    the caller's transaction: they keep their rows and lose both hashes, so a link to the
    resource is dead the moment the deletion commits. Returns how many. The caller writes
    the audit event of the deletion and names the number there; the shares get none of
    their own (nobody revoked them)."""
    ended = await session.execute(
        update(Share)
        .where(
            Share.org_id == scope.org_id,
            Share.workspace_id == scope.workspace_id,
            Share.resource_type == resource_type,
            Share.resource_id == resource_id,
            Share.ended_at.is_(None),
        )
        .values(
            ended_at=now, ended_reason="resource_deleted", token_hash=None, password_hash=None, updated_at=now
        )
        .returning(Share.id)
    )
    n_shares = len(ended.scalars().all())
    if n_shares:
        log.info(
            "share.resource_deleted",
            resource_type=resource_type,
            resource_id=str(resource_id),
            workspace_id=str(scope.workspace_id),
            n_shares=n_shares,
        )
    return n_shares


# Reading


async def record_view(
    session: AsyncSession, share: access.ShareAccess, viewer: audit.Nobody, *, now: datetime
) -> None:
    """Count one view of a link and write `share.viewed`, in the org's session: one UPDATE
    adds to the count, so views at the same time are all counted."""
    await session.execute(
        update(Share)
        .where(Share.id == share.share_id, Share.org_id == share.org_id)
        .values(view_count=Share.view_count + 1, last_viewed_at=now)
    )
    await audit.record(
        session,
        viewer,
        "share.viewed",
        "share",
        share.share_id,
        workspace_id=share.workspace_id,
        details={
            "share_id": str(share.share_id),
            "resource_type": share.resource_type,
            "resource_id": None if share.resource_id is None else str(share.resource_id),
        },
    )


async def names_of(session: AsyncSession, share: access.ShareAccess) -> tuple[str | None, str]:
    """The name of the share's resource (a series' or a report's name, else None) and of its
    workspace."""
    workspace = await session.scalar(select(Workspace.name).where(Workspace.id == share.workspace_id))
    resource = None
    table = access.RESOURCE_TABLES.get(share.resource_type)
    if table is not None:
        resource = await session.scalar(select(table.name).where(table.id == share.resource_id))
    return resource, str(workspace or "")


@dataclass(frozen=True)
class SharedWithMe:
    """A live grant of the caller: directly, or through `team`."""

    share: Share
    resource_name: str | None
    workspace: str
    via: Literal["user", "team"]
    team: str | None


async def shared_with(session: AsyncSession, principal: Principal, *, now: datetime) -> list[SharedWithMe]:
    """The caller's live grants in their org, newest first: those to them and those to their
    teams. A grant whose series or report is gone is left out, as its door would refuse it."""
    member = await session.scalar(
        select(OrgMembership.user_id)
        .join(User, User.id == OrgMembership.user_id)
        .where(
            OrgMembership.org_id == principal.org_id,
            OrgMembership.user_id == principal.user_id,
            User.disabled_at.is_(None),
        )
    )
    if member is None:
        return []
    teams = await access.team_ids(session, principal)
    mine = and_(Share.subject_type == "user", Share.subject_id == principal.user_id)
    subject = or_(mine, and_(Share.subject_type == "team", Share.subject_id.in_(teams))) if teams else mine
    rows = (
        await session.execute(
            select(Share, Workspace.name, func.coalesce(Series.name, Report.name), Team.name)
            .join(Workspace, and_(Workspace.id == Share.workspace_id, Workspace.org_id == Share.org_id))
            .outerjoin(
                Series,
                and_(
                    Share.resource_type == "series",
                    Series.id == Share.resource_id,
                    Series.workspace_id == Share.workspace_id,
                ),
            )
            .outerjoin(
                Report,
                and_(
                    Share.resource_type == "report",
                    Report.id == Share.resource_id,
                    Report.workspace_id == Share.workspace_id,
                ),
            )
            .outerjoin(Team, and_(Share.subject_type == "team", Team.id == Share.subject_id))
            .where(
                Share.org_id == principal.org_id,
                Share.ended_at.is_(None),
                or_(Share.expires_at.is_(None), Share.expires_at > now),
                subject,
            )
            .order_by(Share.created_at.desc(), Share.id.desc())
        )
    ).all()
    return [
        SharedWithMe(
            share=share,
            resource_name=resource_name,
            workspace=workspace,
            via="team" if share.subject_type == "team" else "user",
            team=team,
        )
        for share, workspace, resource_name, team in rows
        # A series and a report have a name: none means the row is gone.
        if share.resource_type not in access.RESOURCE_TABLES or resource_name is not None
    ]


# Job


async def expire_shares(factory: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """End every live share that has expired or whose series or report is gone, in every
    org, and clear their hashes. Returns how many. Nobody acted, so no audit event is written."""
    async with factory() as session, session.begin():
        return int((await session.execute(EXPIRE_SQL, {"now": now})).scalar_one())
