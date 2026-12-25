"""Authorization (spec 007, ADR-0007): roles, `authorize()`, `visible_workspaces()` and the
request dependencies that give every route a tenant session and an authorized scope."""

from tabayyun.authz.deps import (
    BOOTSTRAP_PRINCIPAL,
    WORKSPACE_HEADER,
    ManageScope,
    PersonReadScope,
    PersonWriteScope,
    ReadScope,
    WriteScope,
    get_principal,
    get_session,
    get_workspace_id,
    require,
    route_open_to_tokens,
    token_gate,
)
from tabayyun.authz.policy import (
    ForbiddenError,
    NotVisibleError,
    authorize,
    visible_workspaces,
    workspace_role,
    workspace_roles,
)
from tabayyun.authz.roles import Action, OrgRole, WorkspaceRole, allows, effective_role
from tabayyun.authz.scope import Principal, Scope, TokenGrant

__all__ = [
    "BOOTSTRAP_PRINCIPAL",
    "WORKSPACE_HEADER",
    "Action",
    "ForbiddenError",
    "ManageScope",
    "NotVisibleError",
    "OrgRole",
    "PersonReadScope",
    "PersonWriteScope",
    "Principal",
    "ReadScope",
    "Scope",
    "TokenGrant",
    "WorkspaceRole",
    "WriteScope",
    "allows",
    "authorize",
    "effective_role",
    "get_principal",
    "get_session",
    "get_workspace_id",
    "require",
    "route_open_to_tokens",
    "token_gate",
    "visible_workspaces",
    "workspace_role",
    "workspace_roles",
]
