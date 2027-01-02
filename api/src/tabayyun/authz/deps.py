"""FastAPI dependencies: who the request acts for, its tenant session, and its scope.

With the OIDC login (spec 013) the principal is the session's user in the org it signed in to;
in `dev` mode every request acts as the bootstrap user, owner of the default org. The workspace
is the one the client names in `X-Tabayyun-Workspace` (spec 014), else a visible default. Tests
override `get_principal` and `get_workspace_id`.

A request with an API token (spec 087, ADR-0034) acts as the token's service account in the
token's workspace, in every auth mode, and reaches only the routes authorised through
`require()` with an action a token may perform. That is decided twice: `token_gate`, a
dependency of the whole app, refuses a token on every route that has no such `require()`
among its dependencies, so a route added without one is closed to tokens by default; and
`require()` itself refuses a token it is not open to.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import (
    Forbidden,
    current_token,
    remember_caller,
    require_session,
    settings_of,
    token_not_allowed,
)
from tabayyun.authz.policy import ForbiddenError, NotVisibleError, authorize, visible_workspaces
from tabayyun.authz.roles import REQUIRED, TOKEN_ACTIONS, Action
from tabayyun.authz.scope import Principal, Scope, TokenGrant
from tabayyun.db import open_session
from tabayyun.db.models import BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, Workspace
from tabayyun.licence import enforce as licence_enforce

BOOTSTRAP_PRINCIPAL = Principal(user_id=BOOTSTRAP_USER_ID, org_id=DEFAULT_ORG_ID)
WORKSPACE_HEADER = "X-Tabayyun-Workspace"
# Set on the dependency `require()` returns: whether a token may pass it.
OPEN_TO_TOKENS = "tabayyun_open_to_tokens"


async def get_principal(request: Request) -> Principal:
    """The user the request acts for: 401 without a live session, 403 `no_access` for a session
    without an org; the bootstrap user in dev mode. With an API token, in every mode: the
    token's service account with the token's grant (401 `invalid_token` otherwise)."""
    token = await current_token(request)
    if token is not None:
        grant = TokenGrant(token_id=token.token_id, workspace_id=token.workspace_id, role=token.role)
        return Principal(user_id=token.user_id, org_id=token.org_id, grant=grant)
    if settings_of(request).resolved_auth_mode == "dev":
        return BOOTSTRAP_PRINCIPAL
    session = await require_session(request)
    if session.org_id is None:
        raise Forbidden("no_access", required="org member")
    return Principal(user_id=session.user_id, org_id=session.org_id)


async def get_session(
    request: Request, principal: Annotated[Principal, Depends(get_principal)]
) -> AsyncIterator[AsyncSession]:
    """One transaction per request in the principal's org, committed on success."""
    async for session in open_session(request, principal.org_id):
        yield session


async def get_workspace_id(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    principal: Annotated[Principal, Depends(get_principal)],
) -> uuid.UUID:
    """The workspace the request acts in: the `X-Tabayyun-Workspace` header (400
    `invalid_workspace` when malformed), else the default workspace when visible, else the
    oldest visible one. Visibility of a named workspace is `require()`'s job (404). A token's
    workspace is its grant's; a header naming another is 404 here already."""
    named = request.headers.get(WORKSPACE_HEADER)
    wanted: uuid.UUID | None = None
    if named is not None:
        try:
            wanted = uuid.UUID(named.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid_workspace") from exc
    if principal.grant is not None:
        if wanted is not None and wanted != principal.grant.workspace_id:
            raise HTTPException(status_code=404, detail="not found")
        return principal.grant.workspace_id
    if wanted is not None:
        return wanted
    fallback = await session.scalar(
        select(Workspace.id)
        .where(Workspace.id.in_(visible_workspaces(principal)))
        .order_by(
            case((Workspace.id == DEFAULT_WORKSPACE_ID, 0), else_=1), Workspace.created_at, Workspace.id
        )
        .limit(1)
    )
    # Nothing visible: the default id, which `require()` then answers with 404 as before.
    return fallback or DEFAULT_WORKSPACE_ID


def forbidden(action: Action) -> Forbidden:
    """The 403 of a role too low for `action`; the audit event names the role it needs."""
    return Forbidden(f"not allowed to {action.value}", required=f"workspace {REQUIRED[action].value}")


def require(action: Action, *, tokens: bool = True) -> Callable[..., Awaitable[Scope]]:
    """Dependency that authorizes `action` in the request's workspace and returns its scope.

    A request with an API token passes only when `action` is one a token may perform
    (`TOKEN_ACTIONS`) and the route did not close itself with `tokens=False` (something of a
    person, or something that reaches outside the workspace's data): 403 `token_not_allowed`
    otherwise.
    """
    open_to_tokens = tokens and action in TOKEN_ACTIONS

    async def dependency(
        request: Request,
        session: Annotated[AsyncSession, Depends(get_session)],
        principal: Annotated[Principal, Depends(get_principal)],
        workspace_id: Annotated[uuid.UUID, Depends(get_workspace_id)],
    ) -> Scope:
        """404 without any role in the workspace, 403 with a role too low for the action."""
        remember_caller(request, principal.user_id, principal.org_id)
        if principal.grant is not None and not open_to_tokens:
            raise token_not_allowed()
        try:
            await authorize(session, principal, action, workspace_id)
        except NotVisibleError as exc:
            raise HTTPException(status_code=404, detail="not found") from exc
        except ForbiddenError as exc:
            raise forbidden(action) from exc
        return Scope(org_id=principal.org_id, workspace_id=workspace_id)

    setattr(dependency, OPEN_TO_TOKENS, open_to_tokens)
    return dependency


def _opens_to_tokens(dependant: Any) -> bool:
    """Whether a route's dependency tree holds a `require()` that a token may pass."""
    return any(
        getattr(sub.call, OPEN_TO_TOKENS, False) is True or _opens_to_tokens(sub)
        for sub in dependant.dependencies
    )


def route_open_to_tokens(route: Any) -> bool:
    """Whether `route` (as the router matched it) is authorised through a `require()` a token
    may pass. Anything else is not: no route, a route of another kind, a route whose caller
    is established by something else."""
    dependant = getattr(route, "dependant", None)
    return dependant is not None and _opens_to_tokens(dependant)


async def token_gate(request: Request) -> None:
    """The dependency of the whole app (spec 087, behaviour 5), run before any other of a
    route: a request without `Authorization: Bearer` passes untouched; one with it must
    carry a usable token (401 `invalid_token`, 429 over the failure limit) and must be for a
    route that is open to tokens (403 `token_not_allowed`).

    The default is refusal: a route is open only through `require()`, never by being left
    off a list.
    """
    if await current_token(request) is None:
        return
    if not route_open_to_tokens(request.scope.get("route")):
        raise token_not_allowed()
    # API tokens are a feature a licence can gate (spec 095): with licensing on and the
    # feature not part of the licence, a valid token on an open route is refused too
    # (403 `licence_required`). Off, this asks nothing.
    licence_enforce.require_feature(licence_enforce.status_of(request), "api_tokens")


ReadScope = Annotated[Scope, Depends(require(Action.READ))]
WriteScope = Annotated[Scope, Depends(require(Action.WRITE))]
ManageScope = Annotated[Scope, Depends(require(Action.MANAGE))]
# Read and write by a person only (spec 087): for what is a person's own (saved filters), a
# person's decision (approving a correction) or reaches outside the workspace's data (a
# source's connection, publishing to a target).
PersonReadScope = Annotated[Scope, Depends(require(Action.READ, tokens=False))]
PersonWriteScope = Annotated[Scope, Depends(require(Action.WRITE, tokens=False))]
