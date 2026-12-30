"""The `clickhouse` connector (spec 092): observations from a "long" ClickHouse table.

External ids are the values of the table's point column, as text. One fetch call asks once
which of its points the table knows at all (one `IN` query; the others are point failures),
then reads the rows of the known points in the window ordered by point and time, in pages of
`page_rows` rows. A page starts after the last row of the page before (keyset on point and
time), so a page boundary inside a point loses and repeats nothing. Two rows of one point at
one instant are one observation: the first the server answers is kept.

Quality: without a quality column every row is `good`; with one, its value as text is looked
up in `quality_map`, and a value the map does not have is `uncertain`. A row without a value
is null and `bad` either way.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pyarrow as pa

from tabayyun.connectors.base import Connector, FetchedBatch, Limits, PointFailure, PointRef, RemotePoint
from tabayyun.connectors.clickhouse.client import SYSTEM, ClickHouseClient, open_client
from tabayyun.connectors.clickhouse.config import ClickHouseConfig, ClickHouseCredentials
from tabayyun.connectors.clickhouse.sql import Statements, array_param, string_param
from tabayyun.connectors.errors import ConnectorError
from tabayyun.connectors.http import Sender
from tabayyun.connectors.rows import SeriesRows

PAGE_ROWS = 100_000
WRAPPER = re.compile(r"^(?:Nullable|LowCardinality)\((.*)\)$")
TIMESTAMP_TYPE = re.compile(r"^(?:DateTime|DateTime32|DateTime64)(?:\(.*\))?$")
NUMERIC_TYPE = re.compile(
    r"^(?:U?Int(?:8|16|32|64|128|256)|Float(?:32|64)|Decimal(?:32|64|128|256)?\(.*\)|Bool)$"
)
POINT_TYPE = re.compile(r"^String$")


def bare_type(type_name: str) -> str:
    """A column type without `Nullable(...)` and `LowCardinality(...)` around it."""
    name = type_name.strip()
    while (match := WRAPPER.match(name)) is not None:
        name = match.group(1).strip()
    return name


def _column(table: pa.Table, index: int) -> pa.ChunkedArray:
    if index >= table.num_columns:
        raise ConnectorError(f"{SYSTEM} answered fewer columns than asked for", retryable=False)
    return table.column(index)


def _texts(table: pa.Table, index: int) -> list[str | None]:
    """A column of an answer as text: ClickHouse sends strings as utf8, as binary on older
    servers and as a dictionary for `LowCardinality`."""
    out: list[str | None] = []
    for value in _column(table, index).to_pylist():
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if value is not None and not isinstance(value, str):
            raise ConnectorError(f"{SYSTEM} answered a number where text was asked for", retryable=False)
        out.append(value)
    return out


def _numbers(table: pa.Table, index: int, kind: pa.DataType) -> list[Any]:
    try:
        values: list[Any] = _column(table, index).cast(kind).to_pylist()
    except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
        raise ConnectorError(
            f"{SYSTEM} answered a column in another type than asked for", retryable=False
        ) from None
    return values


class ClickHouseConnector(Connector):
    """Reads a table of observations over ClickHouse's HTTP interface."""

    type = "clickhouse"
    config_model = ClickHouseConfig
    credentials_model = ClickHouseCredentials

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._statements = Statements.of(self._config)
        self._sender = Sender(SYSTEM, self._config.requests_per_second)
        # Rows of one page; an attribute so that the tests page through a small table.
        self.page_rows = PAGE_ROWS

    @property
    def _config(self) -> ClickHouseConfig:
        assert isinstance(self.config, ClickHouseConfig)
        return self.config

    @property
    def _credentials(self) -> ClickHouseCredentials | None:
        assert self.credentials is None or isinstance(self.credentials, ClickHouseCredentials)
        return self.credentials

    def _open(self) -> Any:
        return open_client(self._config, self._credentials, self.net, self._sender)

    def limits(self) -> Limits:
        """The config's limits: one call is one `IN` list and its pages."""
        return Limits.of(self._config)

    async def check(self) -> dict[str, Any]:
        """`SELECT 1`, then the table's columns and their types; names the server version.

        Raises:
            ConnectorError: the table or a column is missing, or a column has a type the
                connector cannot read (not retryable); or the server cannot be reached.
        """
        cfg = self._config
        async with self._open() as ch:
            ping = await ch.query(self._statements.ping, what="ping")
            if ping is None or ping.num_rows != 1:
                raise ConnectorError(f"{SYSTEM} answered the ping without a row", retryable=False)
            version = _texts(ping, 1)[0]
            columns = await ch.query(
                self._statements.columns,
                {"database": string_param(cfg.database), "table": string_param(cfg.table)},
                what="table columns",
            )
        types: dict[str, str] = {}
        if columns is not None:
            names, kinds = _texts(columns, 0), _texts(columns, 1)
            types = {n: k for n, k in zip(names, kinds, strict=True) if n is not None and k is not None}
        if not types:
            raise ConnectorError(f"table not found: {cfg.database}.{cfg.table}", retryable=False)
        wanted = [
            (cfg.point_column, POINT_TYPE, "String"),
            (cfg.ts_column, TIMESTAMP_TYPE, "DateTime or DateTime64"),
            (cfg.value_column, NUMERIC_TYPE, "a number"),
        ]
        if cfg.quality_column is not None:
            wanted.append((cfg.quality_column, re.compile(r".+"), "anything"))
        for column, pattern, expected in wanted:
            if column not in types:
                raise ConnectorError(f"column not found: {column}", retryable=False)
            if not pattern.match(bare_type(types[column])):
                raise ConnectorError(
                    f"column {column} is {types[column][:60]}, expected {expected}", retryable=False
                )
        return {"version": version, "columns": {c: types[c] for c, _, _ in wanted}}

    async def search(self, query: str, limit: int) -> list[RemotePoint]:
        """Distinct values of the point column that contain `query` (case-insensitive)."""
        async with self._open() as ch:
            table = await ch.query(
                self._statements.search,
                {"query": string_param(query.strip()), "limit": str(max(1, limit))},
                what="point search",
            )
        if table is None:
            return []
        found = [RemotePoint(external_id=p, name=p) for p in _texts(table, 0) if p]
        return found[:limit]

    async def _known(self, ch: ClickHouseClient, ids: Sequence[str]) -> set[str]:
        table = await ch.query(self._statements.exists, {"points": array_param(ids)}, what="point lookup")
        return set() if table is None else {p for p in _texts(table, 0) if p is not None}

    def _quality(self, raw: str | None) -> str:
        if self._config.quality_column is None:
            return "good"
        mapping = self._config.quality_map or {}
        return mapping.get(raw, "uncertain") if raw is not None else "uncertain"

    async def fetch(
        self, points: Sequence[PointRef], start_ns: int, end_ns: int
    ) -> AsyncIterator[FetchedBatch | PointFailure]:
        """Rows of the points in `[start_ns, end_ns)`, page by page in point and time order."""
        if not points:
            return
        refs: dict[str, list[PointRef]] = {}
        for ref in points:
            refs.setdefault(ref.external_id, []).append(ref)
        has_quality = self._config.quality_column is not None
        async with self._open() as ch:
            known = await self._known(ch, list(refs))
            for external_id, same in refs.items():
                if external_id not in known:
                    for ref in same:
                        yield PointFailure(
                            ref.series_id, f"no rows for this point in the table: {external_id[:100]}"
                        )
            ids = sorted(known & set(refs))
            if not ids:
                return
            collectors = {external_id: SeriesRows(start_ns, end_ns) for external_id in ids}
            window = {"points": array_param(ids), "start_ns": str(start_ns), "end_ns": str(end_ns)}
            after: tuple[str, int] | None = None
            while True:
                params = {**window, "limit": str(self.page_rows)}
                statement = self._statements.page_first
                if after is not None:
                    statement = self._statements.page_next
                    params.update(after_point=string_param(after[0]), after_ns=str(after[1]))
                page = await ch.query(statement, params, what="observations")
                if page is None or page.num_rows == 0:
                    return
                names = _texts(page, 0)
                stamps = _numbers(page, 1, pa.int64())
                values = _numbers(page, 2, pa.float64())
                qualities = _texts(page, 3) if has_quality else [None] * page.num_rows
                seen: list[str] = []
                for name, ts, value, quality in zip(names, stamps, values, qualities, strict=True):
                    if name is None or ts is None or name not in collectors:
                        raise ConnectorError(
                            f"{SYSTEM} answered a row that was not asked for", retryable=False
                        )
                    if not seen or seen[-1] != name:
                        seen.append(name)
                    collectors[name].add(ts, value, self._quality(quality))
                for name in seen:
                    table = collectors[name].take()
                    if table is not None:
                        for ref in refs[name]:
                            yield FetchedBatch(ref.series_id, table)
                if page.num_rows < self.page_rows:
                    return
                last = page.num_rows - 1
                assert names[last] is not None and stamps[last] is not None
                after = (names[last], stamps[last])
