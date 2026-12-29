"""The Flight service without a database (spec 091): tickets and descriptors, the slices a
window is read in, the stream's batches, the loop thread, and the settings that decide
whether the service may start."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from dataclasses import dataclass

import pyarrow as pa
import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from tabayyun.flight import service, tickets
from tabayyun.flight.bridge import LoopThread
from tabayyun.services import series_chart
from tabayyun.services.timeconv import CORE_NS_MAX
from tabayyun.settings import Settings

SERIES = uuid.UUID("00000000-0000-0000-0000-00000000a001")
DAY = 86_400 * 10**9


def ticket(**fields: object) -> bytes:
    return json.dumps({"series_id": str(SERIES)} | fields).encode()


def test_a_ticket_names_a_series_a_window_and_a_layer():
    assert tickets.parse_ticket(ticket()) == tickets.Ticket(series_id=SERIES)
    full = tickets.parse_ticket(ticket(**{"from": 10, "to": 20, "layer": "corrected"}))
    assert full == tickets.Ticket(series_id=SERIES, start_ns=10, end_ns=20, layer="corrected")
    assert tickets.parse_ticket(ticket(**{"from": -5})).start_ns == -5
    assert tickets.parse_ticket(ticket(to=7, layer="raw")) == tickets.Ticket(SERIES, None, 7, "raw")
    # Null is "not given", as leaving the field out.
    assert tickets.parse_ticket(ticket(**{"from": None, "to": None})) == tickets.Ticket(series_id=SERIES)
    for made in (tickets.Ticket(SERIES), full, tickets.Ticket(SERIES, None, 7)):
        assert tickets.parse_ticket(tickets.encode_ticket(made)) == made
    assert json.loads(tickets.encode_ticket(tickets.Ticket(SERIES))) == {
        "series_id": str(SERIES),
        "layer": "raw",
    }


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        b"[]",
        b'"text"',
        b"{}",
        json.dumps({"series_id": "nope"}).encode(),
        json.dumps({"series_id": 7}).encode(),
        ticket(layer="corrected@v2"),
        ticket(layer=None),
        ticket(**{"from": "2026-01-01"}),
        ticket(**{"from": 1.5}),
        ticket(**{"from": True}),
        ticket(**{"to": 2**63}),
        ticket(**{"from": 20, "to": 20}),
        ticket(**{"from": 21, "to": 20}),
        ticket(extra=1),
        ticket(pad="x" * 2000),
        b"[" * 100_000,
    ],
)
def test_a_ticket_that_is_not_this_json_is_refused(raw):
    with pytest.raises(tickets.TicketError):
        tickets.parse_ticket(raw)


def test_the_end_of_time_is_the_one_instant_equal_ends_keep():
    """The core's end of time is included as a range end (a sample at `i64::MAX` belongs to
    the window), so `from == to == CORE_NS_MAX` is that instant; equal ends below it are empty."""
    last = CORE_NS_MAX
    assert not tickets.is_empty(last, last) and tickets.is_empty(last - 1, last - 1)
    assert tickets.is_empty(5, 5) and tickets.is_empty(6, 5) and not tickets.is_empty(5, 6)
    kept = tickets.parse_ticket(ticket(**{"from": last, "to": last}))
    assert (kept.start_ns, kept.end_ns) == (last, last)
    with pytest.raises(tickets.TicketError):
        tickets.parse_ticket(ticket(**{"from": last - 1, "to": last - 1}))
    assert list(tickets.slices([Range(0, DAY, 100)], last, last, 1000)) == [(last, last)]
    assert list(tickets.slices([], last - 1, last - 1, 1000)) == []
    assert list(tickets.slices([], last - 1, last, 1000)) == [(last - 1, last)]
    opened = service.Opened(series=None, start_ns=last, end_ns=last, version=None, ranges=())  # type: ignore[arg-type]
    assert not opened.empty
    assert service.Opened(series=None, start_ns=7, end_ns=7, version=None, ranges=()).empty  # type: ignore[arg-type]


def test_a_stream_whose_client_is_gone_reads_no_further_slice():
    """Before each slice is read the stream asks whether the call was cancelled: it then
    ends, gives its slot back and reads nothing more."""
    from tabayyun.flight import server as flight_server

    read: list[tuple[int, int]] = []

    class Reader:
        async def read_slice(self, caller, opened, start_ns, end_ns):
            read.append((start_ns, end_ns))
            return None  # sparse data: no rows in any slice

    class Server:
        reader = Reader()
        slice_rows = 10
        released = 0

        def run(self, coro):
            return asyncio.run(coro)

        def release(self) -> None:
            self.released += 1

    class Context:
        calls = 0
        gone_after = 3

        def is_cancelled(self) -> bool:
            self.calls += 1
            return self.calls > self.gone_after

    series = type("Series", (), {"id": SERIES})()
    opened = service.Opened(
        series=series,
        start_ns=0,
        end_ns=DAY,
        version=None,
        ranges=(Range(0, DAY, 1000),),  # type: ignore[arg-type]
    )
    caller = service.Caller(SERIES, SERIES, SERIES, SERIES, "viewer")
    fake, context = Server(), Context()
    stream = flight_server._Stream(fake, caller, opened, "raw", context)  # type: ignore[arg-type]  # noqa: SLF001
    with capture_logs() as logged, pytest.raises(StopIteration):
        next(stream)
    # Three slices were read while the client was there, none of the ninety-seven after.
    assert len(read) == 3 and fake.released == 1
    [line] = [e for e in logged if e["event"] == "flight.get"]
    assert (line["outcome"], line["rows"]) == ("cancelled", 0)
    with pytest.raises(StopIteration):
        next(stream)
    stream.close("ok")
    assert fake.released == 1 and len(read) == 3


def test_a_descriptor_is_a_path_of_one_series_id():
    assert tickets.series_of_path([str(SERIES).encode()]) == SERIES
    assert tickets.series_of_path([str(SERIES)]) == SERIES
    for bad in (None, [], [b"a", b"b"], [b"nope"], [b"\xff"]):
        with pytest.raises(tickets.TicketError):
            tickets.series_of_path(bad)


@dataclass(frozen=True)
class Range:
    start_ns: int
    end_ns: int
    rows: int


def estimate(ranges: list[Range], start: int, end: int) -> int:
    """Rows of a window by the coverage, as the chart route counts them."""
    extent = series_chart.Extent(
        start_ns=min(r.start_ns for r in ranges),
        end_ns=max(r.end_ns for r in ranges),
        rows=sum(r.rows for r in ranges),
        ranges=tuple(ranges),  # type: ignore[arg-type]
    )
    return series_chart.estimate_rows(extent, start, end)


@pytest.mark.parametrize(
    ("ranges", "window", "slice_rows"),
    [
        ([Range(0, DAY, 86_400)], (0, DAY), 10_000),
        ([Range(0, DAY, 86_400)], (DAY // 3, DAY // 2), 1000),
        ([Range(0, DAY, 100), Range(DAY, 2 * DAY, 1_000_000)], (0, 2 * DAY), 50_000),
        # Overlapping writes add up; a gap in the coverage costs nothing.
        (
            [Range(0, DAY, 5000), Range(DAY // 2, DAY, 5000), Range(3 * DAY, 4 * DAY, 9000)],
            (-DAY, 5 * DAY),
            1000,
        ),
        ([Range(0, 10_000, 1_000_000)], (0, 10_000), 1000),
        ([Range(0, DAY, 10)], (0, DAY), 1_000_000),
    ],
)
def test_slices_cover_the_window_within_the_row_limit(ranges, window, slice_rows):
    start, end = window
    found = list(tickets.slices(ranges, start, end, slice_rows))
    # In order, touching, and together the window exactly.
    assert found[0][0] == start and found[-1][1] == end
    assert all(lo < hi for lo, hi in found)
    assert all(a[1] == b[0] for a, b in zip(found, found[1:], strict=False))
    # No slice holds more than the limit by the coverage (one row of rounding per range end).
    assert max(estimate(ranges, lo, hi) for lo, hi in found) <= slice_rows + len(ranges)
    # And no more slices than the rows need.
    assert len(found) <= estimate(ranges, start, end) // slice_rows + 2 * len(ranges) + 1


def test_a_nanosecond_is_the_shortest_slice():
    """Where one nanosecond holds more rows than the limit by the coverage, the slices are
    single nanoseconds: time cannot be cut finer."""
    found = list(tickets.slices([Range(0, 10, 1_000_000)], 0, 10, 1000))
    assert found == [(n, n + 1) for n in range(10)]


def test_slices_of_a_small_or_empty_window():
    ranges = [Range(0, DAY, 100)]
    assert list(tickets.slices(ranges, 0, DAY, 1000)) == [(0, DAY)]
    assert list(tickets.slices([], 5, 50, 1000)) == [(5, 50)]
    assert list(tickets.slices(ranges, 7, 7, 1000)) == []
    assert list(tickets.slices(ranges, 9, 7, 1000)) == []
    # A range without a span or without rows is no density.
    assert list(tickets.slices([Range(3, 3, 10**9), Range(0, DAY, 0)], 0, DAY, 1000)) == [(0, DAY)]
    with pytest.raises(ValueError, match="at least 1"):
        list(tickets.slices(ranges, 0, DAY, 0))


def test_slices_are_planned_lazily():
    # Ten thousand million rows in slices of a thousand: the first ones come at once.
    plan = tickets.slices([Range(0, 10**15, 10**10)], 0, 10**15, 1000)
    first = [next(plan) for _ in range(3)]
    assert first[0][0] == 0 and all(abs((hi - lo) - 10**8) <= 1 for lo, hi in first)


def rows(n: int, *, extra: bool = False) -> pa.RecordBatch:
    columns = {
        "ts": pa.array(range(n), pa.timestamp("ns", tz="UTC")),
        "value": pa.array([float(i) for i in range(n)], pa.float64()),
        "quality": pa.array([i % 4 for i in range(n)], pa.uint8()),
    }
    if extra:
        columns["ingest_ts"] = pa.array(range(n), pa.timestamp("ns", tz="UTC"))
    return pa.RecordBatch.from_pydict(columns)


def test_the_batches_of_a_slice():
    assert tickets.batches_of(None) == [] and tickets.batches_of(rows(0)) == []
    [one] = tickets.batches_of(rows(10, extra=True))
    assert one.schema == tickets.SCHEMA and one.num_rows == 10
    many = tickets.batches_of(rows(150_000))
    assert [b.num_rows for b in many] == [65_536, 65_536, 150_000 - 2 * 65_536]
    assert tickets.MAX_BATCH_ROWS == 65_536 and all(b.schema == tickets.SCHEMA for b in many)
    assert pa.Table.from_batches(many).column("ts").cast(pa.int64()).to_pylist() == list(range(150_000))
    with pytest.raises((KeyError, pa.ArrowException)):
        tickets.batches_of(pa.RecordBatch.from_pydict({"ts": pa.array([1], pa.int64())}))


def test_the_stream_schema():
    assert [(f.name, str(f.type)) for f in tickets.SCHEMA] == [
        ("ts", "timestamp[ns, tz=UTC]"),
        ("value", "double"),
        ("quality", "uint8"),
    ]


def test_the_loop_thread_runs_coroutines_for_other_threads():
    bridge = LoopThread()

    async def where() -> tuple[str, int]:
        await asyncio.sleep(0)
        return threading.current_thread().name, id(asyncio.get_running_loop())

    async def boom() -> None:
        raise LookupError("nope")

    with pytest.raises(RuntimeError, match="not running"):
        bridge.run(where())
    bridge.start()
    bridge.start()
    try:
        results: list[tuple[str, int]] = []
        threads = [threading.Thread(target=lambda: results.append(bridge.run(where()))) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # Every caller's coroutine ran on the one loop, on the one thread that is not theirs.
        assert len(results) == 8 and len(set(results)) == 1 and results[0][0] == "flight-loop"
        with pytest.raises(LookupError, match="nope"):
            bridge.run(boom())

        # An exit raised on the loop (the schema guard's) reaches the caller, and the loop lives.
        async def leave() -> None:
            raise SystemExit(3)

        with pytest.raises(SystemExit) as left:
            bridge.run(leave())
        assert left.value.code == 3 and bridge.run(where())[0] == "flight-loop"

        async def inner() -> None:
            bridge.run(where())

        with pytest.raises(RuntimeError, match="own thread"):
            bridge.run(inner())
    finally:
        bridge.stop()
    bridge.stop()
    with pytest.raises(RuntimeError, match="not running"):
        bridge.run(where())


def test_a_database_that_cannot_be_asked_is_unavailable_and_keeps_its_error_to_the_log():
    """An error of the database under a call is `unavailable` for the client, whose message
    is fixed: the error's own text names hosts and statements."""

    class Broken:
        kw: dict[str, object] = {}  # noqa: RUF012
        class_ = None

        def __call__(self):
            raise OSError("connection to db.internal:5432 refused")

    reader = service.Reader(Broken(), None, "secret")  # type: ignore[arg-type]
    with capture_logs() as logged, pytest.raises(service.RefusedError) as refused:
        asyncio.run(reader.authenticate("Bearer anything"))
    assert (refused.value.kind, str(refused.value)) == ("unavailable", "service unavailable")
    assert refused.value.__cause__ is None and refused.value.__suppress_context__
    assert [e["error"] for e in logged if e["event"] == "flight.database_error"] == [
        "connection to db.internal:5432 refused"
    ]
    # No header and another scheme never reach the database.
    for header in (None, "Basic abc"):
        with pytest.raises(service.RefusedError) as none:
            asyncio.run(reader.authenticate(header))
        assert none.value.kind == "unauthenticated"


FLIGHT_ENV = (
    "TABAYYUN_ENV",
    "TABAYYUN_FLIGHT_HOST",
    "TABAYYUN_FLIGHT_PORT",
    "TABAYYUN_FLIGHT_TLS_CERT",
    "TABAYYUN_FLIGHT_TLS_KEY",
    "TABAYYUN_FLIGHT_ALLOW_PLAINTEXT",
    "TABAYYUN_FLIGHT_SLICE_ROWS",
    "TABAYYUN_FLIGHT_MAX_STREAMS",
    "TABAYYUN_SESSION_SECRET",
    "TABAYYUN_DATABASE_URL",
)
# Stand-ins that are long enough to be no placeholder; neither is used anywhere.
SECRET = "unit-test-session-secret-" + "0123456789abcdef"
DATABASE = "postgresql+psycopg://flight_reader:" + "f" * 24 + "@db.internal:5432/tabayyun"


@pytest.fixture
def flight_env(monkeypatch):
    for name in FLIGHT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)


def test_the_flight_settings(flight_env):
    plain = Settings()
    assert (plain.flight_host, plain.flight_port, plain.flight_tls) == ("0.0.0.0", 8815, False)
    assert (plain.flight_slice_rows, plain.flight_max_streams, plain.flight_allow_plaintext) == (
        1_000_000,
        8,
        False,
    )
    served = Settings(flight_tls_cert=" /certs/tls.crt ", flight_tls_key="/certs/tls.key")
    assert served.flight_tls and served.flight_tls_cert == "/certs/tls.crt"
    # Blank fields of a deployment form are unset.
    assert not Settings(flight_tls_cert=" ", flight_tls_key="", flight_host=" ").flight_tls
    for bad in (
        {"flight_tls_cert": "/certs/tls.crt"},
        {"flight_tls_key": "/certs/tls.key"},
        {"flight_port": 0},
        {"flight_port": 70_000},
        {"flight_max_streams": 0},
        {"flight_slice_rows": 10},
    ):
        with pytest.raises(ValidationError):
            Settings(**bad)


def test_production_refuses_plaintext_flight(flight_env):
    base = {"env": "prod", "session_secret": SECRET, "database_url": DATABASE}
    with pytest.raises(RuntimeError, match="TABAYYUN_FLIGHT_TLS_CERT"):
        Settings(**base).require_flight_in_prod()
    # A proxy in front terminates TLS: the operator says so.
    Settings(**base, flight_allow_plaintext=True).require_flight_in_prod()
    Settings(
        **base, flight_tls_cert="/certs/tls.crt", flight_tls_key="/certs/tls.key"
    ).require_flight_in_prod()
    # Tokens are hashed under the session secret: without it no token could be valid.
    with pytest.raises(RuntimeError, match="TABAYYUN_SESSION_SECRET"):
        Settings(env="prod", database_url=DATABASE, flight_allow_plaintext=True).require_flight_in_prod()
    with pytest.raises(RuntimeError, match="TABAYYUN_DATABASE_URL"):
        Settings(env="prod", session_secret=SECRET, flight_allow_plaintext=True).require_flight_in_prod()
    # Outside prod nothing is required.
    Settings(env="dev").require_flight_in_prod()
    Settings(env="test").require_flight_in_prod()
