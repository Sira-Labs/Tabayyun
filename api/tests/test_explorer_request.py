"""An Explorer request before anything is read (spec 093): its rules, the settings' bounds
and the schema the cache's rows are given."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pyarrow as pa
import pytest
from pydantic import ValidationError

from tabayyun.explorer.runner import BusyError, Limits, QueryRunner, SqlError
from tabayyun.routers import explorer as route
from tabayyun.services import explorer, series_chart
from tabayyun.services.explorer import InvalidError, TableRef
from tabayyun.settings import Settings

START = datetime(2026, 12, 1, tzinfo=UTC)
END = START + timedelta(days=7)
SID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def table(name: str) -> TableRef:
    return TableRef(name, SID)


def test_a_valid_request_becomes_a_query() -> None:
    riyadh = timezone(timedelta(hours=3))
    query = explorer.validate(
        "SELECT 1", [table("a"), TableRef("b_2", SID, "corrected")], START.astimezone(riyadh), END
    )
    assert (query.sql, [t.name for t in query.tables]) == ("SELECT 1", ["a", "b_2"])
    assert query.start_ns == 1_796_083_200 * 10**9 and query.end_ns - query.start_ns == 7 * 86_400 * 10**9


@pytest.mark.parametrize(
    "name",
    ["", "A", "1a", "_a", "a-b", "a b", "a.b", 'a"', "a;b", "ä", "a" * 32, "datafusion", "public"]
    + ["information_schema", "a\n", "select*from"],
)
def test_a_table_name_is_an_identifier_and_not_reserved(name: str) -> None:
    with pytest.raises(InvalidError) as caught:
        explorer.validate("SELECT 1", [table(name)], START, END)
    assert caught.value.code == "explorer_invalid" and caught.value.field == "tables.0.name"


def test_names_counts_and_the_window_are_checked() -> None:
    assert explorer.validate("SELECT 1", [table("a" * 31)], START, END).tables[0].name == "a" * 31
    assert len(explorer.validate("x" * 20_000, [table(f"s{i}") for i in range(8)], START, END).tables) == 8
    cases = [
        ("sql", ("", [table("a")], START, END)),
        ("sql", ("  \n", [table("a")], START, END)),
        ("sql", ("x" * 20_001, [table("a")], START, END)),
        ("sql", ("SELECT '\ud800'", [table("a")], START, END)),
        ("tables", ("SELECT 1", [], START, END)),
        ("tables", ("SELECT 1", [table(f"s{i}") for i in range(9)], START, END)),
        ("tables.1.name", ("SELECT 1", [table("a"), table("a")], START, END)),
        ("end", ("SELECT 1", [table("a")], START, START)),
        ("end", ("SELECT 1", [table("a")], END, START)),
        ("start", ("SELECT 1", [table("a")], START.replace(tzinfo=None), END)),
    ]
    for field, arguments in cases:
        with pytest.raises(InvalidError) as caught:
            explorer.validate(*arguments)
        assert caught.value.field == field, field


def test_the_body_takes_no_other_field_and_no_other_layer() -> None:
    body = {"sql": "SELECT 1", "tables": [{"name": "a", "series_id": str(SID)}]}
    window = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00+03:00"}
    parsed = route.QueryIn.model_validate(body | window)
    assert parsed.tables[0].layer == "raw" and parsed.start.tzinfo is not None
    for broken in (
        body | window | {"timeout_s": 600},
        body | {"start": "2026-12-01T00:00:00", "end": "2026-12-08T00:00:00Z"},
        body | window | {"tables": [{"name": "a", "series_id": str(SID), "layer": "corrected@v1"}]},
        body | window | {"tables": [{"name": "a", "series_id": "not-a-uuid"}]},
        body | window | {"tables": [{"name": "a", "series_id": str(SID), "path": "/etc/passwd"}]},
    ):
        with pytest.raises(ValidationError):
            route.QueryIn.model_validate(broken)


def test_rows_over_the_limit_are_refused() -> None:
    explorer.check_rows(1000, 1000)
    with pytest.raises(explorer.TooManyRowsError) as caught:
        explorer.check_rows(1001, 1000)
    assert caught.value.code == "explorer_too_many_rows" and "1001" in str(caught.value)


def test_cache_rows_get_the_table_schema() -> None:
    batch = pa.record_batch(
        {
            "ts": pa.array([0, 1, 2, 3, 4], pa.timestamp("ns", tz="UTC")),
            "value": pa.array([1.5, float("nan"), 3.0, 4.0, 5.0], pa.float64()),
            "quality": pa.array([0, 1, 2, 3, 9], pa.uint8()),
            "ingest_ts": pa.array([0, 0, 0, 0, 0], pa.timestamp("ns", tz="UTC")),
        }
    )
    made = explorer.as_table(batch)
    assert made.schema == explorer.TABLE_SCHEMA
    assert made.column("value").to_pylist() == [1.5, None, 3.0, 4.0, 5.0]
    assert made.column("quality").to_pylist() == ["good", "uncertain", "bad", "estimated", None]
    assert made.column("ts").cast(pa.int64()).to_pylist() == [0, 1, 2, 3, 4]
    for nothing in (None, batch.slice(0, 0)):
        empty = explorer.as_table(nothing)
        assert empty.schema == explorer.TABLE_SCHEMA and empty.num_rows == 0


def test_settings_defaults_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(Settings.model_fields):
        monkeypatch.delenv(f"TABAYYUN_{name.upper()}", raising=False)
    settings = Settings(_env_file=None)
    assert settings.explorer_enabled is True
    assert settings.explorer_timeout_s == 10
    assert settings.explorer_max_input_rows == 2_000_000
    assert settings.explorer_max_result_rows == 10_000
    assert settings.explorer_memory_mb == 512
    assert settings.explorer_max_concurrent == 2
    made = route.make_runner(settings)
    assert made is not None
    assert (made.limits.timeout_s, made.limits.max_result_rows) == (10.0, 10_000)
    assert (made.limits.memory_mb, made.limits.max_concurrent) == (512, 2)
    assert route.make_runner(Settings(_env_file=None, explorer_enabled=False)) is None
    for field, low, high in (
        ("explorer_timeout_s", 1, 300),
        ("explorer_max_input_rows", 1000, 50_000_000),
        ("explorer_max_result_rows", 1, 100_000),
        ("explorer_memory_mb", 64, 16_384),
        ("explorer_max_concurrent", 1, 16),
    ):
        assert getattr(Settings(_env_file=None, **{field: low}), field) == low
        assert getattr(Settings(_env_file=None, **{field: high}), field) == high
        for outside in (low - 1, high + 1):
            with pytest.raises(ValidationError):
                Settings(_env_file=None, **{field: outside})


SERIES = SimpleNamespace(id=SID, source_id=uuid.UUID("00000000-0000-0000-0000-0000000000aa"))
W0, W1 = 0, 1_000_000  # a window of a million nanoseconds
WRITTEN = datetime(2026, 12, 1, tzinfo=UTC)


class DenseCache:
    """A cache that holds `per_ns` rows in every nanosecond, whatever its coverage says, and
    remembers what was read."""

    def __init__(self, per_ns: float, gate: threading.Event | None = None) -> None:
        self.per_ns, self.gate = per_ns, gate
        self.reads: list[tuple[int, int]] = []
        self.entered = threading.Event()

    def read_series(self, *, source_id: str, series_ids: list[str], start_ns: int, end_ns: int) -> Any:
        self.reads.append((start_ns, end_ns))
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(30)
        n = int((end_ns - start_ns) * self.per_ns)
        ts = pa.array([start_ns + int(i / self.per_ns) for i in range(n)], pa.timestamp("ns", tz="UTC"))
        batch = pa.record_batch(
            {"ts": ts, "value": pa.array([1.0] * n), "quality": pa.array([0] * n, pa.uint8())}
        )
        return {series_ids[0]: batch} if n else {}


def source(name: str, covered_rows: int) -> explorer.Source:
    """A table whose coverage says `covered_rows` rows, spread evenly over the window."""
    ranges = (series_chart.CoverageRange(W0, W1, covered_rows, WRITTEN),)
    return explorer.Source(name, cast(Any, SERIES), None, covered_rows, ranges)


async def test_a_window_denser_than_its_coverage_stops_at_the_slice_that_crosses_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coverage says 4 000 rows, the cache holds 40 000. Read whole, all 40 000 came into
    memory before the count refused them; read in slices, the read stops after two."""
    monkeypatch.setattr(explorer, "READ_SLICE_ROWS", 1000)
    cache = DenseCache(per_ns=0.04)
    with pytest.raises(explorer.TooManyRowsError) as caught:
        await explorer.read_tables(cast(Any, cache), [source("a", 4000)], W0, W1, max_rows=15_000)
    assert cache.reads == [(0, 250_000), (250_000, 500_000)]
    assert caught.value.rows == 20_000
    # The limit is on all tables together: the second table's first slice crosses it.
    cache = DenseCache(per_ns=0.004)
    with pytest.raises(explorer.TooManyRowsError):
        await explorer.read_tables(
            cast(Any, cache), [source("a", 4000), source("b", 4000)], W0, W1, max_rows=4500
        )
    assert len(cache.reads) == 5


async def test_slices_together_are_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    whole = DenseCache(per_ns=0.004)
    [one] = await explorer.read_tables(cast(Any, whole), [source("a", 4000)], W0, W1, max_rows=10_000)
    assert len(whole.reads) == 1 and one.table.num_rows == 4000
    monkeypatch.setattr(explorer, "READ_SLICE_ROWS", 300)
    sliced = DenseCache(per_ns=0.004)
    [many] = await explorer.read_tables(cast(Any, sliced), [source("a", 4000)], W0, W1, max_rows=10_000)
    assert len(sliced.reads) == 14 and sliced.reads[0][0] == W0 and sliced.reads[-1][1] == W1
    assert all(a[1] == b[0] for a, b in zip(sliced.reads, sliced.reads[1:], strict=False))
    assert many.table.schema == explorer.TABLE_SCHEMA and many.table.equals(one.table)
    # No coverage at all: one read of the window, and an empty table.
    bare = DenseCache(per_ns=0)
    [none] = await explorer.read_tables(
        cast(Any, bare), [explorer.Source("a", cast(Any, SERIES), None, 0)], W0, W1, max_rows=10
    )
    assert bare.reads == [(W0, W1)] and none.table.num_rows == 0


async def settled(condition: Callable[[], bool]) -> bool:
    """Whether `condition` came true within two seconds of the loop's time."""
    for _ in range(100):
        if condition():
            return True
        await asyncio.sleep(0.02)
    return condition()


async def test_a_read_nobody_waits_for_keeps_its_place_until_its_thread_returns(tmp_path: Path) -> None:
    """A client that leaves while the cache is read: the request ends at once, the read's
    thread does not. Its place stays taken, so the next request is busy instead of starting
    one more read beside it, and it reads no further slice or table."""
    gate = threading.Event()
    cache = DenseCache(per_ns=0.00001, gate=gate)
    made = QueryRunner(Limits(max_concurrent=1), tmp_root=str(tmp_path))
    query = explorer.Query("SELECT count(*) AS n FROM a", (), W0, W1)
    tables = [source("a", 10), source("b", 10)]

    async def left() -> bool:
        return await asyncio.to_thread(cache.entered.wait, 30)

    began = time.monotonic()
    answer = await explorer.unless_disconnected(
        explorer.run_query(made, cast(Any, cache), tables, query, 1000, {}), left
    )
    assert answer is None and time.monotonic() - began < 5
    assert made.running == 1 and cache.reads == [(W0, W1)]
    with pytest.raises(BusyError):
        await explorer.run_query(made, cast(Any, DenseCache(0.00001)), tables, query, 1000, {})
    assert made.running == 1
    gate.set()
    assert await settled(lambda: made.running == 0)
    # The abandoned read stopped after the slice it was in: table b was never read.
    assert cache.reads == [(W0, W1)]
    seen: dict[str, int] = {}
    read, outcome = await explorer.run_query(made, cast(Any, cache), tables, query, 1000, seen)
    assert outcome.rows == [[10]] and seen == {"input_rows": 20} and made.running == 0
    assert [t.name for t in read] == ["a", "b"]


async def test_a_place_is_given_back_once_whatever_ends_the_query(tmp_path: Path) -> None:
    made = QueryRunner(Limits(max_concurrent=1), tmp_root=str(tmp_path))
    cache = cast(Any, DenseCache(per_ns=0.00001))
    tables = [source("a", 10)]
    with pytest.raises(explorer.TooManyRowsError):
        await explorer.run_query(made, cache, tables, explorer.Query("SELECT 1", (), W0, W1), 5, {})
    assert made.running == 0
    with pytest.raises(SqlError):
        await explorer.run_query(made, cache, tables, explorer.Query("SELECT nothing", (), W0, W1), 99, {})
    assert made.running == 0
    release = made.take()
    release()
    release()
    assert made.running == 0
