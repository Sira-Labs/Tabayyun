"""Rows of one series on their way into a `FetchedBatch` (spec 092).

A connector adds the observations of one point as it reads them, page by page, and takes a
table after each page. The collector keeps what the contract of the framework asks of every
batch: timestamps inside the window, in time order, none twice (the first row of a timestamp
is kept), a value that is a finite number or null (NaN, as everywhere in Tabayyun), and a row
without a value has the quality `bad`, as a PI value without a number has (spec 022).
"""

from __future__ import annotations

import math

import pyarrow as pa

from tabayyun.connectors.base import BATCH_SCHEMA
from tabayyun.connectors.errors import ConnectorError


class SeriesRows:
    """The rows of one point within `[start_ns, end_ns)`, across the pages of one call."""

    def __init__(self, start_ns: int, end_ns: int) -> None:
        self._start_ns = start_ns
        self._end_ns = end_ns
        self._last: int | None = None
        self._ts: list[int] = []
        self._value: list[float] = []
        self._quality: list[str] = []

    def add(self, ts_ns: int, value: float | None, quality: str) -> None:
        """One observation; outside the window or at a timestamp already seen it is dropped.

        Raises:
            ConnectorError: the system answered rows out of time order (not retryable).
        """
        if not self._start_ns <= ts_ns < self._end_ns:
            return
        if self._last is not None:
            if ts_ns == self._last:
                return
            if ts_ns < self._last:
                raise ConnectorError("the system answered rows out of time order", retryable=False)
        self._last = ts_ns
        self._ts.append(ts_ns)
        if value is None or not math.isfinite(value):
            self._value.append(math.nan)
            self._quality.append("bad")
        else:
            self._value.append(value)
            self._quality.append(quality)

    def take(self) -> pa.Table | None:
        """The rows added since the last take as a `BATCH_SCHEMA` table, or None without any."""
        if not self._ts:
            return None
        table = pa.Table.from_arrays(
            [
                pa.array(self._ts, pa.int64()),
                pa.array(self._value, pa.float64()),
                pa.array(self._quality, pa.string()),
            ],
            schema=BATCH_SCHEMA,
        )
        self._ts, self._value, self._quality = [], [], []
        return table
