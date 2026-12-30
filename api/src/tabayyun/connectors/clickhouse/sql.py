"""The SQL of the `clickhouse` connector (spec 092): text that depends on the config alone.

No value of a point, a search or a window is ever part of a statement. The statements are
built once from the config's identifiers, each validated again and quoted with backticks;
everything else travels as a ClickHouse query parameter: a `{name:Type}` placeholder in the
text and `param_name=value` beside it in the request (`params`, `array_param`).

The conversions happen in the query, so the answer has one shape whatever the table's types.
Its columns are read by position and have no aliases: in ClickHouse an alias takes the place
of a column of the same name in `WHERE` and `ORDER BY`, and a table may well call its
columns `ts` and `value`.

1. the point: `toString` of the point column;
2. the time: `toUnixTimestamp64Nano(toDateTime64(column, 9))`, an Int64 of nanoseconds since
   the epoch. A `DateTime64(p)` keeps its instant exactly; a `DateTime` is an instant in
   seconds whatever time zone it is shown in;
3. the value: `toFloat64` (null stays null);
4. the quality: `toString` of the quality column, when the config names one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tabayyun.connectors.clickhouse.config import ClickHouseConfig, identifier

FORMAT = "FORMAT ArrowStream"


def quoted(name: str) -> str:
    """A validated identifier in backticks.

    Raises:
        ValueError: `name` is not a plain identifier (a config that was not validated).
    """
    return f"`{identifier(name)}`"


@dataclass(frozen=True)
class Statements:
    """Every statement of one source."""

    ping: str
    columns: str
    exists: str
    search: str
    page_first: str
    page_next: str

    @classmethod
    def of(cls, config: ClickHouseConfig) -> Statements:
        """The statements for a config's table and columns."""
        table = f"{quoted(config.database)}.{quoted(config.table)}"
        point, ts, value = quoted(config.point_column), quoted(config.ts_column), quoted(config.value_column)
        quality = f", toString({quoted(config.quality_column)})" if config.quality_column else ""
        # Identifiers only (validated, in backticks); every value is a `{name:Type}` parameter.
        select = (
            f"SELECT toString({point}), toUnixTimestamp64Nano(toDateTime64({ts}, 9)), "  # noqa: S608
            f"toFloat64({value}){quality} FROM {table} "
            f"WHERE {point} IN {{points:Array(String)}} "
            f"AND {ts} >= fromUnixTimestamp64Nano({{start_ns:Int64}}) "
            f"AND {ts} < fromUnixTimestamp64Nano({{end_ns:Int64}})"
        )
        after = (
            f" AND ({point} > {{after_point:String}} OR ({point} = {{after_point:String}} "
            f"AND {ts} > fromUnixTimestamp64Nano({{after_ns:Int64}})))"
        )
        order = f" ORDER BY {point}, {ts} LIMIT {{limit:UInt32}} {FORMAT}"
        return cls(
            ping=f"SELECT 1, version() {FORMAT}",
            columns=(
                "SELECT name, type FROM system.columns "  # noqa: S608
                f"WHERE database = {{database:String}} AND table = {{table:String}} {FORMAT}"
            ),
            exists=(
                f"SELECT DISTINCT toString({point}) FROM {table} "  # noqa: S608
                f"WHERE {point} IN {{points:Array(String)}} {FORMAT}"
            ),
            search=(
                f"SELECT DISTINCT toString({point}) FROM {table} "  # noqa: S608
                f"WHERE positionCaseInsensitiveUTF8({point}, {{query:String}}) > 0 "
                f"ORDER BY toString({point}) LIMIT {{limit:UInt32}} {FORMAT}"
            ),
            page_first=select + order,
            page_next=select + after + order,
        )


_ESCAPES = {
    "\\": "\\\\",
    "'": "\\'",
    "\t": "\\t",
    "\n": "\\n",
    "\r": "\\r",
    "\0": "\\0",
    "\b": "\\b",
    "\f": "\\f",
}


def string_param(value: str) -> str:
    """A `String` parameter's value: ClickHouse reads it as an escaped (TSV) field, so a
    backslash, a tab and a line break are written as escapes."""
    return "".join(_ESCAPES[c] if c in "\\\t\n\r\0\b\f" else c for c in value)


def array_param(values: Sequence[str]) -> str:
    """An `Array(String)` parameter's value: `['a','b']`, each element a quoted string with
    backslash escapes."""
    return "[" + ",".join("'" + "".join(_ESCAPES.get(c, c) for c in v) + "'" for v in values) + "]"
