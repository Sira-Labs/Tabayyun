"""`fetches._checked` keeps a `quality_code` column as uint32 and refuses a malformed one."""

from __future__ import annotations

import pyarrow as pa
import pytest

from tabayyun import jobs  # noqa: F401  (initialises the job modules before fetches)
from tabayyun.connectors import BATCH_SCHEMA
from tabayyun.services.fetches import StopError, _checked

BASE = [("ts", pa.int64()), ("value", pa.float64()), ("quality", pa.string())]


def _table(codes: pa.Array | None = None) -> pa.Table:
    """A connector table with ts/value/quality and an optional `quality_code` column."""
    columns: dict[str, object] = {"ts": [1], "value": [1.0], "quality": ["good"]}
    fields = list(BASE)
    if codes is not None:
        columns["quality_code"] = codes
        fields.append(("quality_code", codes.type))
    return pa.table(columns).cast(pa.schema(fields))


def test_table_without_quality_code_is_unchanged():
    """A table without the column is checked as before (spec 076, behaviour 2)."""
    checked = _checked(_table())
    assert checked.schema == BATCH_SCHEMA


def test_quality_code_is_kept_as_uint32():
    """An integer `quality_code` column is kept, cast to uint32."""
    checked = _checked(_table(pa.array([0x0096_0000], pa.int64())))
    assert checked.schema.field("quality_code").type == pa.uint32()
    assert checked.column("quality_code").to_pylist() == [0x0096_0000]


@pytest.mark.parametrize(
    "codes",
    [
        pa.array([-1], pa.int64()),
        pa.array([2**32], pa.int64()),
        pa.array([1.5], pa.float64()),
        pa.array(["bad"], pa.string()),
    ],
)
def test_malformed_quality_code_is_a_non_retryable_stop(codes: pa.Array):
    """A negative, too-large, float or string `quality_code` fails the batch non-retryably."""
    with pytest.raises(StopError) as exc:
        _checked(_table(codes))
    assert (str(exc.value), exc.value.retryable) == ("connector returned a malformed batch", False)
