"""Shares of a workspace (spec 040, ADR-0020): the management API.

Every route needs the workspace's admin role (`manage`); the workspace is the request's, so
a share of another workspace or org is not found. Changes are counted in `share.write` per
user. A link's token is in the `201` of its creation and nowhere else; no response carries
a token hash or a password hash.

Reading through a share is `routers/share_view.py`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip, settings_of
from tabayyun.authz import ManageScope, Principal, get_principal, get_session
from tabayyun.limits import UNSAFE_METHODS, limit
from tabayyun.services import shares as service
from tabayyun.services.admin import audit
from tabayyun.settings import Settings

SHARE_WRITE_LIMIT = Depends(limit("share.write", "user", methods=UNSAFE_METHODS))

router = APIRouter(prefix="/api/shares", tags=["shares"], dependencies=[SHARE_WRITE_LIMIT])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]


class SubjectIn(BaseModel):
    """Who a share is for: a user or a team of the org by id, or a link."""

    model_config = ConfigDict(extra="forbid")

    type: str = Field(max_length=16)
    id: uuid.UUID | None = None


class ShareIn(BaseModel):
    """Body of `POST /api/shares`."""

    model_config = ConfigDict(extra="forbid")

    resource_type: str = Field(max_length=16)
    resource_id: uuid.UUID | None = None
    subject: SubjectIn
    role: str = Field(default=service.SUPPORTED_ROLE, max_length=16)
    scope: dict[str, Any] | None = None
    label: str | None = None
    expires_at: datetime | None = None
    password: str | None = None


class SharePatch(BaseModel):
    """Body of `PATCH /api/shares/{id}`: any of the label, the expiry and, for a link, the
    password (a string sets it, null removes it)."""

    model_config = ConfigDict(extra="forbid")

    label: str | None = None
    expires_at: datetime | None = None
    password: str | None = None


class SubjectOut(BaseModel):
    type: str
    id: str | None
    name: str | None


class CreatorOut(BaseModel):
    id: str
    name: str | None


class ShareOut(BaseModel):
    """A share as the management API shows it: never a token hash or a password hash."""

    id: str
    resource_type: str
    resource_id: str | None
    resource_name: str | None
    subject: SubjectOut
    role: str
    scope: dict[str, Any]
    label: str | None
    expires_at: datetime | None
    has_password: bool
    view_count: int
    last_viewed_at: datetime | None
    created_by: CreatorOut | None
    created_at: datetime
    updated_at: datetime
    state: Literal["active", "expired", "revoked", "resource_deleted"]
    ended_at: datetime | None


class ShareCreated(ShareOut):
    """The `201` of a creation; for a link also its token and the path of its page, shown
    this once."""

    token: str | None = None
    path: str | None = None


class ShareList(BaseModel):
    """One page of shares, newest first, and the cursor of the next page."""

    items: list[ShareOut]
    next: str | None


def _uuid_or_404(value: str) -> uuid.UUID:
    """A malformed id is simply not found."""
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="not found") from exc


def _utc(value: datetime | None) -> datetime | None:
    """A time without a zone is taken as UTC."""
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def link_policy(settings: Settings) -> service.LinkPolicy:
    """The settings a link is made under. Without a session secret (dev mode without one)
    there is no key for token hashes, and links are refused."""
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    return service.LinkPolicy(
        secret=secret or None, ttl=settings.share_link_ttl, max_ttl=settings.share_link_max_ttl
    )


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _fields(item: service.Described, now: datetime) -> dict[str, Any]:
    share = item.share
    return {
        "id": str(share.id),
        "resource_type": share.resource_type,
        "resource_id": None if share.resource_id is None else str(share.resource_id),
        "resource_name": item.resource_name,
        "subject": SubjectOut(
            type=share.subject_type,
            id=None if share.subject_id is None else str(share.subject_id),
            name=item.subject_name,
        ),
        "role": share.role,
        "scope": share.scope,
        "label": share.label,
        "expires_at": share.expires_at,
        "has_password": share.password_hash is not None,
        "view_count": share.view_count,
        "last_viewed_at": share.last_viewed_at,
        "created_by": (
            None if share.created_by is None else CreatorOut(id=str(share.created_by), name=item.creator_name)
        ),
        "created_at": share.created_at,
        "updated_at": share.updated_at,
        "state": service.state_of(share, now),
        "ended_at": share.ended_at,
    }


@router.post("", response_model=ShareCreated, status_code=201, response_model_exclude_unset=True)
async def create_share(
    body: ShareIn, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> ShareCreated:
    """Share a series, a findings list, the overview or a report (spec 049) of the workspace
    with a user or a team of the org, or by link. 404 for a series or report of another
    workspace; 422 `unknown_subject`, `role_not_supported`, `invalid_scope`, `invalid_expiry`,
    `invalid_password`; 409 `already_shared`, `links_disabled`."""
    now = datetime.now(UTC)
    share, token = await service.create(
        session,
        scope,
        _actor(request, principal),
        service.NewShare(
            resource_type=body.resource_type,
            resource_id=body.resource_id,
            subject_type=body.subject.type,
            subject_id=body.subject.id,
            role=body.role,
            scope=body.scope,
            label=body.label,
            expires_at=_utc(body.expires_at),
            password=body.password,
        ),
        links=link_policy(settings_of(request)),
        now=now,
    )
    [described] = await service.describe(session, [share])
    shown: dict[str, Any] = {} if token is None else {"token": token, "path": f"/share/{token}"}
    return ShareCreated(**_fields(described, now), **shown)


@router.get("", response_model=ShareList)
async def list_shares(
    session: SessionDep,
    scope: ManageScope,
    resource_type: Literal["series", "findings", "overview", "report"] | None = None,
    resource_id: uuid.UUID | None = None,
    subject_type: Literal["user", "team", "link"] | None = None,
    state: service.StateFilter = "active",
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> ShareList:
    """The workspace's shares, newest first, 50 a page: the live ones, the ended ones (expired
    ones included) or `all`."""
    now = datetime.now(UTC)
    try:
        rows, next_cursor = await service.list_shares(
            session,
            scope,
            now=now,
            resource_type=resource_type,
            resource_id=resource_id,
            subject_type=subject_type,
            state=state,
            cursor=cursor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    described = await service.describe(session, rows)
    return ShareList(items=[ShareOut(**_fields(d, now)) for d in described], next=next_cursor)


class SubjectUser(BaseModel):
    id: str
    name: str
    email: str


class SubjectTeam(BaseModel):
    id: str
    name: str


class SubjectsOut(BaseModel):
    """Who a grant can go to: active members and teams of the org."""

    users: list[SubjectUser]
    teams: list[SubjectTeam]


# Declared before `/{share_id}`, which would otherwise take "subjects" for an id.
@router.get("/subjects", response_model=SubjectsOut)
async def list_subjects(
    session: SessionDep,
    scope: ManageScope,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> SubjectsOut:
    """Who a grant can go to (spec 041): the org's active members and its teams whose name or
    email contains `q`, case-insensitively, at most 20 of each by name; without `q` the first
    20 of each."""
    found = await service.subjects(session, scope.org_id, q)
    return SubjectsOut(
        users=[SubjectUser(id=str(i), name=name, email=email) for i, name, email in found.users],
        teams=[SubjectTeam(id=str(i), name=name) for i, name in found.teams],
    )


@router.get("/{share_id}", response_model=ShareOut)
async def get_share(share_id: str, session: SessionDep, scope: ManageScope) -> ShareOut:
    """One share of the workspace."""
    share = await service.get(session, scope, _uuid_or_404(share_id))
    [described] = await service.describe(session, [share])
    return ShareOut(**_fields(described, datetime.now(UTC)))


@router.patch("/{share_id}", response_model=ShareOut)
async def patch_share(
    share_id: str,
    body: SharePatch,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> ShareOut:
    """Change the label, the expiry or a link's password; the scope, the subject and the
    resource never change. 409 `ended` for a share that has ended or expired."""
    sent = body.model_fields_set
    now = datetime.now(UTC)
    share = await service.change(
        session,
        scope,
        _actor(request, principal),
        _uuid_or_404(share_id),
        service.Change(
            label=body.label if "label" in sent else service.UNSET,
            expires_at=_utc(body.expires_at) if "expires_at" in sent else service.UNSET,
            password=body.password if "password" in sent else service.UNSET,
        ),
        links=link_policy(settings_of(request)),
        now=now,
    )
    [described] = await service.describe(session, [share])
    return ShareOut(**_fields(described, now))


@router.delete("/{share_id}", status_code=204)
async def revoke_share(
    share_id: str, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> Response:
    """End the share as `revoked`; again on an ended share nothing changes."""
    await service.revoke(
        session, scope, _actor(request, principal), _uuid_or_404(share_id), now=datetime.now(UTC)
    )
    return Response(status_code=204)
