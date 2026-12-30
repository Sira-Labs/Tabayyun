"""Config and credentials of a `sitewise` source (spec 092).

The config names the AWS region. SiteWise has two endpoints per region: the control plane
(`api.iotsitewise.<region>.amazonaws.com`, which lists time series) and the data plane
(`data.iotsitewise.<region>.amazonaws.com`, which serves values). Each can be replaced by
the URL of a VPC interface endpoint. Credentials are an IAM access key, with a session token
when they are temporary.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tabayyun.connectors.base import ConnectorConfig
from tabayyun.connectors.cognite.config import https_url

REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-\d")


class SiteWiseConfig(ConnectorConfig):
    """Which region's SiteWise the source reads."""

    region: str = Field(max_length=32)
    api_endpoint_url: str | None = Field(default=None, max_length=500)
    data_endpoint_url: str | None = Field(default=None, max_length=500)
    # SiteWise throttles GetAssetPropertyValueHistory per account; 10 a second stays polite.
    requests_per_second: float = Field(default=10.0, gt=0, le=50)

    @field_validator("region")
    @classmethod
    def _region(cls, value: str) -> str:
        if not REGION.fullmatch(value):
            raise ValueError("must be an AWS region like eu-central-1")
        return value

    @field_validator("api_endpoint_url", "data_endpoint_url")
    @classmethod
    def _https(cls, value: str | None) -> str | None:
        return None if value is None else https_url(value)

    def _endpoint(self, plane: str, override: str | None) -> str:
        if override is not None:
            return override
        suffix = "amazonaws.com.cn" if self.region.startswith("cn-") else "amazonaws.com"
        return f"https://{plane}.iotsitewise.{self.region}.{suffix}"

    @property
    def api_endpoint(self) -> str:
        """The control plane's URL."""
        return self._endpoint("api", self.api_endpoint_url)

    @property
    def data_endpoint(self) -> str:
        """The data plane's URL."""
        return self._endpoint("data", self.data_endpoint_url)


class SiteWiseCredentials(BaseModel):
    """`{"access_key_id", "secret_access_key", "session_token"?}` of an IAM identity that may
    list time series and read property value history."""

    model_config = ConfigDict(extra="forbid")

    access_key_id: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9]+$", repr=False)
    secret_access_key: str = Field(min_length=1, max_length=256, pattern=r"^[\x21-\x7e]+$", repr=False)
    # A header value: printable ASCII only.
    session_token: str | None = Field(
        default=None, min_length=1, max_length=8192, pattern=r"^[\x21-\x7e]+$", repr=False
    )
