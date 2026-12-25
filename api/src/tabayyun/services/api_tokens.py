"""Service accounts and their API tokens (spec 087, ADR-0034): what a workspace admin manages.

A service account is a user row of kind `service` bound to one workspace; its role there is
its `workspace_memberships` row, `viewer` or `editor`. The user row itself follows the
`service_accounts` row through a database trigger (migration 0041), since the app login
cannot write `users`. A token is stored as a keyed hash beside a short prefix, and the token
itself leaves this module once, in the result of `create_token`.

Every function runs in the caller's tenant transaction, so row-level security keeps it to
the org, and every change writes its audit event there: never a token or a hash, the prefix
where a token is named.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.api_tokens import new_api_token
from tabayyun.authz.roles import RANK, TOKEN_ROLES, WorkspaceRole
from tabayyun.authz.scope import Scope
from tabayyun.db.models import ApiToken, ServiceAccount, Workspace, WorkspaceMembership
from tabayyun.services.admin import audit
from tabayyun.services.admin.errors import ConflictError, InvalidError, NotFoundError
from tabayyun.services.admin.names import clean_name

MAX_ACCOUNTS = 50
MAX_LIVE_TOKENS = 20
MIN_DAYS = 1
TokenState = Literal["active", "expired", "revoked"]


@dataclass(frozen=True)
class TokenPolicy:
    """The settings a token is issued under. Without a session secret (dev mode without one)
    there is no key for token hashes, and none is issued."""

    secret: str | None
    default_days: int
    max_days: int


@dataclass(frozen=True)
class Account:
    """A service account with its role now and the number of its tokens that can be used."""

    row: ServiceAccount
    role: WorkspaceRole
    active_tokens: int


@dataclass(frozen=True)
class Issued:
    """A token just issued: its row and, this once, the token."""

    row: ApiToken
    token: str


def token_role(value: str) -> WorkspaceRole:
    """`value` as a role a service account or a token may hold; InvalidError("invalid_role")
    for anything else, `admin` included."""
    try:
        role = WorkspaceRole(value)
    except ValueError as exc:
        raise InvalidError("invalid_role") from exc
    if role not in TOKEN_ROLES:
        raise InvalidError("invalid_role")
    return role


def lifetime(days: int | None, policy: TokenPolicy) -> timedelta:
    """How long a token issued for `days` lives (the default without it);
    InvalidError("invalid_expiry") below one day or above the maximum."""
    wanted = policy.default_days if days is None else days
    if not MIN_DAYS <= wanted <= policy.max_days:
        raise InvalidError("invalid_expiry")
    return timedelta(days=wanted)


def state_of(token: ApiToken, now: datetime) -> TokenState:
    """Whether the token can still be used: a revoked one is `revoked` even when it has also
    run out."""
    if token.revoked_at is not None:
        return "revoked"
    return "expired" if token.expires_at <= now else "active"


async def _lock_workspace(session: AsyncSession, scope: Scope) -> None:
    """Hold the workspace's row until the transaction ends, so that two changes of its
    accounts made at once see each other's (names, the limits)."""
    found = await session.scalar(
        select(Workspace.id)
        .where(Workspace.id == scope.workspace_id, Workspace.org_id == scope.org_id)
        .with_for_update()
    )
    if found is None:
        raise NotFoundError


async def _role_of(session: AsyncSession, account: ServiceAccount) -> WorkspaceRole:
    """The account's role in its workspace now; `viewer` when its membership is missing
    (which leaves it without any access: `authorize()` reads the same row)."""
    role = await session.scalar(
        select(WorkspaceMembership.role).where(
            WorkspaceMembership.workspace_id == account.workspace_id,
            WorkspaceMembership.user_id == account.user_id,
        )
    )
    return WorkspaceRole.VIEWER if role is None else WorkspaceRole(role)


async def get_account(session: AsyncSession, scope: Scope, account_id: uuid.UUID) -> ServiceAccount:
    """The account of this workspace; NotFoundError for any other id."""
    account = await session.scalar(
        select(ServiceAccount).where(
            ServiceAccount.user_id == account_id,
            ServiceAccount.org_id == scope.org_id,
            ServiceAccount.workspace_id == scope.workspace_id,
        )
    )
    if account is None:
        raise NotFoundError
    return account


async def describe(session: AsyncSession, account: ServiceAccount) -> Account:
    """The account with its role and the number of its tokens that are neither revoked nor
    expired."""
    active = await session.scalar(
        select(func.count())
        .select_from(ApiToken)
        .where(
            ApiToken.service_account_id == account.user_id,
            ApiToken.revoked_at.is_(None),
            ApiToken.expires_at > func.now(),
        )
    )
    return Account(row=account, role=await _role_of(session, account), active_tokens=int(active or 0))


async def list_accounts(session: AsyncSession, scope: Scope) -> list[Account]:
    """The workspace's service accounts by name."""
    rows = await session.scalars(
        select(ServiceAccount)
        .where(ServiceAccount.org_id == scope.org_id, ServiceAccount.workspace_id == scope.workspace_id)
        .order_by(func.lower(ServiceAccount.name), ServiceAccount.user_id)
    )
    return [await describe(session, account) for account in rows]


async def _name_free(session: AsyncSession, scope: Scope, name: str, *, besides: uuid.UUID | None) -> None:
    """InvalidError("name_taken") when another account of the workspace has the name."""
    stmt = select(ServiceAccount.user_id).where(
        ServiceAccount.workspace_id == scope.workspace_id, ServiceAccount.name == name
    )
    if besides is not None:
        stmt = stmt.where(ServiceAccount.user_id != besides)
    if await session.scalar(stmt) is not None:
        raise InvalidError("name_taken")


async def create_account(
    session: AsyncSession, scope: Scope, actor: audit.Actor, name: str, role: str
) -> Account:
    """A new service account with `role` in the workspace.

    Raises:
        InvalidError: `invalid_name`, `invalid_role`, `name_taken`, or `too_many` at 50
            accounts in the workspace.
    """
    cleaned, wanted = clean_name(name), token_role(role)
    await _lock_workspace(session, scope)
    count = await session.scalar(
        select(func.count())
        .select_from(ServiceAccount)
        .where(ServiceAccount.workspace_id == scope.workspace_id)
    )
    if int(count or 0) >= MAX_ACCOUNTS:
        raise InvalidError("too_many")
    await _name_free(session, scope, cleaned, besides=None)
    account = ServiceAccount(
        user_id=uuid.uuid4(),
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        name=cleaned,
        created_by=actor.user_id,
    )
    session.add(account)
    # The trigger makes the user and its org membership with this row; its workspace role
    # can only follow.
    await session.flush()
    session.add(
        WorkspaceMembership(
            org_id=scope.org_id, workspace_id=scope.workspace_id, user_id=account.user_id, role=wanted.value
        )
    )
    await session.flush()
    await session.refresh(account)
    await audit.record(
        session,
        actor,
        "service_account.created",
        "service_account",
        account.user_id,
        workspace_id=scope.workspace_id,
        details={"name": cleaned, "role": wanted.value},
    )
    return Account(row=account, role=wanted, active_tokens=0)


async def update_account(
    session: AsyncSession,
    scope: Scope,
    actor: audit.Actor,
    account_id: uuid.UUID,
    *,
    name: str | None = None,
    role: str | None = None,
    disabled: bool | None = None,
) -> Account:
    """Rename the account, change its role or disable and enable it; what is not given stays.

    A lower role lowers every live token at once (`authorize()` takes the lower of the two),
    and a disabled account's tokens stop working until it is enabled again. Without any
    change no event is written.

    Raises:
        NotFoundError: no such account in the workspace.
        InvalidError: `invalid_name`, `invalid_role` or `name_taken`.
    """
    await _lock_workspace(session, scope)
    account = await get_account(session, scope, account_id)
    changes: dict[str, Any] = {}
    if name is not None:
        cleaned = clean_name(name)
        if cleaned != account.name:
            await _name_free(session, scope, cleaned, besides=account.user_id)
            changes["name"] = audit.change(account.name, cleaned)
            account.name = cleaned
    if role is not None:
        wanted, before = token_role(role), await _role_of(session, account)
        if wanted is not before:
            membership = await session.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.workspace_id == account.workspace_id,
                    WorkspaceMembership.user_id == account.user_id,
                )
            )
            if membership is None:
                session.add(
                    WorkspaceMembership(
                        org_id=account.org_id,
                        workspace_id=account.workspace_id,
                        user_id=account.user_id,
                        role=wanted.value,
                    )
                )
            else:
                membership.role = wanted.value
            changes["role"] = audit.change(before.value, wanted.value)
    if disabled is not None and disabled != (account.disabled_at is not None):
        account.disabled_at = func.now() if disabled else None
        changes["disabled"] = audit.change(not disabled, disabled)
    if changes:
        await session.flush()
        await session.refresh(account)
        await audit.record(
            session,
            actor,
            "service_account.updated",
            "service_account",
            account.user_id,
            workspace_id=scope.workspace_id,
            details={"name": account.name, **changes},
        )
    return await describe(session, account)


async def delete_account(
    session: AsyncSession, scope: Scope, actor: audit.Actor, account_id: uuid.UUID
) -> None:
    """Delete the account and, with it, its tokens. Its user row stays, retired by the
    trigger (no membership, disabled), so that what the account created and its audit
    events keep naming it.

    Raises:
        NotFoundError: no such account in the workspace.
    """
    # The lock `create_token` takes: a token is issued before this and counted, or after
    # it and refused, never issued into an account that is being deleted.
    await _lock_workspace(session, scope)
    account = await get_account(session, scope, account_id)
    tokens = await session.scalar(
        select(func.count()).select_from(ApiToken).where(ApiToken.service_account_id == account.user_id)
    )
    name = account.name
    await session.delete(account)
    await session.flush()
    await audit.record(
        session,
        actor,
        "service_account.deleted",
        "service_account",
        account_id,
        workspace_id=scope.workspace_id,
        details={"name": name, "tokens": int(tokens or 0)},
    )


async def list_tokens(session: AsyncSession, scope: Scope, account_id: uuid.UUID) -> list[ApiToken]:
    """The account's tokens, newest first; NotFoundError for an account of another workspace."""
    account = await get_account(session, scope, account_id)
    rows = await session.scalars(
        select(ApiToken)
        .where(ApiToken.service_account_id == account.user_id)
        .order_by(ApiToken.created_at.desc(), ApiToken.id)
    )
    return list(rows)


async def create_token(
    session: AsyncSession,
    scope: Scope,
    actor: audit.Actor,
    account_id: uuid.UUID,
    policy: TokenPolicy,
    *,
    name: str,
    role: str | None = None,
    expires_in_days: int | None = None,
) -> Issued:
    """Issue a token for the account: with the account's role unless a lower one is named,
    for the default life unless one is named.

    Raises:
        NotFoundError: no such account in the workspace.
        ConflictError: `tokens_unavailable` without a session secret.
        InvalidError: `invalid_name`, `invalid_role`, `role_above_account`, `invalid_expiry`,
            `account_disabled`, or `too_many` at 20 unrevoked tokens of the account.
    """
    await _lock_workspace(session, scope)
    account = await get_account(session, scope, account_id)
    if policy.secret is None:
        raise ConflictError("tokens_unavailable")
    cleaned = clean_name(name)
    life = lifetime(expires_in_days, policy)
    if account.disabled_at is not None:
        raise InvalidError("account_disabled")
    account_role = await _role_of(session, account)
    wanted = account_role if role is None else token_role(role)
    if RANK[wanted] > RANK[account_role]:
        raise InvalidError("role_above_account")
    live = await session.scalar(
        select(func.count())
        .select_from(ApiToken)
        .where(ApiToken.service_account_id == account.user_id, ApiToken.revoked_at.is_(None))
    )
    if int(live or 0) >= MAX_LIVE_TOKENS:
        raise InvalidError("too_many")
    made = new_api_token(policy.secret)
    token = ApiToken(
        id=uuid.uuid4(),
        org_id=account.org_id,
        workspace_id=account.workspace_id,
        service_account_id=account.user_id,
        name=cleaned,
        role=wanted.value,
        prefix=made.prefix,
        token_hash=made.token_hash,
        expires_at=func.now() + life,
        created_by=actor.user_id,
    )
    session.add(token)
    await session.flush()
    await session.refresh(token)
    await audit.record(
        session,
        actor,
        "api_token.created",
        "api_token",
        token.id,
        workspace_id=scope.workspace_id,
        details={
            "account": account.name,
            "account_id": str(account.user_id),
            "name": cleaned,
            "role": wanted.value,
            "prefix": made.prefix,
            "expires_at": token.expires_at.isoformat(),
        },
    )
    return Issued(row=token, token=made.token)


async def revoke_token(session: AsyncSession, scope: Scope, actor: audit.Actor, token_id: uuid.UUID) -> None:
    """Revoke the token now; revoking a revoked one changes nothing and writes no event.

    Raises:
        NotFoundError: no such token in the workspace.
    """
    row = (
        await session.execute(
            select(ApiToken, ServiceAccount.name)
            .join(ServiceAccount, ServiceAccount.user_id == ApiToken.service_account_id)
            .where(
                ApiToken.id == token_id,
                ApiToken.org_id == scope.org_id,
                ServiceAccount.workspace_id == scope.workspace_id,
            )
            .with_for_update(of=ApiToken)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError
    token, account_name = row
    if token.revoked_at is not None:
        return
    token.revoked_at = func.now()
    token.revoked_by = actor.user_id
    await session.flush()
    await audit.record(
        session,
        actor,
        "api_token.revoked",
        "api_token",
        token.id,
        workspace_id=scope.workspace_id,
        details={
            "account": account_name,
            "account_id": str(token.service_account_id),
            "name": token.name,
            "prefix": token.prefix,
        },
    )
