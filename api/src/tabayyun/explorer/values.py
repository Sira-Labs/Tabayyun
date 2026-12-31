"""An Arrow table as JSON values (spec 093): what an Explorer answer holds.

Timestamps and dates are ISO 8601 text (a timestamp with a zone is its instant in UTC, with
`Z`; a date is Arrow's text of it, which also holds years beyond 9999), integers, floats and
booleans are themselves (NaN and the infinities are null), text is text, and everything else
(decimals, times, durations, intervals, binary, lists, structs, maps) is its string form.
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


def shares_bytes(kind: pa.DataType) -> bool:
    """Whether the type, or one nested in it, can name the same bytes for many values
    (dictionary, run-end encoded, string, binary and list views). The child decodes such
    columns before it measures a result; `rows_of` refuses them, so that making values
    never expands a table beyond its size."""
    return bool(
        pt.is_dictionary(kind)
        or pt.is_run_end_encoded(kind)
        or pt.is_string_view(kind)
        or pt.is_binary_view(kind)
        or pt.is_list_view(kind)
        or pt.is_large_list_view(kind)
        or any(shares_bytes(kind.field(i).type) for i in range(kind.num_fields))
    )


def _timestamp(value: int, unit: str, zoned: bool) -> str:
    """`value` units since the epoch as ISO 8601 with the unit's digits; outside the years
    1 to 9999 the number itself, as text."""
    per_second = _PER_SECOND[unit]
    seconds, fraction = divmod(value, per_second)
    try:
        at = _EPOCH + timedelta(seconds=seconds)
    except OverflowError:
        return str(value)
    # Not `strftime("%Y")`: the C library does not pad a year below 1000.
    text = f"{at.year:04d}-{at.month:02d}-{at.day:02d}T{at.hour:02d}:{at.minute:02d}:{at.second:02d}"
    if fraction:
        text += "." + str(fraction).rjust(len(str(per_second)) - 1, "0").rstrip("0")
    return text + "Z" if zoned else text


def _temporal(kind: pa.DataType) -> bool:
    return pt.is_temporal(kind) and not pt.is_interval(kind)


def _without_temporal(kind: pa.DataType) -> pa.DataType:
    """The type with every date, time, timestamp and duration, at any depth, as text: what
    Arrow writes for them, which unlike Python's dates has no range to leave."""
    if _temporal(kind):
        return pa.string()
    if pt.is_list(kind):
        return pa.list_(_without_temporal(kind.value_type))
    if pt.is_large_list(kind):
        return pa.large_list(_without_temporal(kind.value_type))
    if pt.is_fixed_size_list(kind):
        return pa.list_(_without_temporal(kind.value_type), kind.list_size)
    if pt.is_map(kind):
        return pa.map_(_without_temporal(kind.key_type), _without_temporal(kind.item_type))
    if pt.is_struct(kind):
        fields = [kind.field(i) for i in range(kind.num_fields)]
        return pa.struct([f.with_type(_without_temporal(f.type)) for f in fields])
    return kind


def _formatted(one: pa.Array) -> str:
    """Arrow's own print of an array on one line: the last resort, which converts nothing."""
    return " ".join(one.to_string().split())


def _as_text(column: pa.ChunkedArray) -> list[Any]:
    """The string form of a column of any other type. Arrow's cast to text where it has one
    (decimals, times, durations, binary that is UTF-8). A nested value is Python's print of
    it, after Arrow turned the dates and times inside it into text: Python's own date types
    raise for a value outside the years 1 to 9999 or finer than a microsecond."""
    try:
        texts: list[Any] = pc.cast(column, pa.string()).to_pylist()
        return texts
    except (pa.ArrowNotImplementedError, pa.ArrowInvalid):
        pass
    try:
        column = pc.cast(column, _without_temporal(column.type))
    except (pa.ArrowNotImplementedError, pa.ArrowInvalid):
        pass  # a type with no such cast (a union): each value falls back by itself below
    out: list[Any] = []
    for chunk in column.chunks:
        for index, scalar in enumerate(chunk):
            if not scalar.is_valid:
                out.append(None)
                continue
            try:
                out.append(str(scalar.as_py()))
            except (ValueError, OverflowError):
                out.append(_formatted(chunk.slice(index, 1)))
    return out


def _values(column: pa.ChunkedArray) -> list[Any]:
    """One column as JSON values.

    Raises:
        ValueError: a column in an encoding that shares bytes (`shares_bytes`).
    """
    kind = column.type
    if shares_bytes(kind):
        raise ValueError(f"a column of type {kind} must be decoded before it becomes values")
    if pt.is_null(kind):
        return [None] * len(column)
    if pt.is_boolean(kind) or pt.is_integer(kind):
        plain: list[Any] = column.to_pylist()
        return plain
    if pt.is_floating(kind):
        return [None if v is None or not math.isfinite(v) else v for v in column.to_pylist()]
    if pt.is_string(kind) or pt.is_large_string(kind):
        texts: list[Any] = column.to_pylist()
        return texts
    if pt.is_timestamp(kind):
        zoned = kind.tz is not None
        numbers = pc.cast(column, pa.int64()).to_pylist()
        return [None if v is None else _timestamp(v, kind.unit, zoned) for v in numbers]
    return _as_text(column)


def rows_of(table: pa.Table) -> list[list[Any]]:
    """The table's rows, each a list of JSON values in column order.

    Raises:
        ValueError: a column in an encoding that shares bytes (`shares_bytes`).
    """
    columns = [_values(table.column(index)) for index in range(table.num_columns)]
    return [list(row) for row in zip(*columns, strict=True)] if columns else []
