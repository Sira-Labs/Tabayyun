"""One ClickHouse HTTP session for the `clickhouse` connector (spec 092).

A query is a `POST` of the statement to the interface's root, with the database, the
settings and the query parameters in the URL and the user in `X-ClickHouse-User` /
`X-ClickHouse-Key`. The answer is an Arrow IPC stream (`FORMAT ArrowStream`).

- Every query carries `readonly=1` and `max_execution_time` (the config's
  `query_timeout_s`), and `wait_end_of_query=1`, so that a query that fails while it runs is
  answered with an error status and not with a stream cut off in the middle.
- A user whose own profile is read-only cannot be given settings: ClickHouse refuses the
  request with exception 164 (`READONLY`). That answer proves the session is read-only
  already, so the client then sends its queries without the two settings.
- ClickHouse names what went wrong in `X-ClickHouse-Exception-Code` (and as `Code: N.` at
  the start of the body). Refused credentials and missing grants are an `AuthError`;
  overload, timeouts and a server that is going away are retryable; every other exception
  (an unknown table, a type that does not convert) is not. An error status without an
  exception code (a proxy in front) is retryable when it is 408, 429 or 5xx.
- An answer that is not an Arrow stream is not retryable.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

import httpx
import pyarrow as pa

from tabayyun.connectors.clickhouse.config import ClickHouseConfig, ClickHouseCredentials
from tabayyun.connectors.errors import AuthError, ConnectorError
from tabayyun.connectors.http import RETRYABLE, Sender, excerpt
from tabayyun.connectors.net import NetPolicy

SYSTEM = "ClickHouse"
EXCEPTION_HEADER = "x-clickhouse-exception-code"
BODY_CODE = re.compile(r"Code:\s*(\d+)")
READONLY = 164
# AUTHENTICATION_FAILED, UNKNOWN_USER, WRONG_PASSWORD, REQUIRED_PASSWORD, ACCESS_DENIED.
AUTH_CODES = frozenset({516, 192, 193, 194, 497})
# TIMEOUT_EXCEEDED, TOO_MANY_SIMULTANEOUS_QUERIES, NO_FREE_CONNECTION, SOCKET_TIMEOUT,
# NETWORK_ERROR, MEMORY_LIMIT_EXCEEDED, TABLE_IS_READ_ONLY (a replica without its keeper),
# ALL_CONNECTION_TRIES_FAILED, QUERY_WAS_CANCELLED, CANNOT_SCHEDULE_TASK, KEEPER_EXCEPTION,
# and the three "something threw" codes.
RETRYABLE_CODES = frozenset({159, 202, 203, 209, 210, 241, 242, 279, 394, 439, 999, 1000, 1001, 1002})
GATEWAY = frozenset({502, 503, 504})
# The client waits a little longer than the server lets a query run.
TIMEOUT_MARGIN_S = 10.0


def exception_code(response: httpx.Response) -> int | None:
    """ClickHouse's exception code of an answer, from the header or the body's first line."""
    raw = response.headers.get(EXCEPTION_HEADER, "")
    if raw.strip().isdigit():
        return int(raw)
    match = BODY_CODE.match(response.text[:200].lstrip())
    return int(match.group(1)) if match else None


class ClickHouseClient:
    """Paced queries to one ClickHouse, answers as Arrow tables or connector errors."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        config: ClickHouseConfig,
        credentials: ClickHouseCredentials,
        sender: Sender,
    ) -> None:
        self._http = http
        self._config = config
        self._secrets = (credentials.username, credentials.password)
        self._sender = sender
        self._settings = True

    def _request(self, sql: str, params: Mapping[str, str]) -> httpx.Request:
        query = {"database": self._config.database, "wait_end_of_query": "1"}
        if self._settings:
            query["readonly"] = "1"
            query["max_execution_time"] = str(self._config.query_timeout_s)
        query.update({f"param_{name}": value for name, value in params.items()})
        return self._http.build_request(
            "POST",
            "/",
            params=query,
            content=sql.encode(),
            headers={"Content-Type": "text/plain; charset=utf-8"},
            timeout=self._config.query_timeout_s + TIMEOUT_MARGIN_S,
        )

    async def query(self, sql: str, params: Mapping[str, str] | None = None, *, what: str) -> pa.Table | None:
        """The answer of one statement as a table; None for an answer without a stream (a
        result without rows, on servers that then send nothing).

        Raises:
            AuthError: ClickHouse refused the credentials or denies the user the query.
            ConnectorError: any other failure; `retryable` as the module docstring says.
        """
        params = params or {}
        response = await self._sender.send(self._http, lambda: self._request(sql, params), what=what)
        if self._settings and exception_code(response) == READONLY:
            self._settings = False
            response = await self._sender.send(self._http, lambda: self._request(sql, params), what=what)
        self._raise_for(response, what)
        if not response.content:
            return None
        try:
            return pa.ipc.open_stream(response.content).read_all()
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError, OSError):
            raise ConnectorError(
                f"{SYSTEM} answered something other than an Arrow stream for {what}", retryable=False
            ) from None

    def _raise_for(self, response: httpx.Response, what: str) -> None:
        status = response.status_code
        code = exception_code(response)
        if 200 <= status < 300 and code is None:
            return
        if code in AUTH_CODES or status in (401, 403):
            if code == 497:
                raise AuthError(f"{SYSTEM} denies this user the query for {what} (ACCESS_DENIED)")
            raise AuthError(f"{SYSTEM} refused the credentials")
        detail = excerpt(response.text, self._secrets)
        suffix = f": {detail}" if detail else ""
        if code is None:
            raise ConnectorError(
                f"{SYSTEM} answered {status} for {what}{suffix}", retryable=status in RETRYABLE
            )
        raise ConnectorError(
            f"{SYSTEM} answered {status} (exception {code}) for {what}{suffix}",
            retryable=code in RETRYABLE_CODES or status in GATEWAY,
        )


@asynccontextmanager
async def open_client(
    config: ClickHouseConfig, credentials: ClickHouseCredentials | None, net: NetPolicy, sender: Sender
) -> AsyncIterator[ClickHouseClient]:
    """A client over a pinned connection that closes on exit.

    Raises:
        AuthError: the source has no credentials.
        TargetRefusedError: the network policy refuses the host, or the URL is plain http
            and the host is not inside the install's allowed networks.
    """
    if credentials is None:
        raise AuthError("no credentials set for this source")
    headers = {"X-ClickHouse-User": credentials.username, "X-ClickHouse-Key": credentials.password}
    http = await net.http_client(config.url, headers=headers, listed_only=config.plain_http)
    async with http:
        yield ClickHouseClient(http, config, credentials, sender)
