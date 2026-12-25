"""Request dependencies of the login (spec 013): the current session and the passkey gate;
and of API tokens (spec 087): the token a request came with.

The session is looked up once per request, in its own short transaction on the app login
without a tenant context, and kept on `request.state`; so is a token. A request with
`Authorization: Bearer` is a token request and nothing else: its cookie is never read, and
what needs a session (a person) refuses it.
"""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import structlog
from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.auth import api_tokens, store
from tabayyun.auth.api_tokens import TokenAuth
from tabayyun.auth.store import CurrentSession
from tabayyun.auth.tokens import token_hash
from tabayyun.services import rate_limits
from tabayyun.services.admin import audit
from tabayyun.settings import Settings

log = structlog.get_logger()

SESSION_COOKIE = "__Host-tby_session"
LOGIN_COOKIE = "__Host-tby_login"
_STATE_KEY = "tabayyun_auth_session"
_CALLER_KEY = "tabayyun_caller"
_BEARER_STATE = "tabayyun_api_token"
BEARER_BUCKET = "auth.token"


class Forbidden(HTTPException):
    """A 403 for a caller who is signed in: `detail` is what the client reads, `required` is
    what the route asked for (a role, a recent passkey) and goes to the audit event
    `auth.refused` (spec 055), never to the client."""

    def __init__(self, detail: str, *, required: str | None = None) -> None:
        super().__init__(status_code=403, detail=detail)
        self.required = required


def remember_caller(request: Request, user_id: uuid.UUID, org_id: uuid.UUID | None) -> None:
    """Note who the request acts for, for the audit event of a refusal. The dependencies that
    authorize call it with the principal they were given, which under test is not always the
    session's."""
    setattr(request.state, _CALLER_KEY, (user_id, org_id))


async def caller_of(request: Request) -> tuple[uuid.UUID, uuid.UUID | None] | None:
    """The user the request acts for and their org: the one `remember_caller` noted, else the
    live session's; None for a request of nobody."""
    noted: tuple[uuid.UUID, uuid.UUID | None] | None = getattr(request.state, _CALLER_KEY, None)
    if noted is not None:
        return noted
    session = await current_session(request)
    return None if session is None else (session.user_id, session.org_id)


def is_token_request(request: Request) -> bool:
    """Whether the request carries `Authorization: Bearer`, whatever follows it."""
    return api_tokens.bearer_value(request.headers.get("authorization")) is not None


def invalid_token() -> HTTPException:
    """The one answer to a token that cannot be used, whatever the reason (spec 087)."""
    return HTTPException(status_code=401, detail="invalid_token", headers={"WWW-Authenticate": "Bearer"})


def token_not_allowed() -> Forbidden:
    """The 403 of a valid token on something only a signed-in person may do."""
    return Forbidden("token_not_allowed", required="a signed-in person")


async def current_token(request: Request) -> TokenAuth | None:
    """The API token the request came with: None without `Authorization: Bearer`, else the
    token's grant, or 401 `invalid_token`.

    The answer is the same for a malformed, an unknown, an expired and a revoked token and
    for one of a disabled or deleted account; the log line says which. Failures count per
    client address (`auth.token`, spec 087): an address over the limit is answered 429
    whatever it presents, until its window ends.
    """
    presented = api_tokens.bearer_value(request.headers.get("authorization"))
    if presented is None:
        return None
    if hasattr(request.state, _BEARER_STATE):
        cached: TokenAuth = getattr(request.state, _BEARER_STATE)
        return cached
    settings = settings_of(request)
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    rule = rate_limits.RULES[BEARER_BUCKET]
    address = client_ip(request) or "unknown"
    clock: Callable[[], datetime] = getattr(request.app.state, "clock", rate_limits.utc_now)
    now = clock()
    async with factory_of(request)() as db, db.begin():
        outcome = await api_tokens.authenticate(db, secret, presented)
        blocked = settings.rate_limits and await rate_limits.is_over(db, rule, address, now)
    found = outcome.auth
    if found is None and settings.rate_limits:
        # `hit` lets a request through when it cannot count: a refusal already read stays.
        counted = await rate_limits.hit(factory_of(request), rule, address, now)
        blocked = blocked or not counted.allowed
    if blocked:
        # Imported here: `limits` reads this module and `authz`.
        from tabayyun.limits import RateLimitedError

        raise RateLimitedError(rule.bucket, rate_limits.seconds_left(now, rule.window), html=False)
    if found is None:
        token_id = None if outcome.token_id is None else str(outcome.token_id)
        log.info("auth.rejected", reason=f"token_{outcome.reason}", token_id=token_id)
        raise invalid_token()
    setattr(request.state, _BEARER_STATE, found)
    remember_caller(request, found.user_id, found.org_id)
    audit.acting_token.set(found.token_id)
    # On every later line of the request, the access line among them (spec 055, spec 087).
    structlog.contextvars.bind_contextvars(user_id=str(found.user_id), token_id=str(found.token_id))
    return found


def client_ip(request: Request) -> str | None:
    """The client's IP from `X-Real-IP`, which the edge sets (Caddyfile), else the peer.

    It keys per-IP rate limits (spec 015), so the api must sit behind that edge in production.
    """
    for candidate in (request.headers.get("x-real-ip"), request.client.host if request.client else None):
        if candidate:
            try:
                return str(ipaddress.ip_address(candidate.strip()))
            except ValueError:
                continue
    return None


def settings_of(request: Request) -> Settings:
    """The app's settings."""
    settings: Settings = request.app.state.settings
    return settings


def factory_of(request: Request) -> async_sessionmaker[AsyncSession]:
    """The app's session factory, without a tenant context."""
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    return factory


def session_secret(settings: Settings) -> str:
    """The HMAC key of session and flow tokens; oidc mode refuses to start without one."""
    if settings.session_secret is None:
        raise RuntimeError("TABAYYUN_SESSION_SECRET is required with TABAYYUN_AUTH_MODE=oidc")
    return settings.session_secret.get_secret_value()


async def current_session(request: Request) -> CurrentSession | None:
    """The request's live session, or None. A disabled user's sessions are all revoked. A
    token request has none: its cookie is not looked at (spec 087)."""
    if is_token_request(request):
        return None
    if hasattr(request.state, _STATE_KEY):
        cached: CurrentSession | None = getattr(request.state, _STATE_KEY)
        return cached
    settings = settings_of(request)
    token = request.cookies.get(SESSION_COOKIE)
    found: CurrentSession | None = None
    if token and settings.resolved_auth_mode == "oidc":
        async with factory_of(request)() as db, db.begin():
            found = await store.find_session(
                db, token_hash(session_secret(settings), token), idle=settings.session_idle
            )
            if found is not None and found.user_disabled:
                # Imported here: the events module reads this one's `client_ip`.
                from tabayyun.auth import events

                revoked = await store.revoke_user_sessions(db, found.user_id)
                await events.sessions_revoked(db, request, None, revoked, events.REASON_USER_DISABLED)
                log.info(
                    "auth.session_revoked",
                    user_id=str(found.user_id),
                    reason="user_disabled",
                    count=len(revoked),
                )
                found = None
    setattr(request.state, _STATE_KEY, found)
    if found is not None:
        # On every later line of the request, the access line among them (spec 055).
        structlog.contextvars.bind_contextvars(user_id=str(found.user_id))
    return found


async def require_session(request: Request) -> CurrentSession:
    """The live session; 401 `not_authenticated` without one. A token request has none and
    never will: 401 `invalid_token` for a token that cannot be used, else 403
    `token_not_allowed`."""
    if await current_token(request) is not None:
        raise token_not_allowed()
    found = await current_session(request)
    if found is None:
        raise HTTPException(status_code=401, detail="not_authenticated")
    return found


def passkey_is_fresh(settings: Settings, session: CurrentSession | None) -> bool:
    """Whether the session signed in with a passkey within PASSKEY_FRESH (always in dev mode)."""
    if settings.resolved_auth_mode == "dev":
        return True
    if session is None or session.sign_in_method != "passkey":
        return False
    return datetime.now(UTC) - session.created_at < settings.passkey_fresh


async def require_recent_passkey(request: Request) -> None:
    """Admin gate for spec 014: 403 `second-factor-required` unless the session signed in with
    a passkey less than PASSKEY_FRESH ago (Arqam spec 012). Passes in dev mode, but never for
    a token (spec 087): what asks for a fresh passkey asks for a person."""
    if await current_token(request) is not None:
        raise token_not_allowed()
    settings = settings_of(request)
    if settings.resolved_auth_mode == "dev":
        return
    session = await require_session(request)
    if not passkey_is_fresh(settings, session):
        raise Forbidden("second-factor-required", required="passkey sign-in within the freshness window")
