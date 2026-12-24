"""The id of a request and its one access line (spec 055).

Outermost of the api's middlewares: the id is bound before anything else logs and is on every
response the app sends, the refusals of the other middlewares included. The answer to an
unhandled error is sent from outside every middleware (Starlette's own): `headers.server_error`
puts the id on that one itself.

A pure ASGI middleware, so streamed bodies pass through untouched.
"""

from __future__ import annotations

import time

import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tabayyun.headers import loggable_path
from tabayyun.logs import REQUEST_ID_HEADER, request_id_from
from tabayyun.services.admin import audit

log = structlog.get_logger()

# Probed every few seconds by the container runtime: logged at `debug`.
HEALTH_PATHS = frozenset({"/healthz"})
# The context keys of one request; `user_id` is bound where the session is found
# (`auth.deps.current_session`), and with `token_id` where an API token is
# (`auth.deps.current_token`, spec 087). Never the token itself: no header is logged.
REQUEST_KEYS = ("request_id", "user_id", "token_id")


class RequestLogMiddleware:
    """Binds the request id, returns it as `X-Request-ID` and writes `http.request`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Bind the id for the request's lines, add it to the response, log the request."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = request_id_from(Headers(scope=scope).get(REQUEST_ID_HEADER))
        # Whatever an earlier request left in this task's context (a test client runs its
        # requests in one task; a server gives each its own) is not this request's.
        structlog.contextvars.unbind_contextvars(*REQUEST_KEYS)
        audit.acting_token.set(None)
        structlog.contextvars.bind_contextvars(request_id=request_id)
        method, path = str(scope["method"]), str(scope["path"])
        started = time.perf_counter()
        status: int | None = None

        async def with_request_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        def access_line(code: int) -> None:
            # A share link's token is in its path (spec 040): logged without it. The query
            # string is never logged.
            write = log.debug if path in HEALTH_PATHS else log.info
            write(
                "http.request",
                method=method,
                path=loggable_path(path),
                status=code,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
            )

        answered = False
        try:
            await self.app(scope, receive, with_request_id)
            answered = True
        finally:
            # An error that nothing handled is answered 500 from outside this middleware.
            access_line(status or 500)
            if answered:
                structlog.contextvars.unbind_contextvars(*REQUEST_KEYS)
            # Otherwise the context stays bound: the server logs the traceback after this
            # frame is gone, and that line is the one an operator searches the id for.
