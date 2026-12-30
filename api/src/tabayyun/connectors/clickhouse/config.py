"""Config and credentials of a `clickhouse` source (spec 092).

The config names the HTTP interface, the table and its columns. The table is "long": one row
per point and instant. Every name that goes into SQL is an identifier of the plain form
`[A-Za-z_][A-Za-z0-9_]*`, refused here otherwise and quoted with backticks in `sql.py`.
"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tabayyun.connectors.base import ConnectorConfig
from tabayyun.connectors.cognite.config import valid_port

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_IDENTIFIER = 128
Quality = Literal["good", "uncertain", "bad", "estimated"]


def identifier(value: str) -> str:
    """`value` if it is a plain identifier.

    Raises:
        ValueError: it is not.
    """
    if len(value) > MAX_IDENTIFIER or not IDENTIFIER.fullmatch(value):
        raise ValueError("must be a plain identifier: letters, digits and _, not starting with a digit")
    return value


class ClickHouseConfig(ConnectorConfig):
    """Where ClickHouse's HTTP interface is and which table holds the observations."""

    url: str = Field(max_length=500)
    database: str
    table: str
    point_column: str
    ts_column: str
    value_column: str
    quality_column: str | None = None
    # The quality column's values as text (`toString`), each to one of Tabayyun's qualities.
    quality_map: dict[str, Quality] | None = Field(default=None, max_length=256)
    query_timeout_s: int = Field(default=60, ge=5, le=600)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        url = urlsplit(value.strip())
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("must be an http(s) URL")
        if url.query or url.fragment or "@" in url.netloc:
            raise ValueError("must have no query, fragment or user info")
        valid_port(url)
        return value.strip().rstrip("/")

    @field_validator("database", "table", "point_column", "ts_column", "value_column", "quality_column")
    @classmethod
    def _identifier(cls, value: str | None) -> str | None:
        return None if value is None else identifier(value)

    @field_validator("quality_map")
    @classmethod
    def _quality_keys(cls, value: dict[str, Quality] | None) -> dict[str, Quality] | None:
        if value is not None and any(len(key) > 100 for key in value):
            raise ValueError("a quality value has at most 100 characters")
        return value

    @property
    def plain_http(self) -> bool:
        """Whether the URL is `http://`: allowed only inside the install's allowed networks."""
        return urlsplit(self.url).scheme == "http"


class ClickHouseCredentials(BaseModel):
    """`{"username", "password"}`, sent as `X-ClickHouse-User` and `X-ClickHouse-Key`."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=256, pattern=r"^[\x21-\x7e]+$", repr=False)
    # Header values: printable ASCII, so nothing can break out of the header.
    password: str = Field(min_length=1, max_length=1024, pattern=r"^[\x20-\x7e]+$", repr=False)
