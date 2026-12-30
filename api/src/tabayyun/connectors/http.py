"""What the HTTP connectors of spec 092 share: sending with pacing, and telling failures apart.

A request goes through the pinned client of the network policy (`NetPolicy.http_client`).
`Sender.send` paces requests, maps what `httpx` raises to connector errors, and honours a
short `Retry-After`:

- a timeout, a connection that fails: retryable;
- a TLS certificate that does not verify: not retryable;
- 429 or 5xx with `Retry-After` of at most `MAX_RETRY_AFTER_S`: the sender waits that long
  and sends the request again, at most `MAX_WAITS` times; then, or with a longer or no
  `Retry-After`, the answer goes back to the caller, which raises its retryable error and
  leaves the retry to the fetch engine.

Messages are built from the status and a cut of the system's own error text, with every
credential value replaced (`excerpt`): a system that echoes a user name or a token must not
get it into a log or a fetch row.
"""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from tabayyun.connectors.errors import ConnectorError
from tabayyun.connectors.plan import Pacer

MAX_MESSAGE = 200
RETRYABLE = frozenset({408, 429, 500, 502, 503, 504})
WAITABLE = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_S = 30.0
MAX_WAITS = 2


def tls_failure(exc: BaseException) -> bool:
    """Whether a transport error is a certificate that did not verify."""
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(cause):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


def retry_after_s(response: httpx.Response, *, now: datetime | None = None) -> float | None:
    """The seconds a `Retry-After` header asks for (a number or an HTTP date), or None."""
    raw = response.headers.get("retry-after", "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        at = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max(0.0, (at - (now or datetime.now(UTC))).total_seconds())


def excerpt(text: object, secrets: Iterable[str] = ()) -> str:
    """A system's error text for a message: credentials replaced, one line, cut.

    Every non-empty credential is replaced, however short, and in the text as the system sent
    it: collapsing whitespace first would hide a password with two spaces in it from the
    replacement. A system may also echo a credential with its whitespace already collapsed,
    so that form is replaced as well, after the text is made one line.
    """
    raw = str(text)
    ordered = sorted({secret for secret in secrets if secret}, key=len, reverse=True)
    for secret in ordered:
        raw = raw.replace(secret, "***")
    line = " ".join(raw.split())
    for secret in ordered:
        collapsed = " ".join(secret.split())
        if collapsed:
            line = line.replace(collapsed, "***")
    return line[:MAX_MESSAGE]


class Sender:
    """Paced requests of one connector instance to `system` (the name messages use)."""

    def __init__(
        self,
        system: str,
        rate: float,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.system = system
        self._pacer = Pacer(rate, sleep=sleep)
        self._sleep = sleep

    async def send(
        self, http: httpx.AsyncClient, make: Callable[[], httpx.Request], *, what: str
    ) -> httpx.Response:
        """Send the request `make` builds (again for every attempt: a signature or a token may
        have to be fresh) and return the answer, whatever its status.

        Raises:
            ConnectorError: the system timed out or cannot be reached (retryable), or its TLS
                certificate is not trusted (not retryable).
            TargetRefusedError: the request names another host than the client is pinned to.
        """
        waits = 0
        while True:
            await self._pacer.wait()
            try:
                response = await http.send(make())
            except httpx.TimeoutException:
                raise ConnectorError(f"{self.system} timed out on {what}", retryable=True) from None
            except httpx.HTTPError as exc:
                if tls_failure(exc):
                    raise ConnectorError(
                        f"the TLS certificate of {self.system} is not trusted", retryable=False
                    ) from None
                raise ConnectorError(
                    f"cannot reach {self.system} ({type(exc).__name__})", retryable=True
                ) from None
            wait = retry_after_s(response) if response.status_code in WAITABLE else None
            if wait is None or wait > MAX_RETRY_AFTER_S or waits >= MAX_WAITS:
                return response
            waits += 1
            await self._sleep(wait)
