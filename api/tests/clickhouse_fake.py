"""A fake ClickHouse HTTP interface for the `clickhouse` connector tests (spec 092).

`FakeClickHouse.handler` is an `httpx.MockTransport` handler. The table it serves is the one
`fixtures/connectors/clickhouse/table.json` describes, and it knows no SQL: a statement is
recognised by its exact text, as listed in `fixtures/connectors/clickhouse/queries.json`,
and answered from the query parameters of the request. So a statement that is not one of
the fixture's, for example one with a value written into it, is refused (exception 62) and
kept in `problems`, and every statement it got is in `statements`.

What it checks of a request: `POST /`, the user and the key in `X-ClickHouse-User` and
`X-ClickHouse-Key`, `database`, `readonly=1` and a numeric `max_execution_time`. With
`readonly_user` it behaves as ClickHouse does for a user whose profile is read-only: a
request that sets a setting is refused with exception 164.

The answer is an Arrow stream as ClickHouse would send it for the statement: the point as
utf8 (`strings_as_binary`: as binary, what older servers send), the time as Int64 of
nanoseconds, the value as a nullable Float64 and the quality as utf8, under the names
ClickHouse gives columns without an alias. A table's time column is stored at its type's
precision (`DateTime`: seconds, `DateTime64(p)`: p digits), which is what the nanoseconds
of an answer are computed from. `empty_as_nothing` sends no body for a result without rows.

Parameters are parsed as ClickHouse parses them: a `String` as an escaped field, an
`Array(String)` as `['a','b']` with backslash escapes in the quoted elements.

`down` makes it unreachable (a connection error); `fail` makes every answer one of
`errors.json` (by name) or a tuple of status and body.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping
from typing import Any

import httpx
import pyarrow as pa

from connector_fakes import SECOND_NS, generated, load, policy
from tabayyun.connectors import NetPolicy

HOST = "clickhouse.example.com"
URL = f"https://{HOST}:8443"
USERNAME = "svc_tabayyun"
PASSWORD = "fixture-only-password"
CONFIG = {
    "url": URL,
    "database": "plant",
    "table": "observations",
    "point_column": "point",
    "ts_column": "ts",
    "value_column": "value",
    "quality_column": "quality",
    "quality_map": {"192": "good", "64": "uncertain", "0": "bad", "216": "estimated"},
    "requests_per_second": 50,
}
CREDENTIALS = {"username": USERNAME, "password": PASSWORD}
FLOW, LEVEL, TEMPERATURE = "FIC101.PV", "LIC201.PV", "TIC301.PV"
UNESCAPES = {"\\": "\\", "'": "'", "t": "\t", "n": "\n", "r": "\r", "0": "\0", "b": "\b", "f": "\f"}
DATETIME64 = re.compile(r"DateTime64\((\d)")

# (point, ts in ns, value, raw quality)
StoredRow = tuple[str, int, float | None, Any]


def unescape(text: str) -> str:
    """A `String` parameter as ClickHouse reads it: an escaped (TSV) field."""
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.append(UNESCAPES.get(text[i + 1], text[i + 1]))
            i += 2
        else:
            assert text[i] not in "\t\n", "a raw tab or line break in a String parameter"
            out.append(text[i])
            i += 1
    return "".join(out)


def parse_array(text: str) -> list[str]:
    """An `Array(String)` parameter: `['a','b']`, elements quoted with backslash escapes."""
    assert text.startswith("[") and text.endswith("]"), text
    out: list[str] = []
    i, end = 1, len(text) - 1
    while i < end:
        assert text[i] == "'", f"an element must be quoted at {i}"
        i += 1
        chars: list[str] = []
        while text[i] != "'":
            if text[i] == "\\":
                chars.append(UNESCAPES.get(text[i + 1], text[i + 1]))
                i += 2
            else:
                chars.append(text[i])
                i += 1
        out.append("".join(chars))
        i += 1
        if i < end:
            assert text[i] == ",", f"elements must be separated by a comma at {i}"
            i += 1
    return out


def precision_ns(column_type: str) -> int:
    """The step of a time column's type in ns: a second for `DateTime`, 10^-p s for `DateTime64(p)`."""
    match = DATETIME64.search(column_type)
    return SECOND_NS if match is None else 10 ** (9 - int(match.group(1)))


class FakeClickHouse:
    """One ClickHouse server with one table; see the module docstring."""

    def __init__(self, *, variant: str = "with_quality", table: Mapping[str, Any] | None = None) -> None:
        description = table if table is not None else load("clickhouse", "table.json")
        self.description = description
        self.statements_known = {
            sql: kind for kind, sql in load("clickhouse", "queries.json")[variant].items()
        }
        self.errors = load("clickhouse", "errors.json")
        self.with_quality = variant == "with_quality"
        self.requests: list[httpx.Request] = []
        self.statements: list[str] = []
        self.problems: list[str] = []
        self.page_queries = 0
        self.fail: str | tuple[int, str] | None = None
        self.readonly_user = False
        self.strings_as_binary = False
        self.empty_as_nothing = False
        self.malformed = False
        self.down = False
        self.rows: list[StoredRow] = []
        columns = {c["name"]: c["type"] for c in description["columns"]}
        step = precision_ns(columns.get("ts", "DateTime64(9)"))
        default_quality = description.get("default_quality")
        for point, spec in description["points"].items():
            special = spec.get("special", {})
            for index, ts, value in generated(spec):
                item = special.get(str(index), {})
                self.rows.append(
                    (
                        point,
                        ts // step * step,
                        item["value"] if "value" in item else value,
                        item.get("quality", default_quality),
                    )
                )
        for row in description.get("rows", []):
            self.rows.append(
                (row["point"], int(row["ts_ns"]) // step * step, row.get("value"), row.get("quality"))
            )
        self.rows.sort(key=lambda r: (r[0], r[1]))

    def stored(self, point: str, start_ns: int, end_ns: int) -> list[StoredRow]:
        """The table's rows of `point` in the window, one per instant, in time order."""
        out: list[StoredRow] = []
        for row in self.rows:
            if row[0] == point and start_ns <= row[1] < end_ns and (not out or out[-1][1] != row[1]):
                out.append(row)
        return out

    # Transport

    def handler(self, request: httpx.Request) -> httpx.Response:
        """The MockTransport entry point."""
        if self.down:
            raise httpx.ConnectError("connection refused")
        self.requests.append(request)
        if self.fail is not None:
            return self._error(self.fail)
        if request.method != "POST" or request.url.path != "/":
            self.problems.append(f"{request.method} {request.url.path}")
            return httpx.Response(404, text="not the query interface")
        if (request.headers.get("x-clickhouse-user"), request.headers.get("x-clickhouse-key")) != (
            USERNAME,
            PASSWORD,
        ):
            return self._error("authentication_failed")
        params = request.url.params
        if self.readonly_user and ("readonly" in params or "max_execution_time" in params):
            return self._error("readonly")
        if not self.readonly_user and (
            params.get("readonly") != "1" or not params.get("max_execution_time", "").isdigit()
        ):
            self.problems.append("a query without readonly=1 and max_execution_time")
        if params.get("database") != self.description["database"]:
            self.problems.append("a query without its database")
        sql = request.content.decode()
        self.statements.append(sql)
        kind = self.statements_known.get(sql)
        if kind is None:
            self.problems.append(f"not a statement of the fixture: {sql}")
            return self._error("syntax_error")
        if self.malformed:
            return httpx.Response(200, text="point\tts\tvalue\nFIC101.PV\t2026-09-01 00:00:00\t50\n")
        named = {k.removeprefix("param_"): v for k, v in params.items() if k.startswith("param_")}
        return self._stream(getattr(self, f"_{kind}")(named))

    def _error(self, error: str | tuple[int, str]) -> httpx.Response:
        if isinstance(error, tuple):
            return httpx.Response(error[0], text=error[1])
        spec = self.errors[error]
        headers = {} if spec["code"] is None else {"X-ClickHouse-Exception-Code": str(spec["code"])}
        return httpx.Response(spec["status"], text=spec["body"], headers=headers)

    def _stream(self, table: pa.Table) -> httpx.Response:
        if self.empty_as_nothing and table.num_rows == 0:
            return httpx.Response(200, content=b"")
        sink = io.BytesIO()
        with pa.ipc.new_stream(sink, table.schema) as writer:
            writer.write_table(table)
        return httpx.Response(200, content=sink.getvalue())

    def _strings(self, values: list[str | None]) -> pa.Array:
        if self.strings_as_binary:
            return pa.array([None if v is None else v.encode() for v in values], pa.binary())
        return pa.array(values, pa.string())

    # Statements

    def _ping(self, params: Mapping[str, str]) -> pa.Table:
        return pa.table(
            {"1": pa.array([1], pa.uint8()), "version()": self._strings([self.description["version"]])}
        )

    def _columns(self, params: Mapping[str, str]) -> pa.Table:
        d = self.description
        found = (unescape(params["database"]), unescape(params["table"])) == (d["database"], d["table"])
        columns = d["columns"] if found else []
        return pa.table(
            {
                "name": self._strings([c["name"] for c in columns]),
                "type": self._strings([c["type"] for c in columns]),
            }
        )

    def _exists(self, params: Mapping[str, str]) -> pa.Table:
        asked = set(parse_array(params["points"]))
        return pa.table({"toString(point)": self._strings(sorted({r[0] for r in self.rows} & asked))})

    def _search(self, params: Mapping[str, str]) -> pa.Table:
        query = unescape(params["query"]).lower()
        found = sorted({r[0] for r in self.rows if query in r[0].lower()})
        return pa.table({"toString(point)": self._strings(found[: int(params["limit"])])})

    def _page(self, params: Mapping[str, str], after: tuple[str, int] | None) -> pa.Table:
        self.page_queries += 1
        asked = set(parse_array(params["points"]))
        start, end, limit = int(params["start_ns"]), int(params["end_ns"]), int(params["limit"])
        rows = [
            r
            for r in self.rows
            if r[0] in asked and start <= r[1] < end and (after is None or (r[0], r[1]) > after)
        ][:limit]
        columns = {
            "toString(point)": self._strings([r[0] for r in rows]),
            "toUnixTimestamp64Nano(toDateTime64(ts, 9))": pa.array([r[1] for r in rows], pa.int64()),
            "toFloat64(value)": pa.array([None if r[2] is None else float(r[2]) for r in rows], pa.float64()),
        }
        if self.with_quality:
            columns["toString(quality)"] = self._strings([None if r[3] is None else str(r[3]) for r in rows])
        return pa.table(columns)

    def _page_first(self, params: Mapping[str, str]) -> pa.Table:
        return self._page(params, None)

    def _page_next(self, params: Mapping[str, str]) -> pa.Table:
        return self._page(params, (unescape(params["after_point"]), int(params["after_ns"])))


def net_policy(fake: FakeClickHouse, **kwargs: Any) -> NetPolicy:
    """A policy resolving the fake's host to a public address, over the fake's transport."""
    return policy(fake.handler, [HOST], **kwargs)
