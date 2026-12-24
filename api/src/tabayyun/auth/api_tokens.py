"""API tokens (spec 087, ADR-0034): their shape, their stored hash and the lookup.

A token is `tby_<prefix>_<secret>`: 8 and 43 characters of the URL-safe base64 alphabet. The
43 are 32 random bytes; the 8 are their first characters, stored in the clear so that an
admin can tell tokens apart. The table holds only HMAC-SHA256 of the whole token under the
session secret, as for sessions and share links (`auth/tokens.py`).

Nothing here logs, and nothing returns a token except `new_api_token` to the one response
that shows it.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.tokens import new_token, token_hash

SCHEME = "bearer"
LABEL = "tby"
PREFIX_CHARS = 8
SECRET_CHARS = 43
_TOKEN = re.compile(rf"{LABEL}_([A-Za-z0-9_-]{{{PREFIX_CHARS}}})_([A-Za-z0-9_-]{{{SECRET_CHARS}}})")
# What is hashed when no session secret is set (dev mode without one): no token can have
# been issued then, and the lookup still runs, so the answer takes the path of every other.
_NO_SECRET = ""

LOOKUP_SQL = text(
    "SELECT token_id, org_id, workspace_id, user_id, role, expired, revoked, disabled "
    "FROM tabayyun_api_token(:hash)"
)
SET_ORG_SQL = text("SELECT set_config('app.org_id', :org, true)")
# `last_used_at` is written at most once in five minutes per token (spec 087, behaviour 7).
TOUCH_SQL = text(
    "UPDATE api_tokens SET last_used_at = now() "
    "WHERE id = :id AND (last_used_at IS NULL OR last_used_at < now() - interval '5 minutes')"
)


@dataclass(frozen=True)
class NewToken:
    """A token just made: shown once (`token`), stored as `token_hash` beside `prefix`."""

    token: str
    prefix: str
    token_hash: bytes


@dataclass(frozen=True)
class TokenAuth:
    """What a valid token says about its request: the token, the service account's user, and
    the one org and workspace it acts in with at most `role`."""

    token_id: uuid.UUID
    user_id: uuid.UUID
    org_id: uuid.UUID
    workspace_id: uuid.UUID
    role: str


@dataclass(frozen=True)
class Outcome:
    """The result of presenting a token: its grant, or why it was refused (for the log, never
    for the client) and, when a row was found, which token it was."""

    auth: TokenAuth | None
    reason: str | None = None
    token_id: uuid.UUID | None = None


def new_api_token(secret: str) -> NewToken:
    """A new token and what the table stores of it."""
    random = new_token()
    prefix = random[:PREFIX_CHARS]
    token = f"{LABEL}_{prefix}_{random}"
    return NewToken(token=token, prefix=prefix, token_hash=api_token_hash(secret, token))


def well_formed(token: str) -> bool:
    """Whether `token` has the shape of an API token, its prefix being the start of its
    secret part."""
    match = _TOKEN.fullmatch(token)
    return match is not None and match.group(2).startswith(match.group(1))


def api_token_hash(secret: str, token: str) -> bytes:
    """What the table stores of a token: its HMAC-SHA256 under the session secret."""
    return token_hash(secret, token)


def bearer_value(header: str | None) -> str | None:
    """What follows `Bearer` in an `Authorization` header: None when the header is absent or
    of another scheme, and an empty string for `Bearer` alone. A request for which this is
    not None is a token request and nothing else."""
    if header is None:
        return None
    scheme, _, rest = header.strip().partition(" ")
    if scheme.lower() != SCHEME:
        return None
    return rest.strip()


def _refusal(secret: str | None, presented: str, row: Any) -> str | None:
    """Why the presented value is refused, or None when it may be used."""
    if not secret:
        return "no_secret"
    if not well_formed(presented):
        return "malformed"
    if row is None:
        return "unknown"
    for flag in ("revoked", "expired", "disabled"):
        if getattr(row, flag):
            return flag
    return None


async def authenticate(db: AsyncSession, secret: str | None, presented: str) -> Outcome:
    """The grant of the token `presented`, or why there is none; `db` is a transaction
    without a tenant context.

    Every presented value takes the same steps: it is hashed and looked up, and only then
    are its shape and the row's flags read, so that a malformed, an unknown, an expired and
    a revoked token and one of a disabled account differ in neither answer nor work done. A
    token that passes has its `last_used_at` written, at most once in five minutes.
    """
    hashed = api_token_hash(secret or _NO_SECRET, presented)
    row = (await db.execute(LOOKUP_SQL, {"hash": hashed})).first()
    reason = _refusal(secret, presented, row)
    if reason is not None or row is None:
        return Outcome(auth=None, reason=reason, token_id=None if row is None else row.token_id)
    # `api_tokens` is under row-level security: the write names the token's org first.
    await db.execute(SET_ORG_SQL, {"org": str(row.org_id)})
    await db.execute(TOUCH_SQL, {"id": row.token_id})
    return Outcome(
        auth=TokenAuth(
            token_id=row.token_id,
            user_id=row.user_id,
            org_id=row.org_id,
            workspace_id=row.workspace_id,
            role=row.role,
        )
    )
