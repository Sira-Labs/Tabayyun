"""The `cognite` connector (spec 092): numeric time series of a Cognite Data Fusion project.

External ids are the time series' `externalId`. One fetch call reads its points with
`POST timeseries/data/list`, at most `MAX_ITEMS` time series a request, and follows each
item's `nextCursor` until it has none. The request's `limit` counts per item, and CDF's
ceiling of raw datapoints counts for the whole request, so the limit of a request is
`page_rows` divided by its number of items.

Datapoints carry milliseconds, here nanoseconds. `includeStatus`, `ignoreBadDataPoints` and
`treatUncertainAsBad` are set in every item of every request, also those that continue from a
cursor. With `includeStatus` every datapoint that is
not good carries its status: the two severity bits of its code (as in OPC UA), or else the
start of its symbol, give `good`, `uncertain` or `bad`; a status that is neither is
`uncertain`. Bad datapoints are asked for (`ignoreBadDataPoints: false`) and uncertain ones
kept as uncertain (`treatUncertainAsBad: false`); one without a number is null and `bad`.
A string time series and an id CDF does not know (`ignoreUnknownIds`) are point failures.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from tabayyun.connectors.base import (
    Connector,
    FetchedBatch,
    Limits,
    PointDescription,
    PointFailure,
    PointMetadata,
    PointRef,
    RemotePoint,
)
from tabayyun.connectors.cognite.client import SYSTEM, CogniteClient, TokenSource, open_client
from tabayyun.connectors.cognite.config import MAX_ITEMS, CogniteConfig, CogniteCredentials
from tabayyun.connectors.errors import ConnectorError
from tabayyun.connectors.http import Sender
from tabayyun.connectors.rows import SeriesRows

# Raw datapoints one request may return, over all of its items.
PAGE_ROWS = 100_000
MS_NS = 1_000_000
# CDF's defaults leave the status out, drop bad datapoints and count uncertain ones as bad.
STATUS_OPTIONS = {"includeStatus": True, "ignoreBadDataPoints": False, "treatUncertainAsBad": False}
MAX_EXTERNAL_ID = 255
MAX_SEARCH = 1000
MAX_BY_IDS = 1000


def quality_of(status: Any) -> str:
    """The quality a datapoint's `status` stands for; a datapoint without one is good."""
    if status is None:
        return "good"
    if isinstance(status, Mapping):
        code = status.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code >= 0:
            return ("good", "uncertain", "bad", "bad")[(code >> 30) & 3]
        symbol = status.get("symbol")
        if isinstance(symbol, str):
            for prefix in ("Good", "Uncertain", "Bad"):
                if symbol.startswith(prefix):
                    return prefix.lower()
    return "uncertain"


def _number(value: Any) -> float | None:
    """A datapoint's value as a float; None for none, and for `"NaN"` and other text."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _items(body: Mapping[str, Any], what: str) -> list[Mapping[str, Any]]:
    items = body.get("items")
    if not isinstance(items, list) or not all(isinstance(i, Mapping) for i in items):
        raise ConnectorError(f"{SYSTEM} answered {what} without items", retryable=False)
    return items


def _text(value: Any) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    return text or None


def usable_id(external_id: str) -> bool:
    """Whether a point's id can be a CDF `externalId`."""
    return 0 < len(external_id) <= MAX_EXTERNAL_ID and "\0" not in external_id


class CogniteConnector(Connector):
    """Reads time series of a CDF project through its REST API."""

    type = "cognite"
    config_model = CogniteConfig
    credentials_model = CogniteCredentials

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._sender = Sender(SYSTEM, self._config.requests_per_second)
        creds = self._credentials
        self._tokens = TokenSource(self._config, creds, self.net, self._sender) if creds is not None else None
        # Datapoints of one request; an attribute so that the tests page through a small series.
        self.page_rows = PAGE_ROWS

    @property
    def _config(self) -> CogniteConfig:
        assert isinstance(self.config, CogniteConfig)
        return self.config

    @property
    def _credentials(self) -> CogniteCredentials | None:
        assert self.credentials is None or isinstance(self.credentials, CogniteCredentials)
        return self.credentials

    def _open(self) -> Any:
        return open_client(self._config, self._credentials, self.net, self._tokens, self._sender)

    def limits(self) -> Limits:
        """The config's limits, with at most `MAX_ITEMS` points a call."""
        return Limits.of(self._config).within(
            Limits(MAX_ITEMS, self._config.max_span_s * 1_000_000_000, self._config.requests_per_second)
        )

    async def check(self) -> dict[str, Any]:
        """A token, then one time series of the project."""
        async with self._open() as cdf:
            _items(await cdf.get("timeseries", {"limit": 1}, what="the time series list"), "the list")
        return {"project": self._config.project}

    async def search(self, query: str, limit: int) -> list[RemotePoint]:
        """Numeric time series with an `externalId` whose name or description matches."""
        size = max(1, min(limit, MAX_SEARCH))
        query = query.strip()
        async with self._open() as cdf:
            if query:
                body = await cdf.post(
                    "timeseries/search", {"search": {"query": query}, "limit": size}, what="the search"
                )
            else:
                body = await cdf.get("timeseries", {"limit": size}, what="the time series list")
        found: list[RemotePoint] = []
        for item in _items(body, "the search"):
            external_id = item.get("externalId")
            if not isinstance(external_id, str) or not usable_id(external_id) or item.get("isString"):
                continue
            found.append(
                RemotePoint(
                    external_id=external_id,
                    name=_text(item.get("name")) or external_id,
                    unit=_text(item.get("unit")),
                    description=_text(item.get("description")),
                )
            )
        return found[:limit]

    async def describe(self, points: Sequence[PointRef]) -> list[PointDescription]:
        """Unit, description, the asset's id and the metadata object of each time series."""
        ids = list(dict.fromkeys(p.external_id for p in points if usable_id(p.external_id)))
        known: dict[str, Mapping[str, Any]] = {}
        async with self._open() as cdf:
            for lo in range(0, len(ids), MAX_BY_IDS):
                body = await cdf.post(
                    "timeseries/byids",
                    {
                        "items": [{"externalId": i} for i in ids[lo : lo + MAX_BY_IDS]],
                        "ignoreUnknownIds": True,
                    },
                    what="the time series lookup",
                )
                for item in _items(body, "the lookup"):
                    if isinstance(item.get("externalId"), str):
                        known[item["externalId"]] = item
        out: list[PointDescription] = []
        for ref in points:
            found = known.get(ref.external_id)
            if found is None:
                out.append(
                    PointDescription(ref.series_id, None, error=f"not found in CDF: {ref.external_id[:100]}")
                )
                continue
            extra: dict[str, Any] = {}
            if isinstance(found.get("assetId"), int):
                extra["asset_id"] = found["assetId"]
            if isinstance(found.get("metadata"), Mapping):
                extra["metadata"] = {str(k): str(v) for k, v in found["metadata"].items()}
            out.append(
                PointDescription(
                    ref.series_id,
                    PointMetadata(
                        unit=_text(found.get("unit")),
                        description=_text(found.get("description")),
                        extra=extra,
                    ),
                )
            )
        return out

    async def fetch(
        self, points: Sequence[PointRef], start_ns: int, end_ns: int
    ) -> AsyncIterator[FetchedBatch | PointFailure]:
        """Datapoints of each time series in `[start_ns, end_ns)`, cursor by cursor."""
        refs: dict[str, list[PointRef]] = {}
        for ref in points:
            if not usable_id(ref.external_id):
                yield PointFailure(ref.series_id, "not a CDF external id")
                continue
            refs.setdefault(ref.external_id, []).append(ref)
        if not refs:
            return
        # CDF's `end` is exclusive and both bounds are whole milliseconds.
        window = {"start": start_ns // MS_NS, "end": -(-end_ns // MS_NS)}
        cursors: dict[str, str | None] = dict.fromkeys(refs)
        collectors = {external_id: SeriesRows(start_ns, end_ns) for external_id in refs}
        async with self._open() as cdf:
            while cursors:
                asked = dict(list(cursors.items())[:MAX_ITEMS])
                for item in await self._page(cdf, asked, window):
                    external_id = item.get("externalId")
                    if not isinstance(external_id, str) or external_id not in asked:
                        raise ConnectorError(
                            f"{SYSTEM} answered a time series that was not asked for", retryable=False
                        )
                    if item.get("isString"):
                        del asked[external_id], cursors[external_id]
                        for ref in refs[external_id]:
                            yield PointFailure(ref.series_id, f"a string time series: {external_id[:100]}")
                        continue
                    rows = collectors[external_id]
                    datapoints = item.get("datapoints")
                    if not isinstance(datapoints, list):
                        raise ConnectorError(f"{SYSTEM} answered without datapoints", retryable=False)
                    for point in datapoints:
                        stamp = point.get("timestamp") if isinstance(point, Mapping) else None
                        if isinstance(stamp, bool) or not isinstance(stamp, int):
                            raise ConnectorError(
                                f"{SYSTEM} answered a datapoint without a timestamp", retryable=False
                            )
                        rows.add(stamp * MS_NS, _number(point.get("value")), quality_of(point.get("status")))
                    table = rows.take()
                    if table is not None:
                        for ref in refs[external_id]:
                            yield FetchedBatch(ref.series_id, table)
                    cursor = item.get("nextCursor")
                    if isinstance(cursor, str) and cursor:
                        if cursor == asked[external_id] or not datapoints:
                            raise ConnectorError(
                                f"{SYSTEM} answered a cursor that does not advance", retryable=False
                            )
                        cursors[external_id] = cursor
                    else:
                        del cursors[external_id]
                    del asked[external_id]
                # What CDF left out of its answer it does not know (`ignoreUnknownIds`).
                for external_id in asked:
                    del cursors[external_id]
                    for ref in refs[external_id]:
                        yield PointFailure(ref.series_id, f"not found in CDF: {external_id[:100]}")

    async def _page(
        self, cdf: CogniteClient, asked: Mapping[str, str | None], window: Mapping[str, int]
    ) -> list[Mapping[str, Any]]:
        # The status options are fields of a query item (a top-level value is only the
        # default of items that omit it), so every item carries them, on every page.
        items = [
            {"externalId": external_id, **STATUS_OPTIONS, **({"cursor": cursor} if cursor else {})}
            for external_id, cursor in asked.items()
        ]
        body = await cdf.post(
            "timeseries/data/list",
            {
                "items": items,
                **window,
                "limit": max(1, self.page_rows // len(items)),
                "ignoreUnknownIds": True,
            },
            what="datapoints",
        )
        return _items(body, "datapoints")
