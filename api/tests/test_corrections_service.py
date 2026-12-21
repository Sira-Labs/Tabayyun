"""Corrections without a database (spec 035): the overlay of corrected versions on raw rows,
what an operation reads around its window, and `*_ns` parameters."""

from __future__ import annotations

import uuid

import pyarrow as pa
import pytest
import tabayyun_core

from tabayyun.services import corrections, turbine_wind

HOUR = 3600 * 10**9
DAY = 24 * HOUR


def batch(rows: list[tuple[int, float, int]], *, ingest: bool = False) -> pa.RecordBatch:
    """Rows `(hour, value, quality code)` in the cache's schema."""
    columns = {
        "ts": pa.array([h * HOUR for h, _, _ in rows], pa.timestamp("ns", tz="UTC")),
        "value": pa.array([v for _, v, _ in rows], pa.float64()),
        "quality": pa.array([q for _, _, q in rows], pa.uint8()),
    }
    if ingest:
        columns["ingest_ts"] = pa.array([0] * len(rows), pa.timestamp("ns", tz="UTC"))
    return pa.RecordBatch.from_pydict(columns)


def rows_of(found: pa.RecordBatch | None) -> list[tuple[int, float, int]]:
    assert found is not None
    assert found.schema.names == ["ts", "value", "quality"]
    ts = found.column("ts").cast(pa.int64()).to_pylist()
    return list(
        zip(
            [t // HOUR for t in ts],
            found.column("value").to_pylist(),
            found.column("quality").to_pylist(),
            strict=True,
        )
    )


def test_overlay_replaces_window_rows():
    """Each layer replaces the rows of its window, in order; rows outside stay as they were."""
    raw = batch([(h, float(h), 0) for h in range(6)], ingest=True)
    assert rows_of(corrections.overlay(raw, [])) == [(h, float(h), 0) for h in range(6)]

    # v1 fills [2, 4) with estimates and adds a sample; the window's raw rows are gone.
    v1 = batch([(2, 20.0, 3), (3, 30.0, 3)])
    assert rows_of(corrections.overlay(raw, [(2 * HOUR, 4 * HOUR, v1)])) == [
        (0, 0.0, 0),
        (1, 1.0, 0),
        (2, 20.0, 3),
        (3, 30.0, 3),
        (4, 4.0, 0),
        (5, 5.0, 0),
    ]
    # v2 over [3, 5) lies on top of v1: the later layer wins where they overlap.
    v2 = batch([(3, 300.0, 3), (4, 400.0, 3)])
    both = corrections.overlay(raw, [(2 * HOUR, 4 * HOUR, v1), (3 * HOUR, 5 * HOUR, v2)])
    assert [v for _, v, _ in rows_of(both)] == [0.0, 1.0, 20.0, 300.0, 400.0, 5.0]

    # A layer without rows removes its window's rows; one over no raw rows adds its own.
    assert [h for h, _, _ in rows_of(corrections.overlay(raw, [(1 * HOUR, 5 * HOUR, None)]))] == [0, 5]
    assert rows_of(corrections.overlay(None, [(2 * HOUR, 4 * HOUR, v1)])) == [(2, 20.0, 3), (3, 30.0, 3)]
    assert corrections.overlay(None, []) is None
    assert corrections.overlay(raw, [(0, 6 * HOUR, None)]) is None

    # Samples that share a timestamp keep their order, and the window's end is open.
    doubled = batch([(0, 1.0, 0), (1, 2.0, 0), (1, 3.0, 0), (2, 4.0, 0)])
    kept = corrections.overlay(doubled, [(0, 1 * HOUR, batch([(0, 9.0, 3)]))])
    assert rows_of(kept) == [(0, 9.0, 3), (1, 2.0, 0), (1, 3.0, 0), (2, 4.0, 0)]


def test_context_margin_per_operation():
    """`impute.linear` and `impute.like_day` read around the window; the others do not."""
    margin = corrections.context_margin_ns
    assert margin("impute.linear", {"max_gap_ns": 6 * HOUR}, HOUR) == 6 * HOUR
    assert margin("impute.linear", {}, HOUR) == DAY
    assert margin("impute.linear", {"max_gap_ns": None}, None) == DAY
    assert margin("impute.like_day", {}, HOUR) == 4 * DAY + HOUR
    assert margin("impute.like_day", {"days": 2}, 900 * 10**9) == 2 * DAY + 900 * 10**9
    assert margin("impute.like_day", {"days": 3, "same_weekday": True}, HOUR) == 21 * DAY + HOUR
    assert margin("impute.like_day", {"days": 1}, None) == DAY
    # Spec 061: one more than `periods` periods, plus one interval for seasonal and the
    # smoother's 289 for kalman; kalman without a period has no periods to read.
    assert margin("impute.seasonal", {}, HOUR) == 5 * DAY + HOUR
    weekly = {"period_ns": 7 * DAY, "periods": 2}
    assert margin("impute.seasonal", weekly, 900 * 10**9) == 21 * DAY + 900 * 10**9
    assert margin("impute.seasonal", {"period_ns": None, "periods": None}, None) == 5 * DAY
    assert margin("impute.kalman", {}, HOUR) == 289 * HOUR
    assert margin("impute.kalman", {"periods": 9, "max_gap_ns": HOUR}, HOUR) == 289 * HOUR
    assert margin("impute.kalman", {"period_ns": DAY}, HOUR) == 5 * DAY + 289 * HOUR
    # As steps of a precedence (spec 057) they count like any step: the widest wins.
    steps = [
        {"method": "impute.linear", "max_gap_ns": 2 * HOUR},
        {"method": "impute.seasonal", "period_ns": 7 * DAY, "periods": 2},
        {"method": "impute.kalman", "period_ns": DAY, "periods": 1},
    ]
    assert margin("impute.precedence", {"steps": steps}, HOUR) == 21 * DAY + HOUR
    assert margin("impute.precedence", {"steps": steps[2:]}, HOUR) == 2 * DAY + 289 * HOUR
    assert margin("impute.precedence", {"steps": [{"method": "impute.kalman"}]}, HOUR) == 289 * HOUR
    assert margin("impute.precedence", {"steps": [{"method": "impute.seasonal"}]}, None) == 5 * DAY
    # A series without a stored interval: a day of context for the smoother.
    assert margin("impute.kalman", {"period_ns": 6 * HOUR, "periods": 1}, None) == 12 * HOUR + DAY
    assert margin("impute.kalman", {}, None) == DAY
    for method in ("mask", "clamp", "dedupe", "align.resample", "transform.affine"):
        assert margin(method, {"grid_ns": HOUR, "min": 0}, HOUR) == 0


def test_context_margin_of_the_physics_operations():
    """Spec 066, behaviour 13: clear_sky reads `days` days, the gap's own day and one interval;
    power_curve reads thirty days each way, whatever its parameters."""
    margin = corrections.context_margin_ns
    assert margin("impute.clear_sky", {}, HOUR) == 5 * DAY + HOUR
    assert margin("impute.clear_sky", {"days": 2}, 900 * 10**9) == 3 * DAY + 900 * 10**9
    assert margin("impute.clear_sky", {"days": 60}, None) == 61 * DAY
    assert margin("impute.clear_sky", {"days": None}, HOUR) == 5 * DAY + HOUR
    assert corrections.POWER_CURVE_HISTORY_NS == 30 * DAY
    assert margin("impute.power_curve", {}, HOUR) == 30 * DAY
    assert margin("impute.power_curve", {"bin_width": 1.0, "min_bin": 20}, None) == 30 * DAY
    recorded = {"wind_speed_series_id": "00000000-0000-0000-0000-000000000001"}
    assert margin("impute.power_curve", recorded, HOUR) == 30 * DAY
    # As steps of a precedence the widest wins.
    steps = [{"method": "impute.clear_sky", "days": 3}, {"method": "impute.linear"}]
    assert margin("impute.precedence", {"steps": steps}, HOUR) == 4 * DAY + HOUR
    steps.append({"method": "impute.power_curve", **recorded})
    assert margin("impute.precedence", {"steps": steps}, HOUR) == 30 * DAY


def test_the_wind_speed_series_is_recorded_and_never_sent():
    """Spec 066, behaviour 14: a client may not send `wind_speed_series_id`; the server
    records it beside every `impute.power_curve` and takes it out again for the core."""
    wind = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
    for sent in (
        {"wind_speed_series_id": str(wind)},
        {"bin_width": 0.5, "wind_speed_series_id": None},
        {"steps": [{"method": "impute.power_curve", "wind_speed_series_id": str(wind)}]},
        {"steps": [{"method": "impute.linear"}, {"method": "impute.zero", "wind_speed_series_id": "x"}]},
    ):
        with pytest.raises(corrections.InvalidCorrectionError, match="set by the server"):
            corrections.params_in(sent)
    assert corrections.params_in({"bin_width": 0.5, "min_bin": 5}) == {"bin_width": 0.5, "min_bin": 5}

    assert turbine_wind.needs_wind_speed("impute.power_curve", {})
    assert not turbine_wind.needs_wind_speed("impute.clear_sky", {})
    assert not turbine_wind.needs_wind_speed("impute.linear", {"steps": [{"method": "impute.power_curve"}]})
    steps = [{"method": "impute.linear"}, {"method": "impute.power_curve", "min_bin": 3}]
    assert turbine_wind.needs_wind_speed("impute.precedence", {"steps": steps})
    assert not turbine_wind.needs_wind_speed("impute.precedence", {"steps": steps[:1]})
    assert not turbine_wind.needs_wind_speed("impute.precedence", {"steps": "impute.power_curve"})

    stored = turbine_wind.recorded("impute.power_curve", {"min_bin": 3}, wind)
    assert stored == {"min_bin": 3, "wind_speed_series_id": str(wind)}
    assert turbine_wind.recorded_id("impute.power_curve", stored) == str(wind)
    assert turbine_wind.for_core(stored) == {"min_bin": 3}
    assert corrections.params_out(stored) == stored
    nested = turbine_wind.recorded("impute.precedence", {"steps": steps}, wind)
    assert nested == {
        "steps": [
            {"method": "impute.linear"},
            {"method": "impute.power_curve", "min_bin": 3, "wind_speed_series_id": str(wind)},
        ]
    }
    assert steps[1] == {"method": "impute.power_curve", "min_bin": 3}  # the proposal's own are untouched
    assert turbine_wind.recorded_id("impute.precedence", nested) == str(wind)
    assert turbine_wind.for_core(nested) == {"steps": steps}
    assert turbine_wind.recorded_id("impute.power_curve", {"min_bin": 3}) is None
    assert turbine_wind.recorded_id("impute.precedence", {"steps": steps}) is None
    # What the core is asked to validate has no such key: it would refuse it as unknown.
    tabayyun_core.validate_repair(
        {"id": "s"}, corrections.operation("impute.power_curve", turbine_wind.for_core(stored))
    )
    with pytest.raises(ValueError, match="unknown field"):
        tabayyun_core.validate_repair({"id": "s"}, corrections.operation("impute.power_curve", stored))


def test_params_ns_as_strings():
    """`*_ns` parameters come in as integers or decimal strings, are stored as integers and go
    out as strings; other parameters pass as they are."""
    stored = corrections.params_in(
        {"max_gap_ns": "3600000000000", "grid_ns": 60, "scale": 2.5, "keep": "last"}
    )
    assert stored == {"max_gap_ns": 3_600_000_000_000, "grid_ns": 60, "scale": 2.5, "keep": "last"}
    assert corrections.params_out(stored) == {
        "max_gap_ns": "3600000000000",
        "grid_ns": "60",
        "scale": 2.5,
        "keep": "last",
    }
    assert corrections.operation("impute.linear", {"max_gap_ns": 5}) == {
        "method": "impute.linear",
        "max_gap_ns": 5,
    }
    assert corrections.params_in({"max_gap_ns": None}) == {"max_gap_ns": None}
    for bad in (
        {"max_gap_ns": "1h"},
        {"max_gap_ns": 1.5},
        {"grid_ns": True},
        {"grid_ns": str(2**63)},
        {"method": "mask"},
    ):
        with pytest.raises(corrections.InvalidCorrectionError):
            corrections.params_in(bad)
    assert corrections.decode_cursor(corrections.encode_cursor(7)) == 7
    with pytest.raises(ValueError, match="invalid cursor"):
        corrections.decode_cursor("bm9wZQ==")
