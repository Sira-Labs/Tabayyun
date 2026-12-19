"""Security headers on every API response (spec 015).

The web edge (Caddy) sets the page headers; these cover the API itself, including a direct call
that bypasses the edge: no MIME sniffing, no shared caching of tenant data, no referrer. HTML
answers (the sign-in failure pages) also get a CSP that allows nothing but their inline style
and no framing. A header the route already set is left alone, except on the link door of a
share (spec 040), whose answers always carry `no-store`, `no-referrer` and `noindex`.

A pure ASGI middleware, so streamed bodies pass through untouched.
"""

from __future__ import annotations

import logging

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tabayyun.logs import REQUEST_ID_HEADER, current_request_id

API_HEADERS = {
    "x-content-type-options": "nosniff",
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
}
HTML_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    ),
    "x-frame-options": "DENY",
}
# The link door of a share (spec 040) is read without login from a URL that carries its token:
# its answers, refusals included, are never stored, never name the URL to another site and
# are not indexed. These replace whatever the route set.
SHARE_LINK_PREFIX = "/api/share/"
SHARE_LINK_HEADERS = {
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
    "x-robots-tag": "noindex",
}
# The interactive API docs (dev only) load their own scripts and styles.
DOCS_PATHS = ("/api/docs", "/api/redoc")


REDACTED = "[token]"
ACCESS_LOGGER = "uvicorn.access"


def loggable_path(path: str) -> str:
    """`path` as it may be logged: the token of a share link (the segment after
    `/api/share/`) is replaced, since whoever reads the log could open the link with it."""
    if not path.startswith(SHARE_LINK_PREFIX):
        return path
    rest = path[len(SHARE_LINK_PREFIX) :]
    cut = min((i for i in (rest.find("/"), rest.find("?")) if i >= 0), default=len(rest))
    return f"{SHARE_LINK_PREFIX}{REDACTED}{rest[cut:]}"


class ShareTokenLogFilter(logging.Filter):
    """Keeps link tokens out of the server's access log: uvicorn logs each request line, and
    the link door has its token in the path."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(loggable_path(a) if isinstance(a, str) else a for a in args)
        return True


def redact_access_log() -> None:
    """Install `ShareTokenLogFilter` on uvicorn's access logger, once per process."""
    logger = logging.getLogger(ACCESS_LOGGER)
    if not any(isinstance(f, ShareTokenLogFilter) for f in logger.filters):
        logger.addFilter(ShareTokenLogFilter())


class SecurityHeadersMiddleware:
    """Adds `API_HEADERS` to every response and `HTML_HEADERS` to HTML ones."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        docs = str(scope.get("path", "")).startswith(DOCS_PATHS)
        share_link = str(scope.get("path", "")).startswith(SHARE_LINK_PREFIX)

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if share_link:
                    for name, value in SHARE_LINK_HEADERS.items():
                        headers[name] = value
                for name, value in API_HEADERS.items():
                    headers.setdefault(name, value)
                if headers.get("content-type", "").startswith("text/html") and not docs:
                    for name, value in HTML_HEADERS.items():
                        headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, with_headers)


def internal_error(detail: str) -> JSONResponse:
    """A 500 with a fixed text and the id of the request (spec 055), which is what a user can
    pass on and an operator can search the logs for. Nothing of the error itself."""
    request_id = current_request_id()
    content = {"detail": detail} if request_id is None else {"detail": detail, "request_id": request_id}
    return JSONResponse(status_code=500, content=content)


async def server_error(request: Request, exc: Exception) -> Response:
    """The 500 for an unhandled error. Starlette sends it from outside every middleware, so it
    carries the API headers and the request id itself; the exception is still raised on for
    the server's log."""
    response = internal_error("Internal Server Error")
    response.headers.update(API_HEADERS)
    request_id = current_request_id()
    if request_id is not None:
        response.headers[REQUEST_ID_HEADER] = request_id
    return response
