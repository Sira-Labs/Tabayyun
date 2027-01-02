"""Admin API (spec 014): the org, members, teams, workspaces with their access lists, and the
audit log; the access review and its sign-offs (spec 094); the licence with its usage (spec
095). Invitations live in
`routers/invitations.py` under the same prefix and gate.

Every route needs, in this order: a session (401), a passkey sign-in younger than
`TABAYYUN_PASSKEY_FRESH` (403 `second-factor-required`), and the role the route names (403
`forbidden`, or 404 for a workspace the caller cannot see). Service errors carry their own
status and code (`AdminError`, mapped in `create_app`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth import client_ip, require_recent_passkey
from tabayyun.auth.deps import remember_caller
from tabayyun.authz import (
    Action,
    ForbiddenError,
    NotVisibleError,
    OrgRole,
    Principal,
    WorkspaceRole,
    authorize,
    get_principal,
    get_session,
    workspace_roles,
)
from tabayyun.authz.roles import ORG_ADMINS
from tabayyun.db import for_org
from tabayyun.db.models import User
from tabayyun.licence import enforce as licence_enforce
from tabayyun.limits import UNSAFE_METHODS, limit
from tabayyun.routers.licence import LicenceOut, current_status
from tabayyun.services import runs as runs_service
from tabayyun.services.admin import access_review, audit, members, org, teams, workspaces
from tabayyun.services.admin import errors as admin_errors
from tabayyun.services.pagination import decode_keyset, encode_keyset

MAX_PAGE = 200


@dataclass(frozen=True)
class Admin:
    """The caller of an admin route: their session, principal, org role and audit actor."""

    session: AsyncSession
    principal: Principal
    role: OrgRole | None
    actor: audit.Actor

    @property
    def is_org_admin(self) -> bool:
        return self.role in ORG_ADMINS


async def admin(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    principal: Annotated[Principal, Depends(get_principal)],
) -> Admin:
    """The caller with their org role; routes then require what they need."""
    actor = audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    remember_caller(request, principal.user_id, principal.org_id)
    return Admin(session, principal, await members.org_role(session, principal), actor)


async def org_admin(caller: Annotated[Admin, Depends(admin)]) -> Admin:
    """Org owner or admin, else 403 `forbidden`."""
    if not caller.is_org_admin:
        raise admin_errors.ForbiddenError(required="org admin")
    return caller


async def org_owner(caller: Annotated[Admin, Depends(admin)]) -> Admin:
    """Org owner, else 403 `forbidden`."""
    if caller.role is not OrgRole.OWNER:
        raise admin_errors.ForbiddenError(required="org owner")
    return caller


async def any_admin(caller: Annotated[Admin, Depends(admin)]) -> Admin:
    """An org admin, or the admin of at least one workspace (who picks members and teams for
    its access list), else 403 `forbidden`."""
    if caller.is_org_admin:
        return caller
    roles = await workspace_roles(caller.session, caller.principal)
    if not any(role is WorkspaceRole.ADMIN for _, role in roles):
        raise admin_errors.ForbiddenError(required="org admin or workspace admin")
    return caller


async def workspace_admin(workspace_id: uuid.UUID, caller: Annotated[Admin, Depends(admin)]) -> Admin:
    """Effective `admin` in the path's workspace: 404 without any role in it, 403 below admin."""
    try:
        await authorize(caller.session, caller.principal, Action.MANAGE, workspace_id)
    except NotVisibleError as exc:
        raise admin_errors.NotFoundError from exc
    except ForbiddenError as exc:
        raise admin_errors.ForbiddenError(required="workspace admin") from exc
    return caller


OrgAdmin = Annotated[Admin, Depends(org_admin)]
OrgOwner = Annotated[Admin, Depends(org_owner)]
WorkspaceAdmin = Annotated[Admin, Depends(workspace_admin)]
SomeAdmin = Annotated[Admin, Depends(any_admin)]
AnyAdmin = Annotated[Admin, Depends(admin)]

# Changes per signed-in user (spec 015); counted after the session check, so an anonymous flood
# is refused with 401 without counting.
ADMIN_WRITE_LIMIT = Depends(limit("admin.write", "user", methods=UNSAFE_METHODS))

# The passkey gate runs right after the session check, before any role check (spec 014).
router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(get_principal), ADMIN_WRITE_LIMIT, Depends(require_recent_passkey)],
)


# Shapes


class Person(BaseModel):
    """A user as lists name them. `kind` is `service` for a service account (spec 087), which
    has no email (an empty string here)."""

    user_id: str
    email: str
    display_name: str
    kind: str = "person"

    @classmethod
    def of(cls, user: User) -> Person:
        return cls(
            user_id=str(user.id), email=user.email or "", display_name=user.display_name, kind=user.kind
        )


class OrgOut(BaseModel):
    id: str
    name: str
    created_at: datetime
    role: OrgRole


class OrgIn(BaseModel):
    name: str = Field(max_length=500)


class MemberOut(BaseModel):
    user_id: str
    email: str
    display_name: str
    role: OrgRole
    joined_at: datetime
    disabled: bool

    @classmethod
    def of(cls, m: members.Member) -> MemberOut:
        return cls(
            user_id=str(m.user_id),
            email=m.email,
            display_name=m.display_name,
            role=m.role,
            joined_at=m.joined_at,
            disabled=m.disabled,
        )


class MemberPage(BaseModel):
    items: list[MemberOut]
    next: str | None


class RoleIn(BaseModel):
    role: OrgRole


class WorkspaceRoleIn(BaseModel):
    role: WorkspaceRole


class TeamWorkspace(BaseModel):
    workspace_id: str
    name: str
    role: WorkspaceRole


class TeamOut(BaseModel):
    id: str
    name: str
    members: list[Person]
    workspaces: list[TeamWorkspace]


class NameIn(BaseModel):
    name: str = Field(max_length=500)


class AdminWorkspaceOut(BaseModel):
    id: str
    name: str
    timezone: str
    created_at: datetime
    role: WorkspaceRole
    # Whether link shares work in the workspace (spec 040).
    public_links: bool


class WorkspaceIn(BaseModel):
    name: str = Field(max_length=500)
    timezone: str = Field(default="UTC", max_length=100)


class WorkspacePatch(BaseModel):
    name: str | None = Field(default=None, max_length=500)
    timezone: str | None = Field(default=None, max_length=100)
    public_links: bool | None = None


class AccessMember(Person):
    role: WorkspaceRole


class AccessTeam(BaseModel):
    team_id: str
    name: str
    role: WorkspaceRole


class OrgAdminOut(Person):
    role: OrgRole


class AccessOut(BaseModel):
    members: list[AccessMember]
    teams: list[AccessTeam]
    org_admins: list[OrgAdminOut]


class AuditEventOut(BaseModel):
    id: str
    created_at: datetime
    actor: Person | None
    action: str
    target_type: str
    target_id: str
    workspace_id: str | None
    details: dict[str, Any]
    ip_address: str | None


class AuditPage(BaseModel):
    items: list[AuditEventOut]
    next: str | None


def _team_out(team: teams.TeamView) -> TeamOut:
    return TeamOut(
        id=str(team.id),
        name=team.name,
        members=[Person.of(u) for u in team.members],
        workspaces=[
            TeamWorkspace(workspace_id=str(w.id), name=w.name, role=WorkspaceRole(role))
            for w, role in team.workspaces
        ],
    )


# Org


@router.get("/org", response_model=OrgOut)
async def get_org(caller: OrgAdmin) -> OrgOut:
    """The caller's org and their role in it."""
    found = await org.get_org(caller.session, caller.principal.org_id)
    assert caller.role is not None  # org_admin guarantees it
    return OrgOut(id=str(found.id), name=found.name, created_at=found.created_at, role=caller.role)


@router.patch("/org", response_model=OrgOut)
async def rename_org(body: OrgIn, caller: OrgOwner) -> OrgOut:
    """Rename the org (owners only)."""
    found = await org.rename_org(caller.session, caller.actor, body.name)
    return OrgOut(id=str(found.id), name=found.name, created_at=found.created_at, role=OrgRole.OWNER)


# Members


@router.get("/members", response_model=MemberPage)
async def list_members(
    caller: SomeAdmin,
    q: Annotated[str | None, Query(max_length=200)] = None,
    cursor: Annotated[str | None, Query(max_length=1000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
) -> MemberPage:
    """Members by email, searchable by email or name; workspace admins read it to grant access."""
    after = None if cursor is None else members.decode_cursor(cursor)
    page, nxt = await members.list_members(
        caller.session, caller.principal.org_id, q=q, after=after, limit=limit
    )
    return MemberPage(items=[MemberOut.of(m) for m in page], next=nxt)


@router.patch("/members/{user_id}", response_model=MemberOut)
async def change_member_role(user_id: uuid.UUID, body: RoleIn, caller: OrgAdmin) -> MemberOut:
    """Change a member's org role under the owner rules (403 `forbidden`, 409 `last_owner`)."""
    assert caller.role is not None
    return MemberOut.of(
        await members.change_role(caller.session, caller.actor, caller.role, user_id, body.role)
    )


@router.delete("/members/{user_id}", status_code=204)
async def remove_member(user_id: uuid.UUID, caller: OrgAdmin) -> Response:
    """Remove a member, their grants in the org, and their sessions in it."""
    assert caller.role is not None
    await members.remove_member(caller.session, caller.actor, caller.role, user_id)
    return Response(status_code=204)


# Teams


@router.get("/teams", response_model=list[TeamOut])
async def list_teams(caller: SomeAdmin) -> list[TeamOut]:
    """Every team with its members and workspace roles; workspace admins read it to grant access."""
    return [_team_out(t) for t in await teams.list_teams(caller.session, caller.principal.org_id)]


async def _team(caller: Admin, team_id: uuid.UUID) -> TeamOut:
    found = next(
        (t for t in await teams.list_teams(caller.session, caller.principal.org_id) if t.id == team_id), None
    )
    if found is None:
        raise admin_errors.NotFoundError
    return _team_out(found)


@router.post("/teams", response_model=TeamOut, status_code=201)
async def create_team(body: NameIn, caller: OrgAdmin) -> TeamOut:
    team = await teams.create_team(caller.session, caller.actor, body.name)
    return await _team(caller, team.id)


@router.patch("/teams/{team_id}", response_model=TeamOut)
async def rename_team(team_id: uuid.UUID, body: NameIn, caller: OrgAdmin) -> TeamOut:
    await teams.rename_team(caller.session, caller.actor, team_id, body.name)
    return await _team(caller, team_id)


@router.delete("/teams/{team_id}", status_code=204)
async def delete_team(team_id: uuid.UUID, caller: OrgAdmin) -> Response:
    await teams.delete_team(caller.session, caller.actor, team_id)
    return Response(status_code=204)


@router.put("/teams/{team_id}/members/{user_id}", status_code=204)
async def add_team_member(team_id: uuid.UUID, user_id: uuid.UUID, caller: OrgAdmin) -> Response:
    await teams.add_member(caller.session, caller.actor, team_id, user_id)
    return Response(status_code=204)


@router.delete("/teams/{team_id}/members/{user_id}", status_code=204)
async def remove_team_member(team_id: uuid.UUID, user_id: uuid.UUID, caller: OrgAdmin) -> Response:
    await teams.remove_member(caller.session, caller.actor, team_id, user_id)
    return Response(status_code=204)


# Workspaces


@router.get("/workspaces", response_model=list[AdminWorkspaceOut])
async def list_admin_workspaces(caller: AnyAdmin) -> list[AdminWorkspaceOut]:
    """The workspaces the caller administers; 403 when there are none."""
    administered = [
        AdminWorkspaceOut(
            id=str(w.id),
            name=w.name,
            timezone=w.timezone,
            created_at=w.created_at,
            role=role,
            public_links=w.public_links,
        )
        for w, role in await workspace_roles(caller.session, caller.principal)
        if role is WorkspaceRole.ADMIN
    ]
    if not administered:
        raise admin_errors.ForbiddenError(required="workspace admin")
    return administered


def _workspace_out(w: Any) -> AdminWorkspaceOut:
    return AdminWorkspaceOut(
        id=str(w.id),
        name=w.name,
        timezone=w.timezone,
        created_at=w.created_at,
        role=WorkspaceRole.ADMIN,
        public_links=w.public_links,
    )


@router.post("/workspaces", response_model=AdminWorkspaceOut, status_code=201)
async def create_workspace(body: WorkspaceIn, caller: OrgAdmin) -> AdminWorkspaceOut:
    return _workspace_out(
        await workspaces.create_workspace(caller.session, caller.actor, body.name, body.timezone)
    )


@router.patch("/workspaces/{workspace_id}", response_model=AdminWorkspaceOut)
async def update_workspace(
    workspace_id: uuid.UUID, body: WorkspacePatch, caller: WorkspaceAdmin
) -> AdminWorkspaceOut:
    updated = await workspaces.update_workspace(
        caller.session,
        caller.actor,
        workspace_id,
        name=body.name,
        timezone=body.timezone,
        public_links=body.public_links,
    )
    return _workspace_out(updated)


@router.delete("/workspaces/{workspace_id}", status_code=204)
async def delete_workspace(workspace_id: uuid.UUID, caller: OrgOwner) -> Response:
    """Delete an empty workspace (owners; 409 `default_workspace`, `workspace_not_empty`)."""
    await workspaces.delete_workspace(caller.session, caller.actor, workspace_id)
    return Response(status_code=204)


@router.get("/workspaces/{workspace_id}/access", response_model=AccessOut)
async def get_access(workspace_id: uuid.UUID, caller: WorkspaceAdmin) -> AccessOut:
    found = await workspaces.get_access(caller.session, caller.principal.org_id, workspace_id)
    return AccessOut(
        members=[
            AccessMember(**Person.of(u).model_dump(), role=WorkspaceRole(role)) for u, role in found.members
        ],
        teams=[
            AccessTeam(team_id=str(t.id), name=t.name, role=WorkspaceRole(role)) for t, role in found.teams
        ],
        org_admins=[
            OrgAdminOut(**Person.of(u).model_dump(), role=OrgRole(role)) for u, role in found.org_admins
        ],
    )


@router.put("/workspaces/{workspace_id}/members/{user_id}", status_code=204)
async def set_workspace_member(
    workspace_id: uuid.UUID, user_id: uuid.UUID, body: WorkspaceRoleIn, caller: WorkspaceAdmin
) -> Response:
    await workspaces.set_member(caller.session, caller.actor, workspace_id, user_id, body.role)
    return Response(status_code=204)


@router.delete("/workspaces/{workspace_id}/members/{user_id}", status_code=204)
async def remove_workspace_member(
    workspace_id: uuid.UUID, user_id: uuid.UUID, caller: WorkspaceAdmin
) -> Response:
    await workspaces.remove_member(caller.session, caller.actor, workspace_id, user_id)
    return Response(status_code=204)


@router.put("/workspaces/{workspace_id}/teams/{team_id}", status_code=204)
async def set_workspace_team(
    workspace_id: uuid.UUID, team_id: uuid.UUID, body: WorkspaceRoleIn, caller: WorkspaceAdmin
) -> Response:
    await workspaces.set_team(caller.session, caller.actor, workspace_id, team_id, body.role)
    return Response(status_code=204)


@router.delete("/workspaces/{workspace_id}/teams/{team_id}", status_code=204)
async def remove_workspace_team(
    workspace_id: uuid.UUID, team_id: uuid.UUID, caller: WorkspaceAdmin
) -> Response:
    await workspaces.remove_team(caller.session, caller.actor, workspace_id, team_id)
    return Response(status_code=204)


# Audit log


@router.get("/audit", response_model=AuditPage)
async def list_audit(
    caller: AnyAdmin,
    workspace_id: uuid.UUID | None = None,
    action: Annotated[str | None, Query(max_length=100)] = None,
    actor: uuid.UUID | None = None,
    before: Annotated[str | None, Query(max_length=1000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
) -> AuditPage:
    """Events newest first. Org admins see the whole org; a workspace admin names their workspace."""
    if workspace_id is None:
        if not caller.is_org_admin:
            raise admin_errors.ForbiddenError
        scope = None
    else:
        await workspace_admin(workspace_id, caller)
        scope = [workspace_id]
    try:
        cursor = None if before is None else decode_keyset(before)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_cursor") from exc
    rows, more = await audit.list_events(
        caller.session,
        audit.AuditQuery(
            workspace_ids=scope, action_prefix=action, actor_user_id=actor, before=cursor, limit=limit
        ),
    )
    items = [
        AuditEventOut(
            id=str(e.id),
            created_at=e.created_at,
            actor=None if u is None else Person.of(u),
            action=e.action,
            target_type=e.target_type,
            target_id=e.target_id,
            workspace_id=None if e.workspace_id is None else str(e.workspace_id),
            details=e.details,
            ip_address=None if e.ip_address is None else str(e.ip_address),
        )
        for e, u in rows
    ]
    last = rows[-1][0] if rows else None
    return AuditPage(items=items, next=encode_keyset(last.created_at, last.id) if more and last else None)


# Access review (spec 094)

SHA256_HEADER = "X-Tabayyun-Content-SHA256"


class AccessReviewOrg(BaseModel):
    id: str
    name: str


class AccessReviewOut(BaseModel):
    """The access list as of `generated_at`. `sha256` is of the CSV the same state gives, so
    the JSON and the CSV of one state carry one hash."""

    generated_at: datetime
    org: AccessReviewOrg
    sha256: str
    members: list[access_review.Row]
    workspace_access: list[access_review.Row]
    teams: list[access_review.Row]
    service_accounts: list[access_review.Row]
    api_tokens: list[access_review.Row]
    embed_keys: list[access_review.Row]
    invitations: list[access_review.Row]
    shares: list[access_review.Row]


class AttestationIn(BaseModel):
    sha256: str = Field(pattern=access_review.SHA256_PATTERN)
    note: str = Field(default="", max_length=access_review.NOTE_MAX)


class AttestationOut(BaseModel):
    id: str
    created_at: datetime
    actor: Person | None
    sha256: str
    note: str

    @classmethod
    def of(cls, event: Any, actor: User | None) -> AttestationOut:
        return cls(
            id=str(event.id),
            created_at=event.created_at,
            actor=None if actor is None else Person.of(actor),
            sha256=str(event.details.get("sha256", "")),
            note=str(event.details.get("note", "")),
        )


@router.get("/access-review", response_model=AccessReviewOut)
async def export_access_review(
    request: Request, caller: OrgAdmin, format: Literal["json", "csv"] = "json"
) -> Any:
    """Who holds which access in the org, read in one snapshot, as JSON or as CSV (with the
    hash in `X-Tabayyun-Content-SHA256`); each call writes `access_review.exported`."""
    now = runs_service.utc_now()
    # The gate has read what it needs. End the request's transaction here, so that its
    # connection is back in the pool while the snapshot takes one of its own: a request
    # that held one and waited for a second could use up the pool with its like. Nothing
    # more is asked of the request's session; the event gets a transaction of its own.
    await caller.session.commit()
    factory = request.app.state.session_factory
    review = await access_review.snapshot(factory, caller.principal.org_id, now)
    async with for_org(factory, caller.principal.org_id)() as own, own.begin():
        await access_review.record_export(own, caller.actor, review, format)
    if format == "csv":
        name = f"tabayyun-access-review-{now:%Y%m%dT%H%M%SZ}.csv"
        return Response(
            content=review.csv_text.encode(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{name}"',
                SHA256_HEADER: review.sha256,
                "Cache-Control": "no-store",
            },
        )
    return AccessReviewOut(
        generated_at=review.generated_at,
        org=AccessReviewOrg(id=str(review.org_id), name=review.org_name),
        sha256=review.sha256,
        **review.sections,
    )


@router.post("/access-review/attestations", response_model=AttestationOut, status_code=201)
async def attest_access_review(body: AttestationIn, caller: OrgAdmin) -> AttestationOut:
    """Record that the caller reviewed the export with this hash (422 `unknown_export` when
    the org made none with it in the last 30 days)."""
    event = await access_review.attest(
        caller.session, caller.actor, body.sha256, body.note, now=runs_service.utc_now()
    )
    actor = await caller.session.get(User, caller.principal.user_id)
    return AttestationOut.of(event, actor)


@router.get("/access-review/attestations", response_model=list[AttestationOut])
async def list_access_review_attestations(caller: OrgAdmin) -> list[AttestationOut]:
    """The org's last 50 sign-offs, newest first."""
    found = await access_review.list_attestations(caller.session, caller.principal.org_id)
    return [AttestationOut.of(a.event, a.actor) for a in found]


# Licence (spec 095)


class LicenceUsageOut(BaseModel):
    """Counts of the whole install, not of the caller's org. `invited` are the open
    invitations to people who hold no seat yet: each would take one on accepting."""

    series: int
    seats: int
    invited: int


class LicenceEntitlementsOut(BaseModel):
    max_series: int | None
    max_seats: int | None
    check_packs: list[str]
    features: list[str]


class AdminLicenceOut(LicenceOut):
    """The licence as an org admin sees it. `entitlements` are what the file names (they
    hold in the states `valid`, `expiring` and `grace`); `reason` says in words why the
    state is `invalid` or `missing`. Never the licence's text or its signature."""

    id: str | None
    customer: str | None
    issued_at: datetime | None
    not_before: datetime | None
    key_id: str | None
    grace_days: int | None
    reason: str | None
    entitlements: LicenceEntitlementsOut | None
    usage: LicenceUsageOut | None


@router.get("/licence", response_model=AdminLicenceOut)
async def get_admin_licence(request: Request, caller: OrgAdmin) -> AdminLicenceOut:
    """Whom the licence is for, its period and state, what it allows and how much of each
    limit is used. With licensing off: the state `off` and nothing else, and no count is
    asked of the database."""
    status = await current_status(request)
    base = LicenceOut.of(status).model_dump()
    licensing = licence_enforce.licensing_of(request)
    if not status.enforced or licensing is None:
        return AdminLicenceOut(
            **base,
            id=None,
            customer=None,
            issued_at=None,
            not_before=None,
            key_id=None,
            grace_days=None,
            reason=None,
            entitlements=None,
            usage=None,
        )
    found = status.licence
    counted = await licence_enforce.shown_usage(caller.session, licensing)
    return AdminLicenceOut(
        **base,
        id=None if found is None else found.id,
        customer=None if found is None else found.customer,
        issued_at=None if found is None else found.issued_at,
        not_before=None if found is None else found.not_before,
        key_id=None if found is None else found.key_id,
        grace_days=status.grace_days,
        reason=status.reason,
        entitlements=None if found is None else LicenceEntitlementsOut(**found.entitlements.to_json()),
        usage=LicenceUsageOut(series=counted.series, seats=counted.seats, invited=counted.invited),
    )
