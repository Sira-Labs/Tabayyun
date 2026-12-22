"""The raw baseline of a re-scoring keeps the raw status codes (spec 076)."""

from __future__ import annotations

import uuid
from typing import Any, cast

import pyarrow as pa
import pytest

from tabayyun import core
from tabayyun.services import rescoring
from tabayyun.services.cache import RunCache

MINUTE_NS = 60 * 10**9
T0 = 1_700_000_000 * 10**9
N = 100
SID = str(uuid.uuid4())


class _Cache:
    """A cache whose raw layer is one batch with an overridden sample."""

    def read_layer(self, **kwargs: object) -> pa.RecordBatch:
        """The raw batch: one `Good_LocalOverride` code at the first sample."""
        return pa.record_batch(
            {
                "ts": pa.array([T0 + i * MINUTE_NS for i in range(N)], pa.timestamp("ns", tz="UTC")),
                "value": pa.array([float(i) for i in range(N)]),
                "quality": pa.array([1] + [0] * (N - 1), pa.uint8()),
                "quality_code": pa.array([0x0096_0000] + [0] * (N - 1), pa.uint32()),
            }
        )


class _Series:
    """The two attributes `_score` reads from a series row."""

    def __init__(self, sid: str) -> None:
        self.id = sid
        self.source_id = str(uuid.uuid4())


@pytest.fixture
def inputs() -> rescoring._Inputs:
    """Re-scoring inputs of a series scored for `tby.quality_flags` only."""
    series: Any = _Series(SID)
    return rescoring._Inputs(
        series=series,
        run_id=uuid.uuid4(),
        start_ns=T0,
        end_ns=T0 + N * MINUTE_NS,
        now_ns=T0 + N * MINUTE_NS,
        version=1,
        mark="",
        layers=[],
        meta=core.SeriesMetaIn(id=SID),
        configs=[{"id": "tby.quality_flags"}],
        left_out=[],
        profile=None,
    )


async def test_raw_baseline_scores_the_quality_codes(inputs: rescoring._Inputs) -> None:
    """The raw baseline sees the `manual_override` sub-finding the dataset run saw."""
    scores = await rescoring._scores(cast(RunCache, _Cache()), inputs, 1000)
    assert isinstance(scores, tuple)
    corrected, raw = scores
    assert raw.n_findings == 1
    assert corrected.n_findings == 0
