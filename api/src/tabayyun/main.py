"""FastAPI application factory.

Exposes health, version, the login (spec 013), stateless check execution, runs, findings and
series results, the caller's workspaces and the admin API (spec 014), shares with their two
doors (spec 040), service accounts and API tokens (spec 087), embedded charts and their keys
(spec 088), the licence's state (spec 095), and owns the process-wide database engine (spec
001). Every other `/api` router requires a principal, except the link door of a share and
the frame of an embedded chart; routers for corrections are added per
`docs/architecture/03-system-architecture.md`.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException

from tabayyun import __version__, logs
from tabayyun.auth import CsrfMiddleware, OidcClient, build_oidc
from tabayyun.auth import events as auth_events
from tabayyun.auth.deps import caller_of
from tabayyun.authz import get_principal, token_gate
from tabayyun.body_limit import BodyLimitMiddleware
from tabayyun.connectors import NetPolicy
from tabayyun.db import DB_OK, check_db, guard_schema, make_engine, make_session_factory, worker_commits
from tabayyun.db.roles import check_login, is_rls_violation
from tabayyun.events.broker import Broker
from tabayyun.events.listener import Listener
from tabayyun.headers import (
    SecurityHeadersMiddleware,
    internal_error,
    loggable_path,
    redact_access_log,
    server_error,
)
from tabayyun.jobs import libpq_conninfo
from tabayyun.jobs.names import WORKER_APPLICATION_NAME
from tabayyun.licence import Licensing
from tabayyun.licence import record as licence_record
from tabayyun.licence.enforce import LicenceRefusedError, feature_gate
from tabayyun.limits import RateLimitedError
from tabayyun.limits import response_for as rate_limited_response
from tabayyun.plugins.registry import Registry as PluginRegistry
from tabayyun.request_log import RequestLogMiddleware
from tabayyun.routers import (
    admin,
    alerts,
    asset_types,
    auth,
    checks,
    compare,
    corrections,
    datasets,
    embeds,
    events,
    explorer,
    findings,
    groups,
    invitations,
    licence,
    overview,
    plugins,
    publishing,
    repair_flows,
    reports,
    runs,
    series,
    service_accounts,
    share_view,
    shares,
    sources,
    suggestions,
    suites,
    workspaces,
)
from tabayyun.secrets import Keyring
from tabayyun.services import rate_limits
from tabayyun.services import runs as runs_service
from tabayyun.services.admin.errors import AdminError
from tabayyun.services.cache import RunCache
from tabayyun.services.shares import ShareError
from tabayyun.services.sources import SourceError
from tabayyun.settings import Settings, get_settings

log = structlog.get_logger()


# The optional features a licence can gate (spec 095) and the routers that are theirs. The
# frame of an embedded chart and a request that comes with an API token are refused where
# they are decided (`routers.embeds.frame`, `authz.token_gate`), not by a router's dependency.
FEATURE_ROUTERS = {
    "explorer": explorer,
    "embeds": embeds,
    "plugins": plugins,
    "reports": reports,
    "repair_flows": repair_flows,
    "api_tokens": service_accounts,
}
# Those whose `GET` routes only list what an admin manages (keys, accounts, tokens): they
# answer in every state, so that what exists can be found and removed. The feature itself is
# refused where it is used: the frame, and a request that comes with a token.
LISTED_FEATURES = frozenset({"embeds", "api_tokens"})


def create_app(
    settings: Settings | None = None, *, oidc: OidcClient | None = None, licensing: Licensing | None = None
) -> FastAPI:
    """Build the FastAPI app with its routers, database engine and lifespan.

    `oidc` replaces the client built from the settings (tests serve a fake IdP through it);
    `licensing` replaces the licence read from the settings (tests give it a clock).
    """
    settings = settings or get_settings()
    # First, so that what the checks below say is written in the configured format (spec 055).
    logs.configure(
        service="api", fmt=settings.resolved_log_format, level=settings.log_level, commit=settings.commit
    )
    settings.require_secrets_in_prod()
    oidc = oidc or build_oidc(settings)
    # The link door of a share has its token in the path (spec 040). The api writes its own
    # line per request and drops uvicorn's access log (spec 055); a server that logs its
    # access lines elsewhere still gets them without the token.
    redact_access_log()
    # Lazy: no connection is opened until the first request or the startup guard.
    engine = make_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Startup: schema guard; shutdown: dispose the engine."""
        log.info("api.start", env=settings.env, version=__version__, commit=settings.commit)
        # Exits with code 3 on a schema mismatch; an unreachable database only degrades /healthz.
        app.state.schema_revision = await guard_schema(engine)
        await check_login(engine, settings.env)
        if settings.env == "prod" and not settings.rate_limits:
            log.warning("rate.disabled", hint="TABAYYUN_RATE_LIMITS=false is for load tests only")
        if app.state.licence.on and app.state.schema_revision is not None:
            # A state or a licence other than the last one seen is an audit event in every
            # org (spec 095); with licensing off nothing is asked.
            await licence_record.note(app.state.session_factory, app.state.licence)
        yield
        log.info("api.stop")
        await app.state.event_listener.stop()
        if oidc is not None:
            await oidc.aclose()
        await engine.dispose()

    app = FastAPI(
        title="Tabayyun API",
        version=__version__,
        lifespan=lifespan,
        # First on every route (spec 087): a request with an API token is refused unless its
        # route is authorised through `require()`; any other request passes untouched.
        dependencies=[Depends(token_gate)],
        # The interactive docs and the schema they load are for development: prod serves
        # neither (spec 051), so an install does not publish its route list to anyone who asks.
        docs_url="/api/docs" if settings.env != "prod" else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.env != "prod" else None,
    )

    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    # Inline jobs write the Parquet cache from the API process (spec 006); opened on first use.
    app.state.run_cache = RunCache.from_settings(settings)
    app.state.net_policy = NetPolicy.from_settings(settings)
    app.state.keyring = Keyring.from_settings(settings)
    app.state.files_root = settings.files_root
    # Plugin manifests (spec 046) are read once; plugin code is never imported by this process.
    app.state.plugins = PluginRegistry.load(settings.plugin_dir)
    app.state.schema_revision = None
    # The licence (spec 095): off unless a public key is configured. A licence that is
    # missing or not valid does not stop the start: an operator signs in and sees why.
    app.state.licence = licensing if licensing is not None else Licensing.from_settings(settings)
    app.state.oidc = oidc
    # Live events (spec 030): the listener's connection is opened with the first stream.
    # Explorer queries (spec 093): each in a process of its own; None when switched off.
    app.state.explorer = explorer.make_runner(settings)
    app.state.event_broker = Broker(settings.events_max_streams)
    app.state.event_listener = Listener(libpq_conninfo(settings.database_url), app.state.event_broker)

    app.add_middleware(
        CsrfMiddleware, public_url=settings.public_url, exempt_paths=frozenset({auth.BACKCHANNEL_PATH})
    )
    # Outside the CSRF guard: an oversized body is refused before anything reads it (spec 051).
    app.add_middleware(BodyLimitMiddleware)
    # Added last, so it is outermost and also covers the refusals of the two above (spec 015).
    app.add_middleware(SecurityHeadersMiddleware)
    # Outermost of all: the request id is bound before anything logs, and is on every answer.
    app.add_middleware(RequestLogMiddleware)
    app.include_router(auth.router)
    # The link door of a share (spec 040, ADR-0020) is read without login: it is outside the
    # signed-in routers below, depends on no principal, and its token opens no other route.
    app.include_router(share_view.link_router)
    # The frame of an embedded chart (spec 088, ADR-0035) has no caller either: a signed token
    # in its query names the one chart it shows, and nothing else accepts that token.
    app.include_router(embeds.frame_router)
    # Everything else needs a principal (spec 013), also routers that do not authorize() a
    # workspace, such as the stateless check run. FastAPI resolves it once per request.
    signed_in = [Depends(get_principal)]
    # With licensing on, the routes of an optional feature ask the licence after the caller
    # is known (401 before 403). With it off they carry no such dependency at all.
    gates = (
        {
            module.__name__: [Depends(feature_gate(name, listed=name in LISTED_FEATURES))]
            for name, module in FEATURE_ROUTERS.items()
        }
        if app.state.licence.on
        else {}
    )
    for router in (
        checks,
        runs,
        findings,
        series,
        sources,
        groups,
        datasets,
        workspaces,
        compare,
        suites,
        alerts,
        overview,
        corrections,
        publishing,
        suggestions,
        shares,
        plugins,
        reports,
        repair_flows,
        service_accounts,
        embeds,
        asset_types,
        explorer,
        licence,
    ):
        app.include_router(router.router, dependencies=signed_in + gates.get(router.__name__, []))
    app.include_router(findings.filters_router, dependencies=signed_in)
    app.include_router(events.router, dependencies=signed_in)
    # A grant is read by its user or a member of its team, signed in (spec 040).
    app.include_router(share_view.grant_router, dependencies=signed_in)
    # The admin router orders its own gate: session, then passkey freshness (spec 014).
    app.include_router(admin.router)
    app.include_router(invitations.router)

    app.add_exception_handler(Exception, server_error)

    @app.exception_handler(RateLimitedError)
    async def rate_limited(request: Request, exc: RateLimitedError) -> Response:
        """Over a bucket's limit (spec 015): 429 with `Retry-After`."""
        return rate_limited_response(exc)

    @app.exception_handler(SourceError)
    async def source_refused(request: Request, exc: SourceError) -> JSONResponse:
        """A refused sources request (spec 021): its status, its code and any field errors."""
        content: dict[str, Any] = {"detail": exc.code}
        if exc.errors is not None:
            content["errors"] = exc.errors
        return JSONResponse(status_code=exc.status, content=content)

    @app.exception_handler(LicenceRefusedError)
    async def licence_refused(request: Request, exc: LicenceRefusedError) -> JSONResponse:
        """What the licence does not allow (spec 095): 403 with `licence_required` and the
        feature, or `licence_limit` with the limit, what is allowed and what is used. Not an
        `auth.refused` event: the caller's rights were enough, the install's were not."""
        log.info("licence.refused", method=request.method, path=loggable_path(request.url.path), **exc.detail)
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})

    @app.exception_handler(ShareError)
    async def share_refused(request: Request, exc: ShareError) -> JSONResponse:
        """A refused shares request (spec 040): its status, its code and, for a value that is
        refused, the field. Never a secret: the errors name fields, not their values."""
        content: dict[str, Any] = {"detail": exc.code}
        if exc.errors is not None:
            content["errors"] = exc.errors
        return JSONResponse(status_code=exc.status, content=content)

    async def record_refusal(request: Request, reason: str, required: str | None) -> None:
        """A 403 for a signed-in caller is an audit event, `auth.refused` (spec 055), at most
        one per user, route and minute; always a log line. A 403 of nobody (the CSRF guard,
        a request without a session) is not: there is no one to name."""
        caller = await caller_of(request)
        if caller is None:
            return
        user_id, org_id = caller
        clock = getattr(request.app.state, "clock", rate_limits.utc_now)
        written = await auth_events.refused(
            app.state.session_factory,
            request,
            user_id,
            org_id,
            reason=reason,
            required=required,
            now=clock(),
        )
        log.info(
            "auth.refused",
            user_id=str(user_id),
            method=request.method,
            path=loggable_path(request.url.path),
            reason=reason,
            required=required,
            audited=written,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        """FastAPI's own answer to an `HTTPException`; a 403 is recorded first. A 404 is not:
        it is also the answer for another tenant's rows, and would record every mistyped id."""
        if exc.status_code == 403:
            await record_refusal(request, str(exc.detail), getattr(exc, "required", None))
        return await http_exception_handler(request, exc)

    @app.exception_handler(AdminError)
    async def admin_refused(request: Request, exc: AdminError) -> JSONResponse:
        """A refused admin request answers its status with its code; the transaction rolled back."""
        if exc.status == 403:
            await record_refusal(request, exc.code, getattr(exc, "required", None))
        return JSONResponse(status_code=exc.status, content={"detail": exc.code})

    @app.exception_handler(DBAPIError)
    async def rls_violation(request: Request, exc: DBAPIError) -> JSONResponse:
        """A row refused by row-level security is a bug (a write outside the request's org, spec
        007): log it for alerting and answer 500. Other database errors take the default path."""
        if not is_rls_violation(exc):
            raise exc
        path = loggable_path(request.url.path)
        log.error("db.rls_violation", method=request.method, path=path, error=str(exc.orig))
        return internal_error("internal error")

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, Any]:
        """Liveness plus database reachability and queue depth."""
        # Always 200: the container keeps running while the database restarts.
        db = await check_db(engine)
        queue = await runs_service.queue_counts(engine) if db == DB_OK else None
        return {"status": "ok", "db": db, "queue": queue}

    @app.get("/api/version", tags=["ops"])
    async def version() -> dict[str, Any]:
        """Build version and commit, environment, the schema revision seen at startup, and the
        commits of the connected workers (null when the database does not answer)."""
        return {
            "version": __version__,
            "commit": settings.commit,
            "env": settings.env,
            "schema_revision": app.state.schema_revision,
            "workers": await worker_commits(engine, WORKER_APPLICATION_NAME),
        }

    return app


app = create_app()
