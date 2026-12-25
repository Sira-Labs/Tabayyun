"""`authorize()` and `visible_workspaces()`: the one authorization path (ADR-0007, spec 007).

Both read the membership tables inside the caller's tenant transaction, so row-level security
already limits them to the principal's org. `authorize` raises `NotVisibleError` when the principal
has no role in the workspace (the caller answers 404, as for a row that does not exist) and
`ForbiddenError` when the role is too low for the action (403).

A principal with a grant (a request with an API token, spec 087) is held to it here, in the
one path: its workspace is the only one it has a role in, its role there is the lower of the
service account's and the token's, and it may only read and write.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Select, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.authz.roles import (
    ORG_ADMINS,
    TOKEN_ACTIONS,
    Action,
    OrgRole,
    WorkspaceRole,
    allows,
    capped,
    effective_role,
)
from tabayyun.authz.scope import Principal, TokenGrant
from tabayyun.db.models import (
    OrgMembership,
    TeamMember,
    User,
    Workspace,
    WorkspaceMembership,
    WorkspaceTeamRole,
)


class NotVisibleError(Exception):
    """The principal has no role in the workspace: it does not exist for them."""


class ForbiddenError(Exception):
    """The principal sees the workspace, but their role does not allow the action."""


def _active_member(principal: Principal) -> Select[str]:
    """The principal's org role, only while their user is not disabled."""
    return (
        select(OrgMembership.role)
        .join(User, User.id == OrgMembership.user_id)
        .where(
            OrgMembership.org_id == principal.org_id,
            OrgMembership.user_id == principal.user_id,
            User.disabled_at.is_(None),
        )
    )


def _grant_cap(grant: TokenGrant) -> WorkspaceRole:
    """The grant's role; a value that is no workspace role caps at nothing (`capped`)."""
    try:
        return WorkspaceRole(grant.role)
    except ValueError:
        return WorkspaceRole.ADMIN


async def workspace_role(
    session: AsyncSession, principal: Principal, workspace_id: uuid.UUID
) -> WorkspaceRole | None:
    """The principal's effective role in the workspace, or None when they have none. With a
    token's grant: none outside the grant's workspace, and at most the grant's role in it."""
    grant = principal.grant
    if grant is not None and grant.workspace_id != workspace_id:
        return None
    in_org = await session.scalar(
        select(Workspace.id).where(Workspace.id == workspace_id, Workspace.org_id == principal.org_id)
    )
    if in_org is None:
        return None
    org_role = await session.scalar(_active_member(principal))
    direct = await session.scalar(
        select(WorkspaceMembership.role).where(
            WorkspaceMembership.workspace_id == workspace_id,
            WorkspaceMembership.user_id == principal.user_id,
        )
    )
    team_roles = await session.scalars(
        select(WorkspaceTeamRole.role)
        .join(TeamMember, TeamMember.team_id == WorkspaceTeamRole.team_id)
        .where(WorkspaceTeamRole.workspace_id == workspace_id, TeamMember.user_id == principal.user_id)
    )
    role = effective_role(
        None if org_role is None else OrgRole(org_role),
        None if direct is None else WorkspaceRole(direct),
        [WorkspaceRole(role) for role in team_roles],
    )
    return role if grant is None else capped(role, _grant_cap(grant))


async def authorize(
    session: AsyncSession, principal: Principal, action: Action, workspace_id: uuid.UUID
) -> WorkspaceRole:
    """The principal's role when it allows `action`; raises `NotVisibleError` or `ForbiddenError`."""
    role = await workspace_role(session, principal, workspace_id)
    if role is None:
        raise NotVisibleError(str(workspace_id))
    if principal.grant is not None and action not in TOKEN_ACTIONS:
        raise ForbiddenError(f"a token may not {action}")
    if not allows(role, action):
        raise ForbiddenError(f"{role} may not {action}")
    return role


async def workspace_roles(
    session: AsyncSession, principal: Principal
) -> list[tuple[Workspace, WorkspaceRole]]:
    """Every workspace of the principal's org in which they hold a role, with that role, by name.

    Three queries whatever the number of workspaces; `effective_role` combines them as
    `workspace_role` does for one workspace. With a token's grant: its workspace only, with
    the capped role.
    """
    grant = principal.grant
    org_role = await session.scalar(_active_member(principal))
    if org_role is None:
        return []
    direct = dict(
        (
            await session.execute(
                select(WorkspaceMembership.workspace_id, WorkspaceMembership.role).where(
                    WorkspaceMembership.user_id == principal.user_id
                )
            )
        ).all()
    )
    via_team: dict[uuid.UUID, list[WorkspaceRole]] = {}
    team_rows = await session.execute(
        select(WorkspaceTeamRole.workspace_id, WorkspaceTeamRole.role)
        .join(TeamMember, TeamMember.team_id == WorkspaceTeamRole.team_id)
        .where(TeamMember.user_id == principal.user_id)
    )
    for workspace_id, team_role in team_rows:
        via_team.setdefault(workspace_id, []).append(WorkspaceRole(team_role))
    workspaces = await session.scalars(
        select(Workspace).where(Workspace.org_id == principal.org_id).order_by(Workspace.name, Workspace.id)
    )
    result = []
    for workspace in workspaces:
        own = direct.get(workspace.id)
        effective = effective_role(
            OrgRole(org_role), None if own is None else WorkspaceRole(own), via_team.get(workspace.id, [])
        )
        if grant is not None:
            effective = capped(effective, _grant_cap(grant)) if workspace.id == grant.workspace_id else None
        if effective is not None:
            result.append((workspace, effective))
    return result


def visible_workspaces(principal: Principal) -> Select[uuid.UUID]:
    """Ids of the workspaces in which the principal has any role (the `visible_ids()` of ADR-0007)."""
    member = _active_member(principal).exists()
    admin_roles = [role.value for role in ORG_ADMINS]
    org_admin = _active_member(principal).where(OrgMembership.role.in_(admin_roles)).exists()
    direct = exists().where(
        WorkspaceMembership.workspace_id == Workspace.id, WorkspaceMembership.user_id == principal.user_id
    )
    via_team = exists().where(
        WorkspaceTeamRole.workspace_id == Workspace.id,
        TeamMember.team_id == WorkspaceTeamRole.team_id,
        TeamMember.user_id == principal.user_id,
    )
    visible = select(Workspace.id).where(
        Workspace.org_id == principal.org_id, and_(member, or_(org_admin, direct, via_team))
    )
    if principal.grant is not None:
        # A token sees its own workspace and no other.
        visible = visible.where(Workspace.id == principal.grant.workspace_id)
    return visible
