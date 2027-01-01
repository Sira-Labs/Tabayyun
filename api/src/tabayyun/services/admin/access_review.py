"""The access review (spec 094): who holds which access in an org, and the sign-off.

`snapshot` reads the whole list in one transaction of its own (`REPEATABLE READ`, read-only),
in the caller's org under row-level security, so every section shows the same instant. The
rows are ordered by their own keys, and the CSV is made from them alone: the same state
gives the same bytes, and the SHA-256 of those bytes is the hash both formats carry. The
time of the export is not part of the CSV.

Nothing secret is read into a row: of an API token its id and name, never the token, its
prefix or its hash; of an embed key its id and name; of a link share no token or password
hash. The bootstrap user (spec 007) is a placeholder and appears nowhere.

`attest` records that a person reviewed an export: it needs the hash of an export this org
made in the last `ATTEST_WINDOW`, which is how the sign-off names what was reviewed.
"""

from __future__ import annotations

import csv
import hashlib
import io
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from tabayyun.authz.roles import ORG_ADMINS
from tabayyun.db import for_org
from tabayyun.db.models import (
    BOOTSTRAP_USER_ID,
    PERSON,
    ApiToken,
    AuditEvent,
    EmbedKey,
    Invitation,
    Org,
    OrgMembership,
    Report,
    Series,
    ServiceAccount,
    Share,
    Team,
    TeamMember,
    User,
    UserIdentity,
    Workspace,
    WorkspaceMembership,
    WorkspaceTeamRole,
)
from tabayyun.services.admin import audit
from tabayyun.services.admin.errors import InvalidError
from tabayyun.services.triage import csv_cell

EXPORTED = "access_review.exported"
ATTESTED = "access_review.attested"
ATTEST_WINDOW = timedelta(days=30)
ATTESTATIONS_LISTED = 50
NOTE_MAX = 2000
SHA256_PATTERN = r"^[0-9a-f]{64}$"

# A cell: text, a flag, nothing, or several texts (a person's identities).
Cell = str | bool | None | list[str]
Row = dict[str, Cell]

# The sections in the order of the export, each with its columns in order. The CSV has one
# header: `section`, then every column in order of first appearance; a section leaves the
# columns it does not have empty.
SECTIONS: dict[str, tuple[str, ...]] = {
    "members": (
        "user_id",
        "email",
        "name",
        "org_role",
        "created_at",
        "last_sign_in_at",
        "identities",
        "disabled",
    ),
    "workspace_access": ("workspace", "user_id", "email", "name", "role", "via", "team"),
    "teams": ("team", "user_id", "email", "name"),
    "service_accounts": ("user_id", "name", "workspace", "role", "created_by", "created_at", "disabled"),
    "api_tokens": (
        "id",
        "name",
        "service_account",
        "workspace",
        "role",
        "created_at",
        "expires_at",
        "last_used_at",
        "revoked",
    ),
    "embed_keys": ("id", "name", "workspace", "created_at", "last_used_at"),
    "invitations": (
        "email",
        "org_role",
        "workspace",
        "role",
        "invited_by",
        "created_at",
        "expires_at",
    ),
    "shares": (
        "id",
        "workspace",
        "resource_type",
        "resource",
        "subject_type",
        "subject",
        "role",
        "created_by",
        "created_at",
        "expires_at",
    ),
}
CSV_COLUMNS: tuple[str, ...] = (
    "section",
    *dict.fromkeys(column for columns in SECTIONS.values() for column in columns),
)


@dataclass(frozen=True)
class Review:
    """One export: the org, when it was read, its sections, and the CSV with its hash."""

    org_id: uuid.UUID
    org_name: str
    generated_at: datetime
    sections: dict[str, list[Row]]
    csv_text: str
    sha256: str

    @property
    def counts(self) -> dict[str, int]:
        """Rows per section."""
        return {name: len(rows) for name, rows in self.sections.items()}


@dataclass(frozen=True)
class Attestation:
    """A recorded sign-off: the event, and who made it (None when their user is gone)."""

    event: AuditEvent
    actor: User | None


def _time(value: datetime | None) -> str | None:
    """A timestamp as ISO 8601 in UTC with microseconds, or None."""
    if value is None:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _who(user: User | None) -> str | None:
    """How a row names a user: the email of a person, the name of a service account."""
    if user is None:
        return None
    return user.email or user.display_name


def _text(value: Cell) -> str:
    """A cell as CSV text, before the formula guard."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "; ".join(value)
    return value


def to_csv(sections: Mapping[str, Iterable[Row]]) -> str:
    """The sections as one CSV text with RFC 4180 line ends: a `section` column first, then
    `CSV_COLUMNS`. Every cell passes the formula guard of the other exports."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for name, rows in sections.items():
        for row in rows:
            cells = [name, *(_text(row.get(column)) for column in CSV_COLUMNS[1:])]
            writer.writerow([csv_cell(cell) for cell in cells])
    return out.getvalue()


def digest(csv_text: str) -> str:
    """SHA-256 of the CSV's UTF-8 bytes, in hex."""
    return hashlib.sha256(csv_text.encode()).hexdigest()


def _people(org_id: uuid.UUID) -> Any:
    """Members of the org who are people: no service account, not the bootstrap user."""
    return and_(
        OrgMembership.org_id == org_id,
        OrgMembership.user_id != BOOTSTRAP_USER_ID,
        User.kind == PERSON,
    )


async def _members(session: AsyncSession, org_id: uuid.UUID) -> list[Row]:
    logins = (
        select(
            UserIdentity.user_id,
            func.max(UserIdentity.last_login_at).label("last"),
            func.array_agg(func.distinct(UserIdentity.issuer)).label("issuers"),
        )
        .group_by(UserIdentity.user_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(OrgMembership, User, logins.c.last, logins.c.issuers)
            .join(User, User.id == OrgMembership.user_id)
            .outerjoin(logins, logins.c.user_id == User.id)
            .where(_people(org_id))
            .order_by(User.email, User.id)
        )
    ).all()
    return [
        {
            "user_id": str(user.id),
            "email": user.email,
            "name": user.display_name,
            "org_role": membership.role,
            "created_at": _time(membership.created_at),
            "last_sign_in_at": _time(last),
            "identities": sorted(issuers or []),
            "disabled": user.disabled_at is not None,
        }
        for membership, user, last, issuers in rows
    ]


async def _workspace_access(session: AsyncSession, org_id: uuid.UUID) -> list[Row]:
    """One row per way a person holds a role in a workspace: directly, through a team, or
    through their org role (owners and admins act as admin everywhere, spec 007)."""
    found: list[tuple[str, User, str, str, str | None]] = []
    direct = await session.execute(
        select(Workspace.name, User, WorkspaceMembership.role)
        .join(Workspace, Workspace.id == WorkspaceMembership.workspace_id)
        .join(User, User.id == WorkspaceMembership.user_id)
        .join(OrgMembership, and_(OrgMembership.user_id == User.id, OrgMembership.org_id == org_id))
        .where(WorkspaceMembership.org_id == org_id, _people(org_id))
    )
    found += [(workspace, user, role, "direct", None) for workspace, user, role in direct.all()]
    by_team = await session.execute(
        select(Workspace.name, User, WorkspaceTeamRole.role, Team.name)
        .join(Workspace, Workspace.id == WorkspaceTeamRole.workspace_id)
        .join(Team, Team.id == WorkspaceTeamRole.team_id)
        .join(TeamMember, TeamMember.team_id == Team.id)
        .join(User, User.id == TeamMember.user_id)
        .join(OrgMembership, and_(OrgMembership.user_id == User.id, OrgMembership.org_id == org_id))
        .where(WorkspaceTeamRole.org_id == org_id, _people(org_id))
    )
    found += [(workspace, user, role, "team", team) for workspace, user, role, team in by_team.all()]
    by_org = await session.execute(
        select(Workspace.name, User)
        .select_from(OrgMembership)
        .join(User, User.id == OrgMembership.user_id)
        .join(Workspace, Workspace.org_id == OrgMembership.org_id)
        .where(_people(org_id), OrgMembership.role.in_([role.value for role in ORG_ADMINS]))
    )
    found += [(workspace, user, "admin", "org_role", None) for workspace, user in by_org.all()]
    found.sort(key=lambda r: (r[0], r[1].email or "", str(r[1].id), r[3], r[4] or "", r[2]))
    return [
        {
            "workspace": workspace,
            "user_id": str(user.id),
            "email": user.email,
            "name": user.display_name,
            "role": role,
            "via": via,
            "team": team,
        }
        for workspace, user, role, via, team in found
    ]


async def _teams(session: AsyncSession, org_id: uuid.UUID) -> list[Row]:
    """One row per member of each team; a team without members has one row without a user."""
    rows = (
        await session.execute(
            select(Team, User)
            .outerjoin(TeamMember, TeamMember.team_id == Team.id)
            .outerjoin(User, User.id == TeamMember.user_id)
            .where(Team.org_id == org_id)
            .order_by(Team.name, Team.id, User.email, User.id)
        )
    ).all()
    return [
        {
            "team": team.name,
            "user_id": None if user is None else str(user.id),
            "email": None if user is None else user.email,
            "name": None if user is None else user.display_name,
        }
        for team, user in rows
    ]


async def _service_accounts(session: AsyncSession, org_id: uuid.UUID) -> list[Row]:
    creator = aliased(User)
    rows = (
        await session.execute(
            select(ServiceAccount, Workspace.name, WorkspaceMembership.role, creator)
            .join(Workspace, Workspace.id == ServiceAccount.workspace_id)
            .outerjoin(
                WorkspaceMembership,
                and_(
                    WorkspaceMembership.workspace_id == ServiceAccount.workspace_id,
                    WorkspaceMembership.user_id == ServiceAccount.user_id,
                ),
            )
            .outerjoin(creator, creator.id == ServiceAccount.created_by)
            .where(ServiceAccount.org_id == org_id)
            .order_by(Workspace.name, ServiceAccount.name, ServiceAccount.user_id)
        )
    ).all()
    return [
        {
            "user_id": str(account.user_id),
            "name": account.name,
            "workspace": workspace,
            "role": role,
            "created_by": _who(created_by),
            "created_at": _time(account.created_at),
            "disabled": account.disabled_at is not None,
        }
        for account, workspace, role, created_by in rows
    ]


async def _api_tokens(session: AsyncSession, org_id: uuid.UUID) -> list[Row]:
    """Every token row, revoked and expired ones too: the review sees that they ended."""
    rows = (
        await session.execute(
            select(
                ApiToken.id,
                ApiToken.name,
                ApiToken.role,
                ApiToken.created_at,
                ApiToken.expires_at,
                ApiToken.last_used_at,
                ApiToken.revoked_at,
                ServiceAccount.name,
                Workspace.name,
            )
            .join(ServiceAccount, ServiceAccount.user_id == ApiToken.service_account_id)
            .join(Workspace, Workspace.id == ApiToken.workspace_id)
            .where(ApiToken.org_id == org_id)
            .order_by(Workspace.name, ServiceAccount.name, ApiToken.created_at, ApiToken.id)
        )
    ).all()
    return [
        {
            "id": str(token_id),
            "name": name,
            "service_account": account,
            "workspace": workspace,
            "role": role,
            "created_at": _time(created_at),
            "expires_at": _time(expires_at),
            "last_used_at": _time(last_used_at),
            "revoked": revoked_at is not None,
        }
        for token_id, name, role, created_at, expires_at, last_used_at, revoked_at, account, workspace in rows
    ]


async def _embed_keys(session: AsyncSession, org_id: uuid.UUID) -> list[Row]:
    """The keys that can still sign: a revoked key opens nothing."""
    rows = (
        await session.execute(
            select(EmbedKey.id, EmbedKey.name, EmbedKey.created_at, EmbedKey.last_used_at, Workspace.name)
            .join(Workspace, Workspace.id == EmbedKey.workspace_id)
            .where(EmbedKey.org_id == org_id, EmbedKey.revoked_at.is_(None))
            .order_by(Workspace.name, EmbedKey.name, EmbedKey.id)
        )
    ).all()
    return [
        {
            "id": str(key_id),
            "name": name,
            "workspace": workspace,
            "created_at": _time(created_at),
            "last_used_at": _time(last_used_at),
        }
        for key_id, name, created_at, last_used_at, workspace in rows
    ]


async def _invitations(session: AsyncSession, org_id: uuid.UUID, now: datetime) -> list[Row]:
    """The invitations still open: not accepted, not revoked, not expired."""
    inviter = aliased(User)
    rows = (
        await session.execute(
            select(Invitation, Workspace.name, inviter)
            .outerjoin(Workspace, Workspace.id == Invitation.workspace_id)
            .outerjoin(inviter, inviter.id == Invitation.invited_by)
            .where(
                Invitation.org_id == org_id,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
                Invitation.expires_at > now,
            )
            .order_by(Invitation.email, Invitation.id)
        )
    ).all()
    return [
        {
            "email": invitation.email,
            "org_role": invitation.org_role,
            "workspace": workspace,
            "role": invitation.workspace_role,
            "invited_by": _who(invited_by),
            "created_at": _time(invitation.created_at),
            "expires_at": _time(invitation.expires_at),
        }
        for invitation, workspace, invited_by in rows
    ]


async def _shares(session: AsyncSession, org_id: uuid.UUID, now: datetime) -> list[Row]:
    """The live shares: links, and grants to a user or a team (spec 040). Of a link only its
    label; the columns named here never include a token or password hash."""
    creator, grantee = aliased(User), aliased(User)
    rows = (
        await session.execute(
            select(
                Share.id,
                Share.resource_type,
                Share.resource_id,
                Share.subject_type,
                Share.label,
                Share.role,
                Share.created_at,
                Share.expires_at,
                Workspace.name,
                func.coalesce(Series.name, Report.name),
                creator,
                grantee,
                Team.name,
            )
            .join(Workspace, Workspace.id == Share.workspace_id)
            .outerjoin(Series, and_(Share.resource_type == "series", Series.id == Share.resource_id))
            .outerjoin(Report, and_(Share.resource_type == "report", Report.id == Share.resource_id))
            .outerjoin(creator, creator.id == Share.created_by)
            .outerjoin(grantee, and_(Share.subject_type == "user", grantee.id == Share.subject_id))
            .outerjoin(Team, and_(Share.subject_type == "team", Team.id == Share.subject_id))
            .where(
                Share.org_id == org_id,
                Share.ended_at.is_(None),
                or_(Share.expires_at.is_(None), Share.expires_at > now),
            )
            .order_by(Workspace.name, Share.created_at, Share.id)
        )
    ).all()
    out: list[Row] = []
    for (
        share_id,
        resource_type,
        resource_id,
        subject_type,
        label,
        role,
        created_at,
        expires_at,
        workspace,
        resource_name,
        created_by,
        user,
        team,
    ) in rows:
        subject = {"user": _who(user), "team": team}.get(subject_type, label)
        out.append(
            {
                "id": str(share_id),
                "workspace": workspace,
                "resource_type": resource_type,
                # The name of a series or report; its id when the row is gone; nothing for
                # a share of the findings list or the overview, which name the workspace.
                "resource": resource_name or (None if resource_id is None else str(resource_id)),
                "subject_type": subject_type,
                "subject": subject,
                "role": role,
                "created_by": _who(created_by),
                "created_at": _time(created_at),
                "expires_at": _time(expires_at),
            }
        )
    return out


async def snapshot(factory: async_sessionmaker[AsyncSession], org_id: uuid.UUID, now: datetime) -> Review:
    """The access list of `org_id` as of one database snapshot. `factory` is the app's plain
    session factory: the read runs in a transaction of its own, in the org's tenant context."""
    async with for_org(factory, org_id)() as session:
        # Set before the transaction begins: every section then reads the same snapshot.
        await session.connection(
            execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
        )
        org_name = await session.scalar(select(Org.name).where(Org.id == org_id))
        sections: dict[str, list[Row]] = {
            "members": await _members(session, org_id),
            "workspace_access": await _workspace_access(session, org_id),
            "teams": await _teams(session, org_id),
            "service_accounts": await _service_accounts(session, org_id),
            "api_tokens": await _api_tokens(session, org_id),
            "embed_keys": await _embed_keys(session, org_id),
            "invitations": await _invitations(session, org_id, now),
            "shares": await _shares(session, org_id, now),
        }
        await session.rollback()
    csv_text = to_csv(sections)
    return Review(
        org_id=org_id,
        org_name=org_name or "",
        generated_at=now,
        sections=sections,
        csv_text=csv_text,
        sha256=digest(csv_text),
    )


async def record_export(session: AsyncSession, actor: audit.Actor, review: Review, fmt: str) -> None:
    """The audit event of one export, in the caller's transaction."""
    await audit.record(
        session,
        actor,
        EXPORTED,
        "org",
        review.org_id,
        details={"format": fmt, "sha256": review.sha256, "rows": review.counts},
    )


async def attest(
    session: AsyncSession, actor: audit.Actor, sha256: str, note: str, *, now: datetime
) -> AuditEvent:
    """Record that `actor` reviewed the export with this hash; InvalidError("unknown_export")
    when the org made no export with it in the last `ATTEST_WINDOW`."""
    known = await session.scalar(
        select(AuditEvent.id)
        .where(
            AuditEvent.org_id == actor.org_id,
            AuditEvent.action == EXPORTED,
            AuditEvent.details["sha256"].astext == sha256,
            AuditEvent.created_at >= now - ATTEST_WINDOW,
        )
        .limit(1)
    )
    if known is None:
        raise InvalidError("unknown_export")
    event = await audit.record(
        session, actor, ATTESTED, "org", actor.org_id, details={"sha256": sha256, "note": note}
    )
    await session.flush()
    await session.refresh(event)
    return event


async def list_attestations(session: AsyncSession, org_id: uuid.UUID) -> list[Attestation]:
    """The org's last `ATTESTATIONS_LISTED` sign-offs, newest first."""
    rows = (
        await session.execute(
            select(AuditEvent, User)
            .outerjoin(User, User.id == AuditEvent.actor_user_id)
            .where(AuditEvent.org_id == org_id, AuditEvent.action == ATTESTED)
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .limit(ATTESTATIONS_LISTED)
        )
    ).all()
    return [Attestation(event=event, actor=user) for event, user in rows]
