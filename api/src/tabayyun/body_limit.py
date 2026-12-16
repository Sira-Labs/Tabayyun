"""A size limit on request bodies (spec 051).

Without one the server takes whatever a client sends: a multipart upload is spooled to disk in
full before its route looks at the first byte, and a JSON body is read into memory. The two
CSV upload routes may carry `MAX_UPLOAD_BYTES` plus the form around it; every other request
body is small (the largest are a suite's YAML and a list of points).

A request that declares too much (`Content-Length`) is answered 413 before any of it is read.
One that declares nothing or less than it sends (chunked) is cut off at the limit: the read
that crosses it raises the 413, so no more than the limit is ever buffered or spooled.

A pure ASGI middleware, so bodies within the limit stream through untouched.
"""

from __future__ import annotations

import structlog
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tabayyun.headers import loggable_path

log = structlog.get_logger()

# Every body but an upload: a suite's YAML is at most 256 KiB and a call's points at most 500.
MAX_BODY_BYTES = 2 * 1024 * 1024
# The file (`services.runs.MAX_UPLOAD_BYTES`, 50 MiB) plus the multipart framing and the form's
# other fields. Spelled out because that module cannot be imported from here (it loads the job
# app, which loads the services again); a test pins the two together.
UPLOAD_FRAMING_BYTES = 1024 * 1024
MAX_UPLOAD_BODY_BYTES = 50 * 1024 * 1024 + UPLOAD_FRAMING_BYTES
# The routes that take a CSV upload (specs 002 and 003).
UPLOAD_ROUTES = frozenset({("POST", "/api/runs"), ("POST", "/api/checks/run")})
TOO_LARGE = "request_too_large"


def limit_for(method: str, path: str) -> int:
    """The most bytes a request body of this method and path may have."""
    return MAX_UPLOAD_BODY_BYTES if (method, path.rstrip("/")) in UPLOAD_ROUTES else MAX_BODY_BYTES


class BodyLimitMiddleware:
    """Refuses request bodies over their route's limit with 413 `request_too_large`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer 413 for a declared length over the limit; count the bytes of the rest."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method, path = str(scope["method"]), str(scope["path"])
        limit = limit_for(method, path)
        declared = Headers(scope=scope).get("content-length")
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                length = -1
            if length < 0:
                await JSONResponse(status_code=400, content={"detail": "invalid_content_length"})(
                    scope, receive, send
                )
                return
            if length > limit:
                # A share link's token is in its path (spec 040): logged without it.
                log.info("request.too_large", method=method, path=loggable_path(path), declared=length)
                await JSONResponse(status_code=413, content={"detail": TOO_LARGE})(scope, receive, send)
                return

        received = 0

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    log.info("request.too_large", method=method, path=loggable_path(path), declared=None)
                    # Raised into the route's read of the body; FastAPI passes an HTTPException
                    # from there on to the handler that answers it.
                    raise HTTPException(status_code=413, detail=TOO_LARGE)
            return message

        await self.app(scope, counted, send)
