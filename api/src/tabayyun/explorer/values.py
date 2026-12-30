"""An Arrow table as JSON values (spec 093): what an Explorer answer holds.

Timestamps and dates are ISO 8601 text (a timestamp with a zone is its instant in UTC, with
`Z`), integers, floats and booleans are themselves (NaN and the infinities are null), text
is text, and everything else (decimals, times, durations, intervals, binary, lists, structs,
maps) is its string form.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.types as pt

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PER_SECOND = {"s": 1, "ms": 10**3, "us": 10**6, "ns": 10**9}


class Column(TypedDict):
    """A result column: its name and its Arrow type as text."""

    name: str
    type: str


def columns_of(schema: pa.Schema) -> list[Column]:
    """The columns of a result, in order."""
    return [Column(name=field.name, type=str(field.type)) for field in schema]


def _timestamp(value: int, unit: str, zoned: bool) -> str:
    """`value` units since the epoch as ISO 8601 with the unit's digits; outside the years
    1 to 9999 the number itself, as text."""
    per_second = _PER_SECOND[unit]
    seconds, fraction = divmod(value, per_second)
    try:
        text = (_EPOCH + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S")
    except OverflowError:
        return str(value)
    if fraction:
        text += "." + str(fraction).rjust(len(str(per_second)) - 1, "0").rstrip("0")
    return text + "Z" if zoned else text


def _as_text(column: pa.ChunkedArray) -> list[Any]:
    """The string form of a column of any other type: Arrow's where it has one, else Python's."""
    try:
        texts: list[Any] = pc.cast(column, pa.string()).to_pylist()
        return texts
    except (pa.ArrowNotImplementedError, pa.ArrowInvalid):
        pass
    out: list[Any] = []
    for scalar in column:
        if not scalar.is_valid:
            out.append(None)
            continue
        try:
            out.append(str(scalar.as_py()))
        except (ValueError, OverflowError):  # a nested value Python's types cannot hold
            out.append(str(scalar))
    return out


def _values(column: pa.ChunkedArray) -> list[Any]:
    """One column as JSON values."""
    kind = column.type
    if pt.is_dictionary(kind):
        return _values(pc.cast(column, kind.value_type))
    if pt.is_null(kind):
        return [None] * len(column)
    if pt.is_boolean(kind) or pt.is_integer(kind):
        plain: list[Any] = column.to_pylist()
        return plain
    if pt.is_floating(kind):
        return [None if v is None or not math.isfinite(v) else v for v in column.to_pylist()]
    if pt.is_string(kind) or pt.is_large_string(kind) or pt.is_string_view(kind):
        texts: list[Any] = column.to_pylist()
        return texts
    if pt.is_timestamp(kind):
        zoned = kind.tz is not None
        numbers = pc.cast(column, pa.int64()).to_pylist()
        return [None if v is None else _timestamp(v, kind.unit, zoned) for v in numbers]
    if pt.is_date(kind):
        return [None if v is None else v.isoformat() for v in column.to_pylist()]
    return _as_text(column)


def rows_of(table: pa.Table) -> list[list[Any]]:
    """The table's rows, each a list of JSON values in column order."""
    columns = [_values(table.column(index)) for index in range(table.num_columns)]
    return [list(row) for row in zip(*columns, strict=True)] if columns else []
