"""The `sitewise` connector (spec 092): property values of AWS IoT SiteWise.

An external id is a property alias (`/plant/pump1/pressure`) or `<assetId>/<propertyId>`,
two UUIDs. `check` and `search` call `ListTimeSeries` on the control plane; `search` finds
aliases by their beginning (`aliasPrefix`), since SiteWise has no other search. `fetch` calls
`GetAssetPropertyValueHistory` on the data plane for one property at a time, ascending,
`page_rows` values a request, following `nextToken`.

The history's range is `startDate` (exclusive) to `endDate` (inclusive), both in whole
seconds of Unix epoch time, while a value's instant has nanoseconds. The connector asks from
the second before the window's start to the second its end falls in, and keeps the values
inside `[start_ns, end_ns)` (see `fetch`). It sends no `qualities` filter: the parameter takes
exactly one quality, and only leaving it out gives the values of all three in one paging.

`timeInSeconds` and `offsetInNanos` become nanoseconds. A `doubleValue` and an
`integerValue` are the value, a `booleanValue` is 0 or 1; a property with a `stringValue` is a
point failure. `GOOD`, `UNCERTAIN` and `BAD` are the qualities; any other is `uncertain`.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from tabayyun.connectors.base import Connector, FetchedBatch, PointFailure, PointRef, RemotePoint
from tabayyun.connectors.errors import ConnectorError
from tabayyun.connectors.http import Sender
from tabayyun.connectors.rows import SeriesRows
from tabayyun.connectors.sitewise.client import SYSTEM, SiteWiseNotFoundError, open_client
from tabayyun.connectors.sitewise.config import SiteWiseConfig, SiteWiseCredentials

# SiteWise's ceilings for one request.
PAGE_ROWS = 20_000
MAX_LIST = 250
SECOND_NS = 1_000_000_000
UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
ID_PAIR = re.compile(rf"^({UUID})/({UUID})$")
# SiteWise's limits for `propertyAlias`: at most 1000 characters, none of them a control character.
MAX_ALIAS = 1000
ALIAS = re.compile(r"[^\u0000-\u001F\u007F]+")
QUALITIES = {"GOOD": "good", "UNCERTAIN": "uncertain", "BAD": "bad"}


class StringPropertyError(Exception):
    """A property's values are strings: there is nothing to check."""


def property_query(external_id: str) -> list[tuple[str, str]] | None:
    """The query parameters that name a property, or None for an id that names none."""
    pair = ID_PAIR.match(external_id)
    if pair is not None:
        return [("assetId", pair.group(1)), ("propertyId", pair.group(2))]
    if len(external_id) <= MAX_ALIAS and ALIAS.fullmatch(external_id):
        return [("propertyAlias", external_id)]
    return None


def value_of(variant: Any) -> float | None:
    """The number of a SiteWise value.

    Raises:
        StringPropertyError: the value is a string.
    """
    if not isinstance(variant, Mapping):
        return None
    if "stringValue" in variant and variant["stringValue"] is not None:
        raise StringPropertyError
    boolean = variant.get("booleanValue")
    if isinstance(boolean, bool):
        return 1.0 if boolean else 0.0
    for key in ("doubleValue", "integerValue"):
        number = variant.get(key)
        if isinstance(number, int | float) and not isinstance(number, bool):
            return float(number)
    return None


def _instant(timestamp: Any) -> int:
    seconds = timestamp.get("timeInSeconds") if isinstance(timestamp, Mapping) else None
    offset = timestamp.get("offsetInNanos", 0) if isinstance(timestamp, Mapping) else None
    offset = 0 if offset is None else offset
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, int)
        or isinstance(offset, bool)
        or not isinstance(offset, int)
        or not 0 <= offset < SECOND_NS
    ):
        raise ConnectorError(f"{SYSTEM} answered a value without a timestamp", retryable=False)
    return seconds * SECOND_NS + offset


class SiteWiseConnector(Connector):
    """Reads asset properties of AWS IoT SiteWise."""

    type = "sitewise"
    config_model = SiteWiseConfig
    credentials_model = SiteWiseCredentials

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._sender = Sender(SYSTEM, self._config.requests_per_second)
        # Values of one request; an attribute so that the tests page through a small property.
        self.page_rows = PAGE_ROWS
        # The time a request is signed at; an attribute so that the tests sign at a known one.
        self.now: Callable[[], datetime] = lambda: datetime.now(UTC)

    @property
    def _config(self) -> SiteWiseConfig:
        assert isinstance(self.config, SiteWiseConfig)
        return self.config

    @property
    def _credentials(self) -> SiteWiseCredentials | None:
        assert self.credentials is None or isinstance(self.credentials, SiteWiseCredentials)
        return self.credentials

    def _open(self, endpoint: str) -> Any:
        return open_client(endpoint, self._config, self._credentials, self.net, self._sender, self.now)

    async def check(self) -> dict[str, Any]:
        """One `ListTimeSeries` request: the endpoint answers and takes the signature."""
        async with self._open(self._config.api_endpoint) as api:
            await api.get("/timeseries/", [("maxResults", "1")], what="the time series list")
        return {"region": self._config.region}

    async def search(self, query: str, limit: int) -> list[RemotePoint]:
        """Time series whose alias starts with `query` (all of them for an empty one)."""
        prefix = query.strip()
        found: list[RemotePoint] = []
        token: str | None = None
        async with self._open(self._config.api_endpoint) as api:
            while len(found) < limit:
                params = [("maxResults", str(max(1, min(MAX_LIST, limit - len(found)))))]
                if prefix:
                    params.append(("aliasPrefix", prefix))
                if token:
                    params.append(("nextToken", token))
                body = await api.get("/timeseries/", params, what="the time series list")
                summaries = body.get("TimeSeriesSummaries", body.get("timeSeriesSummaries"))
                if not isinstance(summaries, list):
                    raise ConnectorError(f"{SYSTEM} answered the list without summaries", retryable=False)
                for item in summaries:
                    point = self._point(item) if isinstance(item, Mapping) else None
                    if point is not None:
                        found.append(point)
                token = body.get("nextToken") if isinstance(body.get("nextToken"), str) else None
                if not token:
                    break
        return found[:limit]

    @staticmethod
    def _point(item: Mapping[str, Any]) -> RemotePoint | None:
        if item.get("dataType") == "STRING":
            return None
        alias, asset, prop = item.get("alias"), item.get("assetId"), item.get("propertyId")
        description = f"{item['dataType']}" if isinstance(item.get("dataType"), str) else None
        if isinstance(alias, str) and alias:
            return RemotePoint(external_id=alias, name=alias, description=description)
        if isinstance(asset, str) and isinstance(prop, str) and ID_PAIR.match(f"{asset}/{prop}"):
            return RemotePoint(external_id=f"{asset}/{prop}", name=f"{asset}/{prop}", description=description)
        return None

    async def fetch(
        self, points: Sequence[PointRef], start_ns: int, end_ns: int
    ) -> AsyncIterator[FetchedBatch | PointFailure]:
        """The value history of each property in `[start_ns, end_ns)`, token by token."""
        # `startDate` is exclusive and `endDate` inclusive, in whole epoch seconds. A value's
        # instant has an offset in nanoseconds, and the reference does not say whether the
        # bounds are compared with the whole instant or with its second. So the request is one
        # second wider than either reading needs: it starts a second before the second the
        # window starts in (a value at that very second, or in the fraction before the window,
        # is then inside the range either way) and ends at the second the window's end falls
        # in or on. `SeriesRows` drops what lies outside `[start_ns, end_ns)`: at most the
        # values of one second at each end.
        window = [
            ("startDate", str(start_ns // SECOND_NS - 1)),
            ("endDate", str(-(-end_ns // SECOND_NS))),
            ("timeOrdering", "ASCENDING"),
        ]
        async with self._open(self._config.data_endpoint) as data:
            for ref in points:
                named = property_query(ref.external_id)
                if named is None:
                    yield PointFailure(ref.series_id, "neither a property alias nor assetId/propertyId")
                    continue
                rows = SeriesRows(start_ns, end_ns)
                token: str | None = None
                while True:
                    params = [*named, *window, ("maxResults", str(self.page_rows))]
                    if token:
                        params.append(("nextToken", token))
                    try:
                        body = await data.get("/properties/history", params, what=ref.external_id[:100])
                    except SiteWiseNotFoundError as exc:
                        yield PointFailure(ref.series_id, str(exc))
                        break
                    history = body.get("assetPropertyValueHistory")
                    if not isinstance(history, list):
                        raise ConnectorError(f"{SYSTEM} answered without a value history", retryable=False)
                    try:
                        for item in history:
                            if not isinstance(item, Mapping):
                                raise ConnectorError(
                                    f"{SYSTEM} answered a value that is none", retryable=False
                                )
                            quality = QUALITIES.get(str(item.get("quality", "GOOD")), "uncertain")
                            rows.add(_instant(item.get("timestamp")), value_of(item.get("value")), quality)
                    except StringPropertyError:
                        yield PointFailure(ref.series_id, f"a string property: {ref.external_id[:100]}")
                        break
                    table = rows.take()
                    if table is not None:
                        yield FetchedBatch(ref.series_id, table)
                    next_token = body.get("nextToken")
                    if not isinstance(next_token, str) or not next_token:
                        break
                    if next_token == token:
                        raise ConnectorError(
                            f"{SYSTEM} answered a token that does not advance", retryable=False
                        )
                    token = next_token
