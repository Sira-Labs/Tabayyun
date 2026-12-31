"""What an Explorer query reads (spec 093): its validated request, the series behind its
tables, how many rows they hold by coverage, and their rows from the Parquet cache in the
schema the SQL sees.

Running the SQL is `tabayyun.explorer.runner`'s; nothing here touches the SQL but its length.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeVar

import pyarrow as pa
import pyarrow.compute as pc
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.authz.scope import Scope
from tabayyun.db.models import Series
from tabayyun.explorer.runner import ExplorerError, NamedTable, Outcome, QueryRunner
from tabayyun.flight import tickets
from tabayyun.services import corrections, layers, series_chart
from tabayyun.services import series as series_service
from tabayyun.services.cache import CacheRowLimitError, RunCache
from tabayyun.services.timeconv import datetime_to_ns, to_core_ns

MAX_SQL_CHARS = 20_000
MAX_TABLES = 8
TABLE_NAME = re.compile(r"[a-z][a-z0-9_]{0,30}")
# Names DataFusion's own catalog uses: a table of one of them would shadow or confuse it.
RESERVED_NAMES = frozenset({"information_schema", "datafusion", "public"})
RAW = "raw"
CORRECTED = "corrected"
Layer = Literal["raw", "corrected"]
QUALITY_NAMES = ("good", "uncertain", "bad", "estimated")
# What every table of a query looks like to the SQL.
TABLE_SCHEMA = pa.schema(
    [("ts", pa.timestamp("ns", tz="UTC")), ("value", pa.float64()), ("quality", pa.string())]
)
DISCONNECT_POLL_S = 0.25
# Rows, by coverage, of one slice of time a table is read in: the unit after which the rows
# read so far are counted against the limit.
READ_SLICE_ROWS = 250_000
# The row limit of one read of the cache, from the rows a query may still read: the cache
# counts stored rows, so a series uploaded twice has two for each row that is returned.
STORED_PER_ROW = 2
STORED_SLACK = 1000

T = TypeVar("T")
log = structlog.get_logger()


class InvalidError(ExplorerError):
    """A request that breaks a rule of the interface; `field` names where."""

    code = "explorer_invalid"

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field


class TooManyRowsError(ExplorerError):
    """The tables hold more rows in the window than one query may read."""

    code = "explorer_too_many_rows"

    def __init__(self, rows: int, limit: int, *, stored: int | None = None) -> None:
        if stored is None:
            held = f"the tables hold about {rows} rows in this window"
        else:
            # The read was stopped on rows as stored, rewritten timestamps counted each time:
            # the rows after the latest write wins may be fewer, and may even fit.
            held = (
                f"a read was stopped after {stored} stored rows (rows written more than once count each time)"
            )
        super().__init__(f"{held}; the limit is {limit}. Choose a shorter window or fewer series.")
        self.rows = rows
        self.limit = limit


class SeriesNotFoundError(LookupError):
    """A table names a series that is not in the caller's workspace."""


@dataclass(frozen=True)
class TableRef:
    """A table as the request names it: the SQL's name, the series and its layer."""

    name: str
    series_id: uuid.UUID
    layer: Layer = "raw"


@dataclass(frozen=True)
class Query:
    """A validated request: one statement's text, its tables and the window `[start_ns, end_ns)`."""

    sql: str
    tables: tuple[TableRef, ...]
    start_ns: int
    end_ns: int


@dataclass(frozen=True)
class Source:
    """A table that may be read: its series, the corrections its layer lays over the raw
    rows (None reads raw), its rows in the window by coverage and the coverage itself,
    from which the slices of a read are cut."""

    name: str
    series: Series
    overlays: tuple[corrections.Layered, ...] | None
    estimated_rows: int
    ranges: tuple[series_chart.CoverageRange, ...] = ()


def validate(sql: str, tables: Sequence[TableRef], start: datetime, end: datetime) -> Query:
    """The request as a query.

    Raises:
        InvalidError: the SQL's length, the number of tables, a table's name or the window.
    """
    if not sql.strip() or len(sql) > MAX_SQL_CHARS:
        raise InvalidError("sql", f"give 1 to {MAX_SQL_CHARS} characters")
    try:
        sql.encode("utf-8")
    except UnicodeEncodeError as exc:
        # JSON can carry half of a surrogate pair; no text has one.
        raise InvalidError("sql", "not valid Unicode text") from exc
    if not 1 <= len(tables) <= MAX_TABLES:
        raise InvalidError("tables", f"give 1 to {MAX_TABLES} tables")
    seen: set[str] = set()
    for index, table in enumerate(tables):
        field = f"tables.{index}.name"
        if TABLE_NAME.fullmatch(table.name) is None:
            raise InvalidError(field, "a lower-case letter, then up to 30 lower-case letters, digits or _")
        if table.name in RESERVED_NAMES:
            raise InvalidError(field, f"{table.name} is a reserved name")
        if table.name in seen:
            raise InvalidError(field, f"{table.name} is used twice")
        seen.add(table.name)
    if start.tzinfo is None or end.tzinfo is None:
        raise InvalidError("start", "start and end need a time zone")
    try:
        start_ns, end_ns = to_core_ns(datetime_to_ns(start)), to_core_ns(datetime_to_ns(end))
    except OverflowError as exc:
        raise InvalidError("start", "start and end are outside the supported range") from exc
    if end_ns <= start_ns:
        raise InvalidError("end", "end must be later than start")
    return Query(sql=sql, tables=tuple(tables), start_ns=start_ns, end_ns=end_ns)


async def sources(session: AsyncSession, scope: Scope, query: Query) -> list[Source]:
    """The query's tables as what is read for each, found in the scope's workspace. The
    corrected layer is the series' highest approved version, as the chart and Flight read
    it; a series without one reads raw.

    Raises:
        SeriesNotFoundError: a series that is not in the workspace.
    """
    found: list[Source] = []
    for table in query.tables:
        series = await series_service.get_series(session, scope, table.series_id)
        if series is None:
            raise SeriesNotFoundError(table.name)
        overlays: tuple[corrections.Layered, ...] | None = None
        if table.layer == CORRECTED:
            version, _mark = await layers.resolve(session, series.id, layers.parse_layer(layers.LATEST_NAME))
            if version is not None:
                overlays = tuple(
                    await corrections.approved_layers(
                        session, series.id, version, query.start_ns, query.end_ns
                    )
                )
        extent = await series_chart.extent(session, series.id)
        rows = 0 if extent is None else series_chart.estimate_rows(extent, query.start_ns, query.end_ns)
        ranges = () if extent is None else extent.ranges
        found.append(
            Source(name=table.name, series=series, overlays=overlays, estimated_rows=rows, ranges=ranges)
        )
    return found


def check_rows(rows: int, limit: int) -> None:
    """Refuse more input rows than one query may read.

    Raises:
        TooManyRowsError: `rows` exceed `limit`.
    """
    if rows > limit:
        raise TooManyRowsError(rows, limit)


def as_table(batch: pa.RecordBatch | None) -> pa.Table:
    """Rows of the cache in `TABLE_SCHEMA`: NaN is null, the quality code is its name (a
    code that is none of the four is null). No rows give an empty table."""
    if batch is None or batch.num_rows == 0:
        return TABLE_SCHEMA.empty_table()
    value = pc.cast(batch.column("value"), pa.float64())
    code = pc.cast(batch.column("quality"), pa.int32())
    known = pc.and_(pc.greater_equal(code, 0), pc.less(code, len(QUALITY_NAMES)))
    quality = pc.take(pa.array(QUALITY_NAMES, pa.string()), pc.if_else(known, code, None))
    return pa.Table.from_arrays(
        [
            pc.cast(batch.column("ts"), TABLE_SCHEMA.field("ts").type),
            pc.if_else(pc.is_nan(value), None, value),
            quality,
        ],
        schema=TABLE_SCHEMA,
    )


async def _read_slice(
    cache: RunCache, source: Source, start_ns: int, end_ns: int, max_rows: int
) -> pa.RecordBatch | None:
    """One slice of a table's rows, raw or with the corrections that touch the slice. No
    read of the cache it is made of keeps more than `max_rows` stored rows.

    Raises:
        CacheRowLimitError: a read holds more.
    """
    if source.overlays is None:
        return await series_chart.read_window(cache, source.series, start_ns, end_ns, max_rows)
    overlays = [o for o in source.overlays if o.start_ns < end_ns and o.end_ns > start_ns]
    return await corrections.read_composed(cache, source.series, overlays, start_ns, end_ns, max_rows)


async def read_tables(
    cache: RunCache,
    found: Sequence[Source],
    start_ns: int,
    end_ns: int,
    max_rows: int,
    abandoned: Callable[[], bool] = lambda: False,
) -> list[NamedTable]:
    """The tables' rows of `[start_ns, end_ns)`, one series after the other, each in slices
    of time of at most `READ_SLICE_ROWS` rows by its coverage (as Flight reads, spec 091).
    The rows are counted after every slice and before anything is converted, and every read
    of the cache carries a row limit of its own: twice the rows still allowed plus
    `STORED_SLACK`. A slice far denser than its coverage says is therefore refused inside
    the core's reader, which stops decoding and fetching there; its rows never reach Python.
    The factor is for rows stored more than once (a re-upload); a window whose rows were
    written more than about twice over is refused although its rows would fit.

    `abandoned` is asked before each slice; once it says yes nothing more is read and what
    was read is returned (nobody waits for it).

    Raises:
        CacheError: the store cannot be opened or read.
        TooManyRowsError: the rows read so far exceed `max_rows`, or a read was refused by
            its row limit.
    """
    tables: list[NamedTable] = []
    total = 0
    for source in found:
        parts: list[pa.Table] = []
        for lo, hi in tickets.slices(source.ranges, start_ns, end_ns, READ_SLICE_ROWS):
            if abandoned():
                return tables
            # The cache counts rows as stored, a timestamp written twice twice; the rows are
            # counted exactly below, after its latest write has won.
            allowed = STORED_PER_ROW * (max_rows - total) + STORED_SLACK
            try:
                batch = await _read_slice(cache, source, lo, hi, allowed)
            except CacheRowLimitError as exc:
                raise TooManyRowsError(max_rows, max_rows, stored=allowed) from exc
            if batch is None:
                continue
            total += batch.num_rows
            check_rows(total, max_rows)
            parts.append(await asyncio.to_thread(as_table, batch))
        table = pa.concat_tables(parts) if parts else TABLE_SCHEMA.empty_table()
        tables.append(NamedTable(source.name, table))
    return tables


async def run_query(
    runner: QueryRunner,
    cache: RunCache,
    found: Sequence[Source],
    query: Query,
    max_rows: int,
    seen: dict[str, int],
) -> tuple[list[NamedTable], Outcome]:
    """Take a place of the runner, read the tables and run the query; the tables and the
    outcome. `seen` gets `input_rows` once the tables are read.

    The place is given back when the work has ended, not when the caller stops waiting: a
    read of the cache runs in a thread that a cancelled request cannot stop, so a request
    cancelled while it reads keeps its place until that thread has returned (and reads no
    further slice). Otherwise clients that come and go could hold any number of reads.

    Raises:
        BusyError: no place is free.
        CacheError, TooManyRowsError: as `read_tables`.
        ExplorerError: as `QueryRunner.run`.
    """
    release = runner.take()
    gone = False
    reading = asyncio.ensure_future(
        read_tables(cache, found, query.start_ns, query.end_ns, max_rows, lambda: gone)
    )
    try:
        tables = await asyncio.shield(reading)
        seen["input_rows"] = sum(t.table.num_rows for t in tables)
        return tables, await runner.run(query.sql, tables)
    finally:
        if reading.done():
            release()
        else:
            gone = True
            reading.add_done_callback(lambda done: _abandoned(done, release))


def _abandoned(reading: asyncio.Future[list[NamedTable]], release: Callable[[], None]) -> None:
    """The end of a read nobody waits for any more: its place is free, its error is logged."""
    release()
    if not reading.cancelled() and reading.exception() is not None:
        log.info("explorer.abandoned_read_failed", error=type(reading.exception()).__name__)


async def unless_disconnected(work: Awaitable[T], is_disconnected: Callable[[], Awaitable[bool]]) -> T | None:
    """The result of `work`, or None when the client went away first: `work` is cancelled
    then, which kills a running query (`QueryRunner.run`). The app's middleware is plain
    ASGI, so nothing else cancels a handler whose client is gone."""
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=DISCONNECT_POLL_S)
            if not task.done() and await is_disconnected():
                return None
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
