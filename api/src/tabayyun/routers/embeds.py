"""Embedded charts (spec 088, ADR-0035): the frame, and the keys a workspace admin manages.

- `GET /api/embed/frame?token=<jwt>`: one series chart as a page without script, for an
  iframe on a customer's page. The reader is no principal: the route depends on no session,
  reads nothing of the request but `token`, and answers every refusal with the same 404 page.
  Which page may frame the answer is the key's `frame-ancestors`.
- `/api/embed-keys`: the keys, for the workspace's `admin` role, held by a person. A change
  needs what the admin API's changes need (spec 014): a fresh passkey, checked before the
  role, and it counts against the admin API's write limit.

A key's secret is in exactly one answer: the 201 of the route that creates it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth import client_ip, require_recent_passkey
from tabayyun.auth.deps import factory_of, settings_of
from tabayyun.authz import ManageScope, Principal, get_principal, get_session
from tabayyun.db import for_org
from tabayyun.db.models import EmbedKey
from tabayyun.headers import embed_csp
from tabayyun.licence import enforce as licence_enforce
from tabayyun.limits import UNSAFE_METHODS, limit
from tabayyun.routers.windows import overlays_for
from tabayyun.services import corrections, embed_chart, layers, rate_limits, series_chart
from tabayyun.services import embeds as service
from tabayyun.services import findings as findings_service
from tabayyun.services import series as series_service
from tabayyun.services.admin import audit
from tabayyun.services.admin.errors import NotFoundError
from tabayyun.services.cache import CacheError
from tabayyun.services.timeconv import datetime_to_ns, ns_to_datetime, ns_to_datetime_ceil

log = structlog.get_logger()

# The frame is outside the signed-in routers: it has no caller.
frame_router = APIRouter(tags=["embeds"])
router = APIRouter(prefix="/api", tags=["embeds"])

# The chart's width in buckets of the core's min/max reducer (at most 1500, spec 088).
BUCKETS = 800
# The statuses whose findings a frame marks.
OPEN_STATUSES = ("open",)

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]
# A change: the passkey gate first, as in the admin API, then the write limit.
CHANGE = [Depends(require_recent_passkey), Depends(limit("admin.write", "user", methods=UNSAFE_METHODS))]
# Longer than any value the service accepts, so that it answers with its own codes.
NAME_MAX = 500
ORIGIN_FIELD_MAX = 500
ORIGINS_FIELD_MAX = 50


# The frame


def _answer(
    status: int, body: str, origins: list[str] | None, retry_after: int | None = None
) -> HTMLResponse:
    """An answer of the frame route with the headers every one of them has; the middleware
    adds the rest (`headers.EMBED_HEADERS`) and never `X-Frame-Options`."""
    headers = {"Content-Security-Policy": embed_csp(service.frame_ancestors(origins))}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTMLResponse(body, status_code=status, headers=headers)


def _clock(request: Request) -> Callable[[], datetime]:
    clock: Callable[[], datetime] = getattr(request.app.state, "clock", rate_limits.utc_now)
    return clock


def _now() -> datetime:
    """The instant a token's times and a relative window are read against."""
    return datetime.now(UTC)


async def _over(request: Request, bucket: str, key: str) -> int | None:
    """Count one request in `bucket`; the seconds to wait when it is over the limit."""
    if not settings_of(request).rate_limits:
        return None
    decision = await rate_limits.hit(factory_of(request), rate_limits.RULES[bucket], key, _clock(request)())
    return None if decision.allowed else decision.retry_after


async def _refuse(request: Request, reason: str, key: service.KeyRef | None) -> HTMLResponse:
    """The one refusal (behaviour 2): 404 with the fixed page, whatever was wrong. The log
    names the reason, and the key when a live one was named; its origins may then frame the
    page (behaviour 3). Refusals count per client address."""
    live = key if key is not None and not key.revoked else None
    log.info("embed.refused", reason=reason, key_id=None if live is None else str(live.key_id))
    wait = await _over(request, "embed.refused", client_ip(request) or "unknown")
    if wait is not None:
        return _answer(429, embed_chart.refusal_page(), None, wait)
    return _answer(404, embed_chart.refusal_page(), None if live is None else live.origins)


async def _chart(
    request: Request, session: AsyncSession, key: service.KeyRef, ask: service.Ask
) -> embed_chart.Chart | None:
    """The chart `ask` names, read in the key's org and workspace; None when the series is
    not there.

    Raises:
        series_chart.WindowTooLargeError: the window holds more rows than a chart may read.
        CacheError: the store cannot be read.
    """
    series = await series_service.get_series(session, key.scope, ask.series_id)
    if series is None:
        return None
    window = (ask.from_ns, ask.to_ns)
    # ADR-0010: the read names its layer; `corrected` is the latest approved one.
    ref = layers.parse_layer(layers.LATEST_NAME if ask.layer == "corrected" else None)
    version, _ = await layers.resolve(session, series.id, ref)
    extent = await series_chart.extent(session, series.id)
    series_chart.check_size(extent, *window, settings_of(request).chart_max_rows)
    overlays = await overlays_for(session, series, window, version)
    bands: list[embed_chart.Band] | None = None
    if ask.findings:
        filters = findings_service.FindingFilter(
            series_id=series.id,
            statuses=OPEN_STATUSES,
            since=ns_to_datetime(ask.from_ns),
            until=ns_to_datetime_ceil(ask.to_ns),
        )
        rows, _ = await findings_service.list_findings(
            session, key.scope, filters=filters, limit=embed_chart.BANDS_MAX, cursor=None
        )
        bands = [
            embed_chart.Band(datetime_to_ns(f.window_start), datetime_to_ns(f.window_end), f.check_id)
            for f in rows
        ]
    cache = request.app.state.run_cache
    batch = (
        await series_chart.read_window(cache, series, *window)
        if overlays is None
        else await corrections.read_composed(cache, series, overlays, *window)
    )
    points = await series_chart.chart_points(batch, *window, BUCKETS, series.expected_interval_ns)
    return embed_chart.Chart(
        name=series.name,
        unit=series.unit,
        from_ns=ask.from_ns,
        to_ns=ask.to_ns,
        ts=points.ts,
        values=points.values,
        estimated=[(start, end) for start, end, quality in points.quality if quality == "estimated"],
        bands=bands,
        title=ask.title,
        theme=ask.theme,
    )


@frame_router.get("/api/embed/frame", response_class=HTMLResponse)
async def frame(request: Request) -> HTMLResponse:
    """The chart a signed token names, as a page for an iframe (spec 088).

    In this order: the address's limit; the token's length, shape and header; the key its
    `kid` names, looked up without a tenant context; the signature, also when there is no
    such key; the claims; the key's limit; the series, read in the key's org and workspace.
    Nothing but `token` is read from the request. Every refusal is the same 404 page.
    """
    settings = settings_of(request)
    address = client_ip(request) or "unknown"
    wait = await _over(request, "embed.view", address)
    if wait is not None:
        return _answer(429, embed_chart.refusal_page(), None, wait)
    if not licence_enforce.status_of(request).allows_feature("embeds"):
        # Embeds are not part of the licence (spec 095): the page of every refusal, which
        # says no more to the embedding site than any other. Nothing is looked up.
        log.info("embed.refused", reason="licence", key_id=None)
        return _answer(404, embed_chart.refusal_page(), None)
    given = request.query_params.getlist("token")
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    presented: service.Presented | None = None
    reason: str | None = None
    try:
        # A token given twice is none: which of them would be shown is not for a proxy to decide.
        presented = service.read_token(given[0] if len(given) == 1 else None)
    except service.RefusedError as exc:
        reason = exc.reason
    key: service.KeyRef | None = None
    async with factory_of(request)() as db, db.begin():
        blocked = settings.rate_limits and await rate_limits.is_over(
            db, rate_limits.RULES["embed.refused"], address, _clock(request)()
        )
        if presented is not None:
            key = await service.find_key(db, presented.key_id)
    if blocked:
        # An address over its failure limit is refused whatever it presents.
        rule = rate_limits.RULES["embed.refused"]
        wait = rate_limits.seconds_left(_clock(request)(), rule.window)
        return _answer(429, embed_chart.refusal_page(), None, wait)
    if presented is None:
        return await _refuse(request, reason or "malformed", None)
    # Derived and compared whether or not a key was found: the same steps either way.
    signed = service.signature_ok(secret, None if key is None else key.key_id, presented)
    if key is None:
        return await _refuse(request, "unknown_key", None)
    if key.revoked:
        return await _refuse(request, "revoked", key)
    if not signed:
        return await _refuse(request, "signature", key)
    now = _now()
    try:
        ask = service.read_claims(
            presented.payload, now_s=int(now.timestamp()), max_seconds=settings.embed_max_seconds
        )
    except service.RefusedError as exc:
        return await _refuse(request, exc.reason, key)
    wait = await _over(request, "embed.key", str(key.key_id))
    if wait is not None:
        return _answer(429, embed_chart.refusal_page(), key.origins, wait)
    try:
        async with for_org(factory_of(request), key.org_id)() as session, session.begin():
            chart = await _chart(request, session, key, ask)
            if chart is not None:
                await service.touch(session, key.key_id)
    except series_chart.WindowTooLargeError:
        return await _refuse(request, "window_too_large", key)
    except CacheError as exc:
        # The store's own message goes to the log only: it names hosts and buckets.
        log.warning("embed.cache_read_failed", key_id=str(key.key_id), error=str(exc))
        return _answer(503, embed_chart.refusal_page(), key.origins)
    if chart is None:
        return await _refuse(request, "series", key)
    log.info("embed.viewed", key_id=str(key.key_id), series_id=str(ask.series_id))
    return _answer(200, embed_chart.page(chart), key.origins)


# The keys


class KeyIn(BaseModel):
    """A new embed key."""

    name: str = Field(max_length=NAME_MAX)
    origins: list[Annotated[str, Field(max_length=ORIGIN_FIELD_MAX)]] = Field(max_length=ORIGINS_FIELD_MAX)


class KeyPatch(BaseModel):
    """What to change of a key; a field left out stays."""

    name: str | None = Field(default=None, max_length=NAME_MAX)
    origins: list[Annotated[str, Field(max_length=ORIGIN_FIELD_MAX)]] | None = Field(
        default=None, max_length=ORIGINS_FIELD_MAX
    )


class KeyOut(BaseModel):
    """A key as it is listed: never its secret."""

    id: str
    name: str
    origins: list[str]
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None

    @classmethod
    def fields(cls, key: EmbedKey) -> dict[str, Any]:
        return {
            "id": str(key.id),
            "name": key.name,
            "origins": list(key.origins),
            "created_at": key.created_at,
            "last_used_at": key.last_used_at,
            "revoked_at": key.revoked_at,
        }


class KeyList(BaseModel):
    items: list[KeyOut]


class KeyCreated(KeyOut):
    """The answer that creates a key: the only one that holds its secret."""

    secret: str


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


@router.get("/embed-keys", response_model=KeyList)
async def list_keys(session: SessionDep, scope: ManageScope) -> KeyList:
    """The workspace's embed keys, those that can be used first, then by name."""
    return KeyList(items=[KeyOut(**KeyOut.fields(k)) for k in await service.list_keys(session, scope)])


@router.post("/embed-keys", status_code=201, response_model=KeyCreated, dependencies=CHANGE)
async def create_key(
    body: KeyIn, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> KeyCreated:
    """A new key for the origins that may frame its charts; the answer holds its secret, and
    nothing holds it afterwards. 422 `invalid_name`, `name_taken`, `invalid_origin`,
    `too_many`; 409 `embeds_unavailable` without a session secret."""
    settings = settings_of(request)
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    made = await service.create_key(
        session, scope, _actor(request, principal), secret, name=body.name, origins=body.origins
    )
    return KeyCreated(**KeyOut.fields(made.row), secret=made.secret)


@router.patch("/embed-keys/{key_id}", response_model=KeyOut, dependencies=CHANGE)
async def patch_key(
    key_id: str,
    body: KeyPatch,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> KeyOut:
    """Rename the key or change its origins; the next frame is answered with them. A revoked
    key is not found."""
    key = await service.update_key(
        session, scope, _actor(request, principal), _id(key_id), name=body.name, origins=body.origins
    )
    return KeyOut(**KeyOut.fields(key))


@router.delete("/embed-keys/{key_id}", status_code=204, dependencies=CHANGE)
async def revoke_key(
    key_id: str, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> Response:
    """Revoke the key: its next frame is refused. Revoking twice changes nothing."""
    await service.revoke_key(session, scope, _actor(request, principal), _id(key_id))
    return Response(status_code=204)
