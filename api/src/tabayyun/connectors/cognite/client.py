"""One CDF session for the `cognite` connector (spec 092): the token and the API's answers.

**Token.** `TokenSource` asks the identity provider for a token with the client credentials
grant (`POST token_url`, form encoded, the secret in the body) through a client of the
network policy pinned to the token endpoint's own host. The token is kept on the connector
instance until `EXPIRY_MARGIN_S` before it expires. No answer of the identity provider is
quoted in a message but its OAuth error code.

**API.** Every request carries `Authorization: Bearer`. Answers map to connector errors:

- 401: the token is dropped, a new one fetched and the request sent once more; a second 401
  is an `AuthError`. 403 is an `AuthError` at once;
- 429 and 5xx: retryable (a short `Retry-After` is waited out by the sender first);
- other 4xx and an answer that is not a JSON object: not retryable, with CDF's own
  `error.message`.
"""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

import httpx

from tabayyun.connectors.cognite.config import CogniteConfig, CogniteCredentials
from tabayyun.connectors.errors import AuthError, ConnectorError
from tabayyun.connectors.http import RETRYABLE, Sender, excerpt
from tabayyun.connectors.net import NetPolicy

SYSTEM = "Cognite Data Fusion"
IDP = "the identity provider"
EXPIRY_MARGIN_S = 60.0
DEFAULT_EXPIRES_IN_S = 300.0
OAUTH_ERROR = re.compile(r"^[a-z_]{1,40}$")
# RFC 6750 `b64token`: nothing else can reach the Authorization header.
BEARER = re.compile(r"^[A-Za-z0-9\-._~+/]+=*$")


class TokenSource:
    """The access token of one source, fetched when there is none or it is about to expire."""

    def __init__(
        self,
        config: CogniteConfig,
        credentials: CogniteCredentials,
        net: NetPolicy,
        sender: Sender,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._credentials = credentials
        self._net = net
        self._sender = sender
        self._clock = clock
        self._token: str | None = None
        self._expires_at = 0.0

    def drop(self) -> None:
        """Forget the token (CDF answered 401 to it)."""
        self._token = None

    async def get(self) -> str:
        """A token that is valid for at least `EXPIRY_MARGIN_S` more.

        Raises:
            AuthError: the identity provider refused the client.
            ConnectorError: it cannot be reached, throttles or fails (retryable), or
                answered something that is no token (not retryable).
            TargetRefusedError: the network policy refuses the token endpoint's host.
        """
        if self._token is not None and self._clock() < self._expires_at - EXPIRY_MARGIN_S:
            return self._token
        form = {
            "grant_type": "client_credentials",
            "client_id": self._credentials.client_id,
            "client_secret": self._credentials.client_secret,
            "scope": " ".join(self._config.effective_scopes),
        }
        async with await self._net.http_client(self._config.token_url) as http:
            response = await self._sender.send(
                http,
                lambda: http.build_request(
                    "POST", self._config.token_url, data=form, headers={"Accept": "application/json"}
                ),
                what="the token request",
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        status = response.status_code
        if status in RETRYABLE:
            raise ConnectorError(f"{IDP} answered {status} for the token request", retryable=True)
        if status >= 400:
            error = body.get("error") if isinstance(body, Mapping) else None
            code = f" ({error})" if isinstance(error, str) and OAUTH_ERROR.match(error) else ""
            raise AuthError(f"{IDP} refused the client credentials{code}")
        token = body.get("access_token") if isinstance(body, Mapping) else None
        if not isinstance(token, str) or not BEARER.match(token):
            raise ConnectorError(f"{IDP} answered without an access token", retryable=False)
        expires_in = body.get("expires_in") if isinstance(body, Mapping) else None
        if isinstance(expires_in, str) and expires_in.isdigit():
            expires_in = int(expires_in)
        if isinstance(expires_in, bool) or not isinstance(expires_in, int | float) or expires_in <= 0:
            expires_in = DEFAULT_EXPIRES_IN_S
        self._token = token
        self._expires_at = self._clock() + float(expires_in)
        return token


class CogniteClient:
    """Paced requests to one CDF project, answers as JSON objects or connector errors."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        config: CogniteConfig,
        credentials: CogniteCredentials,
        tokens: TokenSource,
        sender: Sender,
    ) -> None:
        self._http = http
        self._root = f"/api/v1/projects/{config.project}"
        self._secrets = (credentials.client_id, credentials.client_secret)
        self._tokens = tokens
        self._sender = sender

    async def get(self, path: str, params: Mapping[str, str | int], *, what: str) -> Mapping[str, Any]:
        """GET `path` under the project."""
        return await self._call("GET", path, what=what, params=params)

    async def post(self, path: str, body: Mapping[str, Any], *, what: str) -> Mapping[str, Any]:
        """POST a JSON body to `path` under the project."""
        return await self._call("POST", path, what=what, json=body)

    async def _call(self, method: str, path: str, *, what: str, **kwargs: Any) -> Mapping[str, Any]:
        token = await self._tokens.get()
        response = await self._send(method, path, token, what=what, **kwargs)
        if response.status_code == 401:
            # The token may have been revoked or have expired early: one new token, one more try.
            self._tokens.drop()
            token = await self._tokens.get()
            response = await self._send(method, path, token, what=what, **kwargs)
            if response.status_code == 401:
                self._tokens.drop()
                raise AuthError(f"{SYSTEM} refused the token")
        return self._decode(response, what, (*self._secrets, token))

    async def _send(self, method: str, path: str, token: str, *, what: str, **kwargs: Any) -> httpx.Response:
        def make() -> httpx.Request:
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            return self._http.build_request(method, f"{self._root}/{path}", headers=headers, **kwargs)

        return await self._sender.send(self._http, make, what=what)

    @staticmethod
    def _decode(response: httpx.Response, what: str, secrets: tuple[str, ...]) -> Mapping[str, Any]:
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        if status == 403:
            raise AuthError(f"{SYSTEM} denies this client {what}")
        if status >= 400:
            error = body.get("error") if isinstance(body, Mapping) else None
            message = error.get("message") if isinstance(error, Mapping) else None
            suffix = f": {excerpt(message, secrets)}" if message else ""
            raise ConnectorError(
                f"{SYSTEM} answered {status} for {what}{suffix}", retryable=status in RETRYABLE
            )
        if not isinstance(body, Mapping):
            raise ConnectorError(
                f"{SYSTEM} answered something other than a JSON object for {what}", retryable=False
            )
        return body


@asynccontextmanager
async def open_client(
    config: CogniteConfig,
    credentials: CogniteCredentials | None,
    net: NetPolicy,
    tokens: TokenSource | None,
    sender: Sender,
) -> AsyncIterator[CogniteClient]:
    """A client over a pinned connection to the cluster that closes on exit.

    Raises:
        AuthError: the source has no credentials.
        TargetRefusedError: the network policy refuses the cluster's host.
    """
    if credentials is None or tokens is None:
        raise AuthError("no credentials set for this source")
    http = await net.http_client(config.base_url)
    async with http:
        yield CogniteClient(http, config, credentials, tokens, sender)
