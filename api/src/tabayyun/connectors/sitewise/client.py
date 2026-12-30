"""One signed session with a SiteWise endpoint for the `sitewise` connector (spec 092).

Every request is a `GET` signed with Signature Version 4 (`connectors.aws_sigv4`, service
`iotsitewise`): the signature is made for the request exactly as `httpx` will send it (its
Host header, its encoded path and query), at the time of each attempt.

SiteWise names an error in the `x-amzn-ErrorType` header (the name, then `:` and a URL) or in
the body's `__type` (a namespace, `#`, then the name):

- `ResourceNotFoundException` (and any 404): `SiteWiseNotFoundError`, a point failure where
  one property is asked for;
- `AccessDeniedException`, the signature and token errors, and any other 401 or 403: an
  `AuthError`;
- `ThrottlingException`, 429 and 5xx: retryable;
- anything else, and an answer that is not a JSON object: not retryable, with SiteWise's
  own message.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from tabayyun.connectors import aws_sigv4
from tabayyun.connectors.aws_sigv4 import AwsCredentials
from tabayyun.connectors.errors import AuthError, ConnectorError
from tabayyun.connectors.http import RETRYABLE, Sender, excerpt
from tabayyun.connectors.net import NetPolicy
from tabayyun.connectors.sitewise.config import SiteWiseConfig, SiteWiseCredentials

SYSTEM = "AWS IoT SiteWise"
SERVICE = "iotsitewise"
AUTH_ERRORS = frozenset(
    {
        "AccessDeniedException",
        "UnauthorizedException",
        "InvalidSignatureException",
        "SignatureDoesNotMatch",
        "IncompleteSignatureException",
        "MissingAuthenticationTokenException",
        "UnrecognizedClientException",
        "InvalidClientTokenId",
        "ExpiredTokenException",
        "ExpiredToken",
    }
)
THROTTLED = frozenset({"ThrottlingException", "TooManyRequestsException", "LimitExceededException"})
Query = Sequence[tuple[str, str]]


class SiteWiseNotFoundError(ConnectorError):
    """SiteWise has no such property or time series."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


def error_type(response: httpx.Response, body: Any) -> str | None:
    """The name of the error an answer carries, from the header or the body."""
    raw = response.headers.get("x-amzn-errortype", "")
    if not raw and isinstance(body, Mapping):
        named = body.get("__type") or body.get("code")
        raw = named if isinstance(named, str) else ""
    name = raw.split(":", 1)[0].rsplit("#", 1)[-1].strip()
    return name or None


def encode_query(query: Query) -> str:
    """A query string with everything but unreserved characters percent-encoded, as it is signed."""
    return "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in query)


class SiteWiseClient:
    """Paced, signed requests to one SiteWise endpoint."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        region: str,
        credentials: SiteWiseCredentials,
        sender: Sender,
        now: Callable[[], datetime],
    ) -> None:
        self._http = http
        self._region = region
        self._key = AwsCredentials(
            credentials.access_key_id, credentials.secret_access_key, credentials.session_token
        )
        self._secrets = tuple(
            s
            for s in (credentials.access_key_id, credentials.secret_access_key, credentials.session_token)
            if s is not None
        )
        self._sender = sender
        self._now = now

    def _request(self, path: str, query: Query) -> httpx.Request:
        encoded = encode_query(query)
        request = self._http.build_request(
            "GET", f"{path}?{encoded}" if encoded else path, headers={"Accept": "application/json"}
        )
        target = request.url.raw_path.decode("ascii")
        sent_path, _, sent_query = target.partition("?")
        try:
            signature = aws_sigv4.sign(
                "GET",
                request.headers["host"],
                sent_path,
                sent_query,
                credentials=self._key,
                region=self._region,
                service=SERVICE,
                now=self._now(),
            )
        except ValueError:
            raise ConnectorError(f"a request to {SYSTEM} cannot be signed", retryable=False) from None
        request.headers.update(signature)
        return request

    async def get(self, path: str, query: Query, *, what: str) -> Mapping[str, Any]:
        """A signed GET of `path` with `query`.

        Raises:
            SiteWiseNotFoundError, AuthError, ConnectorError: as the module docstring says.
        """
        response = await self._sender.send(self._http, lambda: self._request(path, query), what=what)
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        if 200 <= status < 300:
            if not isinstance(body, Mapping):
                raise ConnectorError(
                    f"{SYSTEM} answered something other than a JSON object for {what}", retryable=False
                )
            return body
        name = error_type(response, body)
        if name in AUTH_ERRORS or status in (401, 403):
            raise AuthError(f"{SYSTEM} refused the credentials ({name or status})")
        message = body.get("message", body.get("Message")) if isinstance(body, Mapping) else None
        suffix = f": {excerpt(message, self._secrets)}" if message else ""
        label = f"{status} {name}" if name else str(status)
        if name == "ResourceNotFoundException" or status == 404:
            raise SiteWiseNotFoundError(f"{what} not found in SiteWise{suffix}")
        raise ConnectorError(
            f"{SYSTEM} answered {label} for {what}{suffix}",
            retryable=name in THROTTLED or status in RETRYABLE,
        )


@asynccontextmanager
async def open_client(
    endpoint: str,
    config: SiteWiseConfig,
    credentials: SiteWiseCredentials | None,
    net: NetPolicy,
    sender: Sender,
    now: Callable[[], datetime] | None = None,
) -> AsyncIterator[SiteWiseClient]:
    """A client of one endpoint over a pinned connection that closes on exit.

    Raises:
        AuthError: the source has no credentials.
        TargetRefusedError: the network policy refuses the endpoint's host.
    """
    if credentials is None:
        raise AuthError("no credentials set for this source")
    http = await net.http_client(endpoint)
    async with http:
        yield SiteWiseClient(http, config.region, credentials, sender, now or (lambda: datetime.now(UTC)))
