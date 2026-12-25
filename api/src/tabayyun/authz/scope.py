"""Who acts and where (spec 007): kept free of imports so services can take a `Scope`."""

from __future__ import annotations

import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class TokenGrant:
    """What an API token allows its request (spec 087): one workspace, and there at most
    `role` (`viewer` or `editor`), whatever the service account's own role is."""

    token_id: uuid.UUID
    workspace_id: uuid.UUID
    role: str


@dataclass(frozen=True)
class Principal:
    """The user a request or a job acts for, in the org it acts in. `grant` is set when the
    request came with an API token: the user is then a service account, and `authorize()`
    allows it only what the grant allows too."""

    user_id: uuid.UUID
    org_id: uuid.UUID
    grant: TokenGrant | None = None


@dataclass(frozen=True)
class Scope:
    """The org and workspace a service call reads and writes; authorized by the caller."""

    org_id: uuid.UUID
    workspace_id: uuid.UUID
