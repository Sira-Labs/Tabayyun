"""Service accounts and API tokens of a workspace (spec 087, ADR-0034).

Every route needs the workspace's `admin` role, held by a person: a token never manages
accounts or tokens, whatever its role (403 `token_not_allowed`). A change also needs what
the admin API's changes need (spec 014): a passkey sign-in younger than
`TABAYYUN_PASSKEY_FRESH` (403 `second-factor-required`), checked before the role; and it
counts against the admin API's write limit (spec 015).

A token is in exactly one answer: the 201 of the route that issues it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth import client_ip, require_recent_passkey
from tabayyun.auth.deps import settings_of
from tabayyun.authz import ManageScope, Principal, get_principal, get_session
from tabayyun.db.models import ApiToken
from tabayyun.limits import UNSAFE_METHODS, limit
from tabayyun.services import api_tokens as service
from tabayyun.services.admin import audit
from tabayyun.services.admin.errors import NotFoundError
from tabayyun.settings import Settings

router = APIRouter(prefix="/api", tags=["service-accounts"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]
# A change: the passkey gate first, as in the admin API, then the write limit.
CHANGE = [Depends(require_recent_passkey), Depends(limit("admin.write", "user", methods=UNSAFE_METHODS))]
# Longer than any name the service accepts, so that it answers `invalid_name` itself.
NAME_MAX = 500


class AccountIn(BaseModel):
    """A new service account."""

    name: str = Field(max_length=NAME_MAX)
    role: str = Field(max_length=20)


class AccountPatch(BaseModel):
    """What to change of an account; a field left out stays."""

    name: str | None = Field(default=None, max_length=NAME_MAX)
    role: str | None = Field(default=None, max_length=20)
    disabled: bool | None = None


class AccountOut(BaseModel):
    """A service account; `tokens` counts those that can be used now."""

    id: str
    name: str
    role: str
    disabled: bool
    created_at: datetime
    tokens: int

    @classmethod
    def of(cls, account: service.Account) -> AccountOut:
        row = account.row
        return cls(
            id=str(row.user_id),
            name=row.name,
            role=account.role.value,
            disabled=row.disabled_at is not None,
            created_at=row.created_at,
            tokens=account.active_tokens,
        )


class AccountList(BaseModel):
    items: list[AccountOut]


class TokenIn(BaseModel):
    """A new token; the role defaults to the account's, the life to the install's default."""

    name: str = Field(max_length=NAME_MAX)
    role: str | None = Field(default=None, max_length=20)
    expires_in_days: int | None = None


class TokenOut(BaseModel):
    """A token as it is listed: never the token, only the prefix of its secret part."""

    id: str
    name: str
    role: str
    prefix: str
    expires_at: datetime
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    state: service.TokenState

    @classmethod
    def fields(cls, token: ApiToken, now: datetime) -> dict[str, Any]:
        return {
            "id": str(token.id),
            "name": token.name,
            "role": token.role,
            "prefix": token.prefix,
            "expires_at": token.expires_at,
            "created_at": token.created_at,
            "last_used_at": token.last_used_at,
            "revoked_at": token.revoked_at,
            "state": service.state_of(token, now),
        }


class TokenList(BaseModel):
    items: list[TokenOut]


class TokenIssued(TokenOut):
    """The answer that issues a token: the only one that holds it."""

    token: str


def token_policy(settings: Settings) -> service.TokenPolicy:
    """The settings a token is issued under."""
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    return service.TokenPolicy(
        secret=secret or None,
        default_days=settings.api_token_default_days,
        max_days=settings.api_token_max_days,
    )


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _id(value: str) -> uuid.UUID:
    """A malformed id is simply not found."""
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise NotFoundError from exc


@router.get("/service-accounts", response_model=AccountList)
async def list_accounts(session: SessionDep, scope: ManageScope) -> AccountList:
    """The workspace's service accounts by name (workspace admins)."""
    return AccountList(items=[AccountOut.of(a) for a in await service.list_accounts(session, scope)])


@router.post("/service-accounts", status_code=201, response_model=AccountOut, dependencies=CHANGE)
async def create_account(
    body: AccountIn, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> AccountOut:
    """A new service account with a role in the workspace, `viewer` or `editor`. 422
    `invalid_name`, `invalid_role`, `name_taken`, `too_many`."""
    account = await service.create_account(session, scope, _actor(request, principal), body.name, body.role)
    return AccountOut.of(account)


@router.patch("/service-accounts/{account_id}", response_model=AccountOut, dependencies=CHANGE)
async def patch_account(
    account_id: str,
    body: AccountPatch,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> AccountOut:
    """Rename the account, change its role, disable or enable it. A lower role and a
    disabled account take effect on the next request of every token."""
    account = await service.update_account(
        session,
        scope,
        _actor(request, principal),
        _id(account_id),
        name=body.name,
        role=body.role,
        disabled=body.disabled,
    )
    return AccountOut.of(account)


@router.delete("/service-accounts/{account_id}", status_code=204, dependencies=CHANGE)
async def delete_account(
    account_id: str, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> Response:
    """Delete the account; its tokens go with it, and what it created stays."""
    await service.delete_account(session, scope, _actor(request, principal), _id(account_id))
    return Response(status_code=204)


@router.get("/service-accounts/{account_id}/tokens", response_model=TokenList)
async def list_tokens(account_id: str, session: SessionDep, scope: ManageScope) -> TokenList:
    """The account's tokens, newest first, without any secret."""
    now = datetime.now(UTC)
    rows = await service.list_tokens(session, scope, _id(account_id))
    return TokenList(items=[TokenOut(**TokenOut.fields(t, now)) for t in rows])


@router.post(
    "/service-accounts/{account_id}/tokens", status_code=201, response_model=TokenIssued, dependencies=CHANGE
)
async def create_token(
    account_id: str,
    body: TokenIn,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> TokenIssued:
    """Issue a token; the answer holds it, and nothing holds it afterwards. 422
    `invalid_name`, `invalid_role`, `role_above_account`, `invalid_expiry`,
    `account_disabled`, `too_many`; 409 `tokens_unavailable` without a session secret."""
    issued = await service.create_token(
        session,
        scope,
        _actor(request, principal),
        _id(account_id),
        token_policy(settings_of(request)),
        name=body.name,
        role=body.role,
        expires_in_days=body.expires_in_days,
    )
    return TokenIssued(**TokenOut.fields(issued.row, datetime.now(UTC)), token=issued.token)


@router.delete("/api-tokens/{token_id}", status_code=204, dependencies=CHANGE)
async def revoke_token(
    token_id: str, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> Response:
    """Revoke the token: its next request is refused."""
    await service.revoke_token(session, scope, _actor(request, principal), _id(token_id))
    return Response(status_code=204)
