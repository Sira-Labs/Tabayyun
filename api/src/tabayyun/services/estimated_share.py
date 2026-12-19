"""Monthly estimated share of a meter's interval series (spec 058).

A meter is a ``metering`` series group (ADR-0021); its ``interval`` member is the series
reported. Months are calendar months of the workspace's timezone: a local month runs from the
first instant of its first local date to that of the next month's, so a zone whose midnight is
skipped or repeated (Africa/Cairo, 24 April 2026) still has one boundary. The samples counted
are those of a cache batch: all rows of a month as ``intervals``, those whose quality is
``estimated`` as ``estimated``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.compute as pc

# The cache's quality code for `estimated` (the core's `Quality::Estimated`, as_u8).
ESTIMATED_CODE = 3


@dataclass(frozen=True)
class Month:
    """One local calendar month: its name (`YYYY-MM`) and its bounds in ns since the epoch."""

    month: str
    start_ns: int
    end_ns: int


@dataclass(frozen=True)
class MonthCount:
    """Samples of a month and how many of them are estimated."""

    month: str
    intervals: int
    estimated: int

    @property
    def share(self) -> float:
        """Estimated samples as a fraction of the month's intervals."""
        return self.estimated / self.intervals


def _first_instant_ns(tz: ZoneInfo, day: date) -> int:
    """First instant (ns since the epoch) whose local date in `tz` is `day`.

    Binary search over UTC seconds in ±18 h around the date's UTC midnight, which holds the
    start for every offset in use (-12 h to +14 h). The same rule as the core's check 5
    (`local_day_start_ns`, spec 058).
    """
    midnight_utc = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
    lo, hi = midnight_utc - 18 * 3600, midnight_utc + 18 * 3600
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if datetime.fromtimestamp(mid, tz=UTC).astimezone(tz).date() >= day:
            hi = mid
        else:
            lo = mid
    return hi * 1_000_000_000


def month_bounds(year: int, timezone: str) -> list[Month]:
    """The twelve local calendar months of `year` in an IANA `timezone`, in order."""
    tz = ZoneInfo(timezone)
    starts = [_first_instant_ns(tz, date(year, month, 1)) for month in range(1, 13)]
    starts.append(_first_instant_ns(tz, date(year + 1, 1, 1)))
    return [
        Month(f"{year:04d}-{month:02d}", starts[index], starts[index + 1])
        for index, month in enumerate(range(1, 13))
    ]


def year_window(year: int, timezone: str) -> tuple[int, int]:
    """`[start, end)` in ns of the local year: the first instant of 1 January to the next."""
    tz = ZoneInfo(timezone)
    return (
        _first_instant_ns(tz, date(year, 1, 1)),
        _first_instant_ns(tz, date(year + 1, 1, 1)),
    )


def current_year(timezone: str) -> int:
    """The calendar year a request without `year` is answered for: the now of the zone."""
    return datetime.now(UTC).astimezone(ZoneInfo(timezone)).year


def monthly_counts(batch: pa.RecordBatch | None, months: Sequence[Month]) -> list[MonthCount]:
    """Per month with at least one row: the interval count and the estimated count.

    `batch` carries the cache columns `ts` (ns since the epoch) and `quality` (the core's
    code); None (no rows in the window) gives an empty list.
    """
    if batch is None or batch.num_rows == 0:
        return []
    ts = batch.column("ts").cast(pa.int64())
    quality = batch.column("quality").cast(pa.int8())
    out: list[MonthCount] = []
    for month in months:
        inside = pc.and_(pc.greater_equal(ts, month.start_ns), pc.less(ts, month.end_ns))
        intervals = int(pc.sum(pc.cast(inside, pa.int64())).as_py() or 0)
        if intervals == 0:
            continue
        estimated = int(
            pc.sum(pc.cast(pc.and_(inside, pc.equal(quality, ESTIMATED_CODE)), pa.int64())).as_py() or 0
        )
        out.append(MonthCount(month.month, intervals, estimated))
    return out
