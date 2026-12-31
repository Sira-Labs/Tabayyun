"""The Explorer's child process (spec 093, ADR-0040), run as a real process against Arrow
IPC files: what a query returns, what is refused before anything runs, and the limits.

What DataFusion's Python `SessionContext` does with each statement was found by running it
(datafusion 56.0.0); these tests hold it there, so an upgrade that changes it fails here.
"""

from __future__ import annotations

import ast
import json
import signal
import subprocess
import sys
from pathlib import Path

import pyarrow as pa
import pytest

from explorer_support import SLOW_SQL, hourly, read_ipc, run_child
from tabayyun.explorer import child, values

A = hourly([1.0, 2.0, None, 4.0])
B = hourly([10.0, 20.0, 30.0, 40.0], quality="estimated")
NOT_READ_ONLY = {"status": "error", "code": "not_read_only", "message": child.ONLY_QUERIES}

# Behaviour 8 of the spec and what else DataFusion would run as a statement.
REFUSED = [
    "CREATE TABLE t AS SELECT * FROM a",
    "CREATE EXTERNAL TABLE e STORED AS CSV LOCATION 'x.csv'",
    "CREATE EXTERNAL TABLE e STORED AS PARQUET LOCATION 's3://bucket/x.parquet'",
    "CREATE VIEW v AS SELECT * FROM a",
    "CREATE SCHEMA s",
    "CREATE DATABASE d",
    "CREATE FUNCTION f(DOUBLE) RETURNS DOUBLE RETURN $1 + 1",
    "INSERT INTO a VALUES (to_timestamp_nanos(0), 9.0, 'good')",
    "INSERT INTO a SELECT * FROM a",
    "UPDATE a SET value = 0",
    "DELETE FROM a",
    "TRUNCATE TABLE a",
    "DROP TABLE a",
    "DROP VIEW v",
    "ALTER TABLE a ADD COLUMN x INT",
    "SELECT * INTO t FROM a",
    "COPY a TO 'out.csv'",
    "COPY (SELECT * FROM a) TO 'out.parquet'",
    "COPY a TO '/tmp/tabayyun-explorer-out.csv' STORED AS CSV",
    "SET datafusion.execution.batch_size = 1",
    "SET datafusion.catalog.information_schema = true",
    "RESET datafusion.execution.batch_size",
    "PREPARE p AS SELECT * FROM a",
    "EXECUTE p",
    "BEGIN",
    "COMMIT",
    "USE other",
    "LOAD 'extension'",
    "SELECT 1; SELECT 2",
    "SELECT * FROM a; DROP TABLE a",
    "SELECT * FROM a; COPY a TO 'out.csv'",
    "EXPLAIN SELECT * FROM a",
    "EXPLAIN ANALYZE SELECT * FROM a",
    "DESCRIBE a",
    "SHOW ALL",
    "SHOW TABLES",
    "SHOW datafusion.execution.batch_size",
]

# A table that is a file, a URL or a table function: an unknown table to this session.
NOT_A_TABLE = [
    "SELECT * FROM '/etc/passwd'",
    'SELECT * FROM "/etc/passwd"',
    "SELECT * FROM 'file:///etc/passwd'",
    "SELECT * FROM 'table0.arrow'",
    "SELECT * FROM 'here.csv'",
    "SELECT * FROM 'here.parquet'",
    "SELECT * FROM 's3://bucket/data.parquet'",
    "SELECT * FROM 'https://example.com/data.csv'",
    "SELECT * FROM read_parquet('here.parquet')",
    "SELECT * FROM read_csv('here.csv')",
    "SELECT * FROM read_json('here.json')",
    "SELECT * FROM parquet_scan('here.parquet')",
    "SELECT * FROM parquet_metadata('here.parquet')",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM information_schema.df_settings",
    "SELECT * FROM b",
]


def files(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir())}


def test_select_join_and_aggregate(tmp_path: Path) -> None:
    ended = run_child(
        tmp_path,
        "SELECT a.ts, a.value + b.value AS total, b.quality FROM a JOIN b ON a.ts = b.ts ORDER BY a.ts",
        {"a": A, "b": B},
    )
    assert (ended.returncode, ended.status) == (0, {"status": "ok", "rows": 4, "truncated": False})
    assert [r["total"] for r in ended.rows] == [11.0, 22.0, None, 44.0]
    assert {r["quality"] for r in ended.rows} == {"estimated"}
    assert ended.table.schema.field("ts").type == pa.timestamp("ns", tz="UTC")

    counted = run_child(
        tmp_path,
        "SELECT quality, count(*) AS n, count(value) AS present, avg(value) AS mean FROM a GROUP BY quality",
        {"a": A},
    )
    assert counted.rows == [{"quality": "good", "n": 4, "present": 3, "mean": pytest.approx(7 / 3)}]

    by_day = run_child(
        tmp_path, "SELECT date_trunc('day', ts) AS day, sum(value) AS s FROM a GROUP BY 1", {"a": A}
    )
    assert values.rows_of(by_day.table) == [["1970-01-01T00:00:00Z", 7.0]]


def test_a_table_without_rows_is_a_table(tmp_path: Path) -> None:
    ended = run_child(
        tmp_path,
        "SELECT count(*) AS n, max(a.ts) AS last FROM a LEFT JOIN b ON a.ts = b.ts",
        {"a": A.slice(0, 0), "b": B},
    )
    assert ended.status == {"status": "ok", "rows": 1, "truncated": False}
    assert ended.rows == [{"n": 0, "last": None}]


@pytest.mark.parametrize("sql", REFUSED)
def test_anything_but_one_query_is_refused_and_changes_nothing(tmp_path: Path, sql: str) -> None:
    (tmp_path / "x.csv").write_text("a,b\n1,2\n")
    ended = run_child(tmp_path, sql, {"a": A})
    assert (ended.returncode, ended.status) == (0, NOT_READ_ONLY)
    before = files(tmp_path)
    assert sorted(before) == ["table0.arrow", "x.csv"]
    assert not Path("/tmp/tabayyun-explorer-out.csv").exists()
    # The table is what it was: the same file, and a query after it counts the same rows.
    after = run_child(tmp_path, "SELECT count(*) AS n FROM a", {"a": A})
    assert after.rows == [{"n": 4}]
    assert read_ipc(tmp_path / "table0.arrow").equals(A)


@pytest.mark.parametrize("sql", NOT_A_TABLE)
def test_a_path_a_url_or_a_table_function_is_not_a_table(tmp_path: Path, sql: str) -> None:
    (tmp_path / "here.csv").write_text("a,b\n1,2\n")
    (tmp_path / "here.json").write_text('{"a": 1}\n')
    import pyarrow.parquet as pq

    pq.write_table(pa.table({"a": [1]}), tmp_path / "here.parquet")
    ended = run_child(tmp_path, sql, {"a": A})
    assert ended.returncode == 0 and ended.status is not None
    assert (ended.status["status"], ended.status["code"]) == ("error", "sql_error")
    assert "not found" in ended.status["message"]
    assert not (tmp_path / "result.arrow").exists()


def test_an_error_of_the_query_is_returned_cut_to_500_characters(tmp_path: Path) -> None:
    ended = run_child(tmp_path, "SELECT nothing FROM a", {"a": A})
    assert ended.status is not None and ended.status["code"] == "sql_error"
    assert "nothing" in ended.status["message"]
    syntax = run_child(tmp_path, "SELEC 1", {"a": A})
    assert syntax.status is not None and syntax.status["code"] == "sql_error"
    long_name = "x" * 2000
    cut = run_child(tmp_path, f"SELECT {long_name} FROM a", {"a": A})
    assert cut.status is not None and len(cut.status["message"]) == child.MAX_MESSAGE
    # An error while the query runs, not when it is planned.
    failed = run_child(tmp_path, "SELECT arrow_cast(quality, 'Int64') FROM a", {"a": A})
    assert failed.status is not None and failed.status["code"] == "sql_error"


def test_a_table_name_is_registered_not_put_into_sql(tmp_path: Path) -> None:
    """The parent validates names; the child would not run one as SQL even if it did not."""
    name = 'a"; DROP TABLE b; --'
    ended = run_child(tmp_path, 'SELECT count(*) AS n FROM "a""; DROP TABLE b; --"', {name: A, "b": B})
    assert ended.rows == [{"n": 4}]
    assert run_child(tmp_path, "SELECT count(*) AS n FROM b", {name: A, "b": B}).rows == [{"n": 4}]


def test_the_result_is_cut_at_the_row_limit(tmp_path: Path) -> None:
    table = hourly([float(i) for i in range(50)])
    cut = run_child(tmp_path, "SELECT value FROM a ORDER BY ts", {"a": table}, max_result_rows=7)
    assert cut.status == {"status": "ok", "rows": 7, "truncated": True}
    assert [r["value"] for r in cut.rows] == [float(i) for i in range(7)]
    exact = run_child(tmp_path, "SELECT value FROM a", {"a": table}, max_result_rows=50)
    assert exact.status == {"status": "ok", "rows": 50, "truncated": False}
    empty = run_child(tmp_path, "SELECT value FROM a WHERE value < 0", {"a": table})
    assert empty.status == {"status": "ok", "rows": 0, "truncated": False}
    assert values.columns_of(empty.table.schema) == [{"name": "value", "type": "double"}]
    assert values.rows_of(empty.table) == []


def test_a_result_over_the_byte_limit_is_refused(tmp_path: Path) -> None:
    ended = run_child(tmp_path, "SELECT repeat('x', 100000) AS s FROM a", {"a": A}, max_result_bytes=1 << 16)
    assert ended.status == {"status": "error", "code": "result_too_large", "message": child.TOO_LARGE}
    assert not (tmp_path / "result.arrow").exists()


def dictionary_of(kilobytes: int, rows: int, kind: str = "Dictionary(Int32, Utf8)") -> str:
    """A query whose rows all name one value of `kilobytes`: small encoded, large decoded."""
    return (
        f"SELECT arrow_cast(repeat('x', {kilobytes * 1000}), '{kind}') AS d FROM generate_series(1, {rows})"
    )


REE = 'RunEndEncoded("run_ends": non-null Int32, "values": Utf8)'


@pytest.mark.parametrize("kind", ["Dictionary(Int32, Utf8)", "Utf8View", REE])
def test_a_result_is_measured_decoded(tmp_path: Path, kind: str) -> None:
    """200 rows that share one 100 kB value are a few hundred kB as DataFusion returns them
    and 20 MB as values: the child decodes before it measures, so its limit is the bound."""
    import datafusion

    encoded = datafusion.SessionContext().sql(dictionary_of(100, 200, kind)).to_arrow_table()
    assert encoded.nbytes < 1 << 20 and len(encoded.column("d")[0].as_py()) == 100_000
    ended = run_child(tmp_path, dictionary_of(100, 200, kind), {"a": A}, max_result_bytes=1 << 20)
    assert ended.status == {"status": "error", "code": "result_too_large", "message": child.TOO_LARGE}
    assert not (tmp_path / "result.arrow").exists()
    # Within the limit it comes back as plain text, which the parent accepts.
    small = run_child(tmp_path, dictionary_of(1, 3, kind), {"a": A}, max_result_bytes=1 << 20)
    assert small.status == {"status": "ok", "rows": 3, "truncated": False}
    assert not values.shares_bytes(small.table.schema.field("d").type)
    assert values.rows_of(small.table) == [["x" * 1000]] * 3


def test_encodings_nested_in_a_value_are_decoded_too(tmp_path: Path) -> None:
    sql = """SELECT make_array(arrow_cast(quality, 'Dictionary(Int32, Utf8)')) AS in_list,
        named_struct('q', arrow_cast(quality, 'Utf8View')) AS in_struct,
        map(['k'], [arrow_cast(quality, 'Dictionary(Int8, Utf8)')]) AS in_map FROM a LIMIT 1"""
    ended = run_child(tmp_path, sql, {"a": A})
    assert ended.status == {"status": "ok", "rows": 1, "truncated": False}
    assert [values.shares_bytes(f.type) for f in ended.table.schema] == [False, False, False]
    assert values.rows_of(ended.table) == [["['good']", "{'q': 'good'}", "[('k', 'good')]"]]


def test_values_refuse_a_column_that_was_not_decoded() -> None:
    """The parent never expands: a dictionary, a view or a run-end encoding is an error."""
    text = pa.array(["a", "b"])
    for column in (
        text.dictionary_encode(),
        text.cast(pa.string_view()),
        pa.array([[text[0].as_py()]], pa.list_(pa.dictionary(pa.int8(), pa.string()))),
        pa.RunEndEncodedArray.from_arrays([1, 2], text),
        pa.ListViewArray.from_arrays([0, 0], [2, 2], text),
    ):
        assert values.shares_bytes(column.type), column.type
        with pytest.raises(ValueError, match="must be decoded"):
            values.rows_of(pa.table({"c": column}))
    for plain in (
        pa.string(),
        pa.list_(pa.int64()),
        pa.struct([("a", pa.date32())]),
        pa.map_(pa.string(), pa.int8()),
    ):
        assert not values.shares_bytes(plain), plain


def test_a_result_of_too_many_cells_is_refused(tmp_path: Path) -> None:
    ended = run_child(tmp_path, "SELECT 1 AS a, 2 AS b, 3 AS c FROM a", {"a": A}, max_result_cells=11)
    assert ended.status == {"status": "error", "code": "result_too_large", "message": child.TOO_LARGE}
    fits = run_child(tmp_path, "SELECT 1 AS a, 2 AS b, 3 AS c FROM a", {"a": A}, max_result_cells=12)
    assert fits.status == {"status": "ok", "rows": 4, "truncated": False}


def test_values_outside_pythons_dates_become_text_not_errors(tmp_path: Path) -> None:
    """Each of these made `to_pylist()` or `as_py()` raise (pyarrow 27): a date beyond the
    year 9999, the longest duration, a time of day that is none, and the same inside a list,
    a struct or a map. The text is Arrow's; no value is converted to a Python date."""
    sql = """SELECT
        arrow_cast(2932897, 'Date32') AS year_10000,
        arrow_cast(-800000, 'Date32') AS before_year_1,
        arrow_cast(253402300800000, 'Date64') AS date64,
        date '2026-01-02' AS day,
        arrow_cast(9223372036854775807, 'Duration(Second)') AS seconds,
        arrow_cast(9223372036854775807, 'Duration(Nanosecond)') AS nanos,
        arrow_cast(9223372036854775807, 'Time64(Nanosecond)') AS no_time,
        interval '2000000000 months' AS months,
        cast('99999999999999999999999999999999999999' AS decimal(38, 0)) AS widest,
        arrow_cast(1000000000000000, 'Timestamp(Second, None)') AS far,
        arrow_cast(-40000000000, 'Timestamp(Second, None)') AS year_702,
        make_array(arrow_cast(1000000000000000, 'Timestamp(Second, None)')) AS list_of_far,
        make_array(arrow_cast(2932897, 'Date32')) AS list_of_dates,
        named_struct('d', arrow_cast(9223372036854775807, 'Duration(Second)')) AS struct_of_duration,
        map(['k'], [arrow_cast(2932897, 'Date32')]) AS map_of_dates,
        make_array(to_timestamp_nanos('2026-01-02T03:04:05.123456789Z')) AS list_of_nanos
    """
    ended = run_child(tmp_path, sql, {"a": A})
    assert ended.status == {"status": "ok", "rows": 1, "truncated": False}
    row = dict(zip(ended.table.schema.names, values.rows_of(ended.table)[0], strict=True))
    assert row == {
        "year_10000": "10000-01-01",
        "before_year_1": "-0221-09-04",
        "date64": "10000-01-01",
        "day": "2026-01-02",
        "seconds": "9223372036854775807",
        "nanos": "9223372036854775807",
        "no_time": "<value out of range: 9223372036854775807>",
        "months": "MonthDayNano(months=2000000000, days=0, nanoseconds=0)",
        "widest": "99999999999999999999999999999999999999",
        "far": "1000000000000000",
        "year_702": "0702-06-15T00:53:20",
        "list_of_far": "['<value out of range: 1000000000000000>']",
        "list_of_dates": "['10000-01-01']",
        "struct_of_duration": "{'d': '9223372036854775807'}",
        "map_of_dates": "[('k', '10000-01-01')]",
        "list_of_nanos": "['2026-01-02 03:04:05.123456789']",
    }
    json.dumps(row, allow_nan=False)


def test_a_year_below_1000_has_four_digits() -> None:
    """`strftime("%Y")` writes 702 on Linux before Python 3.14."""
    seconds = pa.table({"t": pa.array([-40_000_000_000, -62_135_596_800], pa.timestamp("s", tz="UTC"))})
    assert values.rows_of(seconds) == [["0702-06-15T00:53:20Z"], ["0001-01-01T00:00:00Z"]]


def test_a_value_no_cast_reaches_is_arrows_print() -> None:
    """A union has no cast to text and its date cannot become a Python date: the last resort
    is Arrow's own print, which converts nothing."""
    dates = pa.array([2932897], pa.date32())
    union = pa.UnionArray.from_dense(pa.array([0], pa.int8()), pa.array([0], pa.int32()), [dates])
    [[text]] = values.rows_of(pa.table({"u": union}))
    assert isinstance(text, str) and text.endswith("[ 10000-01-01 ]") and "\n" not in text


def test_values_become_json(tmp_path: Path) -> None:
    sql = """SELECT
        to_timestamp_nanos('2026-01-02T03:04:05.123456789Z') AS naive,
        arrow_cast(to_timestamp_nanos('2026-01-02T03:04:05.5Z'), 'Timestamp(Nanosecond, Some("UTC"))') AS utc,
        arrow_cast(to_timestamp('2026-01-02T03:04:05Z'), 'Timestamp(Second, Some("+02:00"))') AS offset_zone,
        date '2026-01-02' AS day,
        1 AS i, arrow_cast(7, 'UInt8') AS small, 1.5 AS f, true AS b, 'text' AS s,
        arrow_cast('view', 'Utf8View') AS sv, arrow_cast('dict', 'Dictionary(Int32, Utf8)') AS d,
        cast('NaN' AS double) AS nan, cast('Infinity' AS double) AS inf, cast('-Infinity' AS double) AS ninf,
        NULL AS nothing, cast(1.5 AS decimal(10, 2)) AS dec,
        interval '1 day 2 hours' AS span, arrow_cast('ab', 'Binary') AS bin,
        make_array(1, 2) AS list, named_struct('k', 1) AS struct,
        arrow_cast('12:34:56', 'Time64(Nanosecond)') AS clock
    """
    ended = run_child(tmp_path, sql, {"a": A})
    assert ended.status == {"status": "ok", "rows": 1, "truncated": False}
    table = ended.table
    row = dict(zip(table.schema.names, values.rows_of(table)[0], strict=True))
    assert row == {
        "naive": "2026-01-02T03:04:05.123456789",
        "utc": "2026-01-02T03:04:05.5Z",
        # The cast reads the zoneless time as +02:00; the answer is that instant in UTC.
        "offset_zone": "2026-01-02T01:04:05Z",
        "day": "2026-01-02",
        "i": 1,
        "small": 7,
        "f": 1.5,
        "b": True,
        "s": "text",
        "sv": "view",
        "d": "dict",
        "nan": None,
        "inf": None,
        "ninf": None,
        "nothing": None,
        "dec": "1.50",
        "span": row["span"],
        "bin": "ab",
        "list": "[1, 2]",
        "struct": "{'k': 1}",
        "clock": "12:34:56.000000000",
    }
    assert isinstance(row["span"], str) and "days=1" in row["span"]
    json.dumps(values.rows_of(table), allow_nan=False)
    types = {c["name"]: c["type"] for c in values.columns_of(table.schema)}
    assert (types["utc"], types["f"], types["s"]) == ("timestamp[ns, tz=UTC]", "double", "string")


def test_null_values_and_timestamps_outside_python_dates() -> None:
    table = pa.table(
        {
            "ts": pa.array([None, -1, 2**62], pa.timestamp("ns", tz="UTC")),
            "n": pa.array([None, 1, 2], pa.int64()),
            "t": pa.array([None, "a", "b"], pa.string()),
            "far": pa.array([None, 0, 10**15], pa.timestamp("s")),
        }
    )
    assert values.rows_of(table) == [
        [None, None, None, None],
        ["1969-12-31T23:59:59.999999999Z", 1, "a", "1970-01-01T00:00:00"],
        ["2116-02-20T23:53:38.427387904Z", 2, "b", str(10**15)],
    ]
    assert values.rows_of(pa.table({})) == []


def test_the_memory_pool_bounds_a_query(tmp_path: Path) -> None:
    hungry = "SELECT v % 50000000 AS k, count(*) AS n FROM generate_series(1, 200000000) AS t(v) GROUP BY 1"
    ended = run_child(tmp_path, hungry, {"a": A}, memory_mb=64)
    assert (ended.returncode, ended.status) == (
        0,
        {"status": "error", "code": "out_of_memory", "message": child.NO_MEMORY},
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_AS is set from /proc, on Linux")
def test_the_address_space_limit_ends_what_the_pool_does_not_count(tmp_path: Path) -> None:
    """A two-gigabyte string is no operator's reservation: the pool does not see it, the
    address-space limit does, and the allocator aborts the process."""
    ended = run_child(tmp_path, "SELECT length(repeat('x', 2000000000)) AS n", {"a": A}, headroom_mb=256)
    assert ended.returncode == -signal.SIGABRT
    assert ended.status is None and not (tmp_path / "result.arrow").exists()


def test_the_child_sees_no_environment_and_cannot_be_asked_for_one(tmp_path: Path) -> None:
    """DataFusion has no function that reads the environment or a file; the names a user
    would try are unknown functions."""
    for sql in (
        "SELECT getenv('TABAYYUN_DATABASE_URL')",
        "SELECT env('HOME')",
        "SELECT current_setting('x')",
        "SELECT read_text('/etc/passwd')",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT load_extension('x')",
    ):
        ended = run_child(tmp_path, sql, {"a": A})
        assert ended.status is not None and ended.status["code"] == "sql_error", sql
        assert "Invalid function" in ended.status["message"], sql


def test_a_request_that_is_no_request_ends_without_a_status(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-m", "tabayyun.explorer.child"],
        input=b'{"sql": "SELECT 1"}',
        capture_output=True,
        env={},
        cwd=tmp_path,
        timeout=60,
    )
    assert (done.returncode, done.stdout) == (child.EXIT_BAD_REQUEST, b"")


def test_a_slow_query_does_not_end_by_itself(tmp_path: Path) -> None:
    """The query the timeout tests use really is slow: the child is still at it after three
    seconds. Killing it is the runner's (`test_explorer_runner.py`)."""
    with pytest.raises(subprocess.TimeoutExpired):
        run_child(tmp_path, SLOW_SQL, {"a": A}, timeout=3)


def test_the_child_module_imports_nothing_of_tabayyun_but_itself() -> None:
    code = (
        "import sys, json; import tabayyun.explorer.child; "
        "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] in "
        "('tabayyun', 'sqlalchemy', 'psycopg', 'pydantic', 'pydantic_settings', 'structlog', "
        "'fastapi', 'httpx', 'tabayyun_core'))))"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, env={}, timeout=60)
    assert done.returncode == 0, done.stderr.decode()
    assert json.loads(done.stdout) == ["tabayyun", "tabayyun.explorer", "tabayyun.explorer.child"]

    tree = ast.parse(Path(child.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative import"
            imported.add((node.module or "").split(".")[0])
    third_party = imported - set(sys.stdlib_module_names)
    assert third_party == {"pyarrow", "datafusion"}
    # The package itself is a docstring: importing the child runs no other code of tabayyun
    # than `tabayyun/__init__.py`, which reads the version.
    package = ast.parse((Path(child.__file__).parent / "__init__.py").read_text())
    assert [type(node) for node in package.body] == [ast.Expr]
