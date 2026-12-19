"""Sign-in events in the audit log (spec 055): who signed in and out, whose session was ended
and why, which sign-ins failed, and which requests of a signed-in caller were refused.

An event of something that changed (a session made or ended) is written in the transaction
that changed it, as every other audit event is (spec 014): both commit or neither does. A
failed sign-in and a refusal change nothing, so each is a short transaction of its own; an
error there is not swallowed either, the request answers 500 and the log says why.

The login's transactions carry no tenant context (a request finds its session before any org
is known), and `audit_events` is written under row-level security: `write` names the event's
org for the rest of the transaction first. An event without an org (a failed sign-in, a user
who is no member yet) is recorded in the default org: one install holds one organisation
(spec 014), and its admins are who reads the log.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.auth.deps import client_ip
from tabayyun.auth.store import Revoked
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.headers import loggable_path
from tabayyun.services import rate_limits
from tabayyun.services.admin import audit

SIGNED_IN = "auth.signed_in"
SIGNED_OUT = "auth.signed_out"
SESSION_REVOKED = "auth.session_revoked"
SIGN_IN_FAILED = "auth.sign_in_failed"
REFUSED = "auth.refused"

# Why a session was ended (`details.reason` of `auth.session_revoked`).
REASON_DEVICE = "device"  # the user signed one of their browsers out
REASON_OTHERS = "others"  # the user signed every other browser out
REASON_REPLACED = "replaced"  # a new sign-in in the same browser
REASON_BACKCHANNEL = "backchannel"  # the identity provider's back-channel logout
REASON_USER_DISABLED = "user_disabled"  # the account was disabled
REASON_MEMBER_REMOVED = "member_removed"  # an admin removed the member from the org

SET_ORG_SQL = text("SELECT set_config('app.org_id', :org, true)")
ROUTE_MAX = 200


def who(request: Request, user_id: uuid.UUID | None, org_id: uuid.UUID | None) -> audit.Actor | audit.Nobody:
    """The actor of an event of this request: the user when there is one, in their org or,
    without one, the default org; with the address and the agent the request came from."""
    org = org_id or DEFAULT_ORG_ID
    address, agent = client_ip(request), request.headers.get("user-agent")
    if user_id is None:
        return audit.Nobody(org_id=org, ip_address=address, user_agent=agent)
    return audit.Actor(user_id=user_id, org_id=org, ip_address=address, user_agent=agent)


async def write(
    db: AsyncSession,
    actor: audit.Actor | audit.Nobody,
    action: str,
    target_type: str,
    target_id: uuid.UUID | str,
    details: dict[str, Any],
) -> None:
    """Add one event to `db`'s transaction, which has no tenant context of its own.

    The event is flushed before this returns: the next one of the same transaction may name
    another org.
    """
    await db.execute(SET_ORG_SQL, {"org": str(actor.org_id)})
    await audit.record(db, actor, action, target_type, target_id, details=details)
    await db.flush()


async def sessions_revoked(
    db: AsyncSession, request: Request, by: uuid.UUID | None, revoked: Iterable[Revoked], reason: str
) -> None:
    """One `auth.session_revoked` per user and org whose sessions `revoked` names: who ended
    them (`by`; None is the identity provider or the system), why, and how many."""
    counts = Counter((row.user_id, row.org_id) for row in revoked)
    for (user_id, org_id), count in counts.items():
        await write(
            db,
            who(request, by, org_id),
            SESSION_REVOKED,
            "user",
            user_id,
            {"reason": reason, "count": count},
        )


async def sign_in_failed(
    factory: async_sessionmaker[AsyncSession],
    request: Request,
    reason: str,
    *,
    method: str | None = None,
    user_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
) -> None:
    """Record a sign-in that did not end in a session: the reason and where it came from. No
    actor: nobody was signed in. `user_id` names the account when the failure is about one
    (a disabled user)."""
    details: dict[str, Any] = {"reason": reason}
    if method is not None:
        details["method"] = method
    async with factory() as db, db.begin():
        await write(
            db,
            who(request, None, org_id),
            SIGN_IN_FAILED,
            "user" if user_id is not None else "sign_in",
            user_id if user_id is not None else (method or "unknown"),
            details,
        )


def _route_of(request: Request) -> str:
    """The route's template (`/api/series/{series_id}`), so that the ids of a path do not
    make every request a route of its own; the path as it may be logged when none matched."""
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    return str(template if isinstance(template, str) else loggable_path(request.url.path))[:ROUTE_MAX]


async def refused(
    factory: async_sessionmaker[AsyncSession],
    request: Request,
    user_id: uuid.UUID,
    org_id: uuid.UUID | None,
    *,
    reason: str,
    required: str | None,
    now: datetime,
) -> bool:
    """Record a 403 for a signed-in caller, at most once per user, route, method and minute.

    The limit is a row of `rate_limits` (spec 015), counted in the transaction that writes
    the event: of any number of requests refused at once, on any number of api replicas,
    exactly one writes, and a write that fails does not use the window up. Returns whether
    this one did.
    """
    route, method = _route_of(request), request.method
    key = hashlib.sha256(f"{user_id}\n{method}\n{route}".encode()).hexdigest()
    details: dict[str, Any] = {"route": route, "method": method, "reason": reason}
    if required is not None:
        details["required"] = required
    # One transaction for the count and the event: an event that cannot be written takes its
    # count back, so the next refusal of the window writes it.
    async with factory() as db, db.begin():
        if not await rate_limits.first_in_window(db, rate_limits.AUDIT_REFUSED, key, now):
            return False
        await write(db, who(request, user_id, org_id), REFUSED, "route", route, details)
    return True
