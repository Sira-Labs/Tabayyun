"""Config and credentials of a `cognite` source (spec 092).

The config names the cluster (`base_url`), the project and the identity provider's token
endpoint; the credentials are an OAuth 2 client (client credentials grant).
"""

from __future__ import annotations

import re
from urllib.parse import SplitResult, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tabayyun.connectors.base import ConnectorConfig

PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# RFC 6749 scope-token: printable ASCII without space, `"` and `\`.
SCOPE = re.compile(r"^[\x21\x23-\x5b\x5d-\x7e]{1,500}$")
# CDF reads at most 100 time series in one datapoints request.
MAX_ITEMS = 100


def valid_port(url: SplitResult) -> None:
    """Nothing for a URL without a port or with one from 1 to 65535.

    Raises:
        ValueError: the port is not a number or out of range (a validation error of the
            config, instead of a failure when the source is first used).
    """
    try:
        port = url.port
    except ValueError:
        raise ValueError("must have a valid port") from None
    if port == 0:
        raise ValueError("must have a valid port")


def https_url(value: str) -> str:
    """An https URL without query, fragment or user info, without a trailing slash.

    Raises:
        ValueError: it is not one.
    """
    url = urlsplit(value.strip())
    if url.scheme != "https" or not url.hostname:
        raise ValueError("must be an https URL")
    if url.query or url.fragment or "@" in url.netloc:
        raise ValueError("must have no query, fragment or user info")
    valid_port(url)
    return value.strip().rstrip("/")


class CogniteConfig(ConnectorConfig):
    """Which CDF project the source reads, and where its tokens come from."""

    base_url: str = Field(max_length=500)
    project: str = Field(max_length=64)
    token_url: str = Field(max_length=1000)
    # Default: `["<base_url>/.default"]` (`effective_scopes`).
    scopes: list[str] | None = Field(default=None, min_length=1, max_length=20)

    @field_validator("base_url", "token_url")
    @classmethod
    def _https(cls, value: str) -> str:
        return https_url(value)

    @field_validator("base_url")
    @classmethod
    def _no_path(cls, value: str) -> str:
        if urlsplit(value).path not in ("", "/"):
            raise ValueError("must be the cluster's URL without a path, like https://api.cognitedata.com")
        return value

    @field_validator("project")
    @classmethod
    def _project(cls, value: str) -> str:
        if not PROJECT.match(value):
            raise ValueError("must be a CDF project name: letters, digits, - and _")
        return value

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and not all(SCOPE.match(scope) for scope in value):
            raise ValueError("a scope has no spaces, quotes or backslashes")
        return value

    @property
    def effective_scopes(self) -> list[str]:
        """The scopes a token is asked for."""
        return self.scopes if self.scopes is not None else [f"{self.base_url}/.default"]


class CogniteCredentials(BaseModel):
    """`{"client_id", "client_secret"}` of an OAuth 2 client with read access to time series."""

    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1, max_length=256, repr=False)
    client_secret: str = Field(min_length=1, max_length=4096, repr=False)
