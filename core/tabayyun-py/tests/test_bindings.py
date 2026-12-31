import math

import polars as pl
import pyarrow as pa
import pytest

import tabayyun_core as tc


def test_builtin_checks_listed():
    ids = tc.builtin_checks()
    assert "tby.completeness" in ids and "tby.spikes" in ids
    assert len(ids) >= 14


def test_synth_and_run_checks_pyarrow():
    batch = tc.synth(n=2880, faults=["gap", "flatline", "nans", "negative"])
    assert isinstance(batch, pa.RecordBatch)
    report = tc.run_checks(batch, {"id": "demo", "unit": "m3/h"}, quality_col="quality")
    found = {f["check_id"] for f in report["findings"]}
    assert {"tby.completeness", "tby.flatline", "tby.value_type", "tby.non_negative"} <= found
    assert 0 <= report["score"]["overall"] < 100
    assert report["profile"]["expected_interval_ns"] == 60_000_000_000


def test_polars_input_and_configs():
    df = pl.from_arrow(tc.synth(n=600))
    assert isinstance(df, pl.DataFrame)
    report = tc.run_checks(df, {"id": "p"}, configs=[{"id": "tby.completeness"}, {"id": "tby.staleness"}])
    assert report["findings"] == []
    assert {m["check_id"] for m in report["metrics"]} == {"tby.completeness", "tby.staleness"}


def test_staleness_with_now():
    batch = tc.synth(n=100)
    last = batch.column("ts")[-1].value  # ns
    report = tc.run_checks(batch, {"id": "s"}, configs=[{"id": "tby.staleness"}], now_ns=last + 3 * 3600 * 10**9)
    assert [f["check_id"] for f in report["findings"]] == ["tby.staleness"]


def test_profile_and_downsample():
    batch = tc.synth(n=10_000)
    prof = tc.profile(batch, {"id": "x"})
    assert prof["n_samples"] == 10_000 and prof["noise_mad"] > 0
    small = tc.downsample_m4(batch, 250)
    assert isinstance(small, pa.RecordBatch)
    assert 0 < small.num_rows <= 1000


def test_chart_points_gaps_and_quality():
    batch = tc.synth(n=10_000, faults=["gap"])
    ts = [t.value for t in batch.column("ts")]
    quality = pa.array(["bad" if 100 <= i < 200 else "good" for i in range(len(ts))])
    table = pa.table({"ts": batch.column("ts"), "value": batch.column("value"), "quality": quality})
    start, end = ts[0], ts[-1] + 1
    out = tc.chart(table, start, end, 200)
    assert set(out) == {"ts", "values", "quality", "n_raw"}
    assert out["n_raw"] == len(ts)
    assert 0 < len(out["ts"]) <= 4 * 200 + 50
    assert out["ts"] == sorted(out["ts"])
    assert any(v != v for v in out["values"]), "the injected gap breaks the line"
    assert [q[2] for q in out["quality"]] == ["bad"]
    assert out["quality"][0][0] <= ts[100] < ts[199] < out["quality"][0][1]
    with pytest.raises(ValueError):
        tc.chart(table, end, start, 200)


def _series(values, *, step=60 * 10**9, quality=None):
    ts = pa.array([i * step for i in range(len(values))], type=pa.timestamp("ns", tz="UTC"))
    quality = pa.array(quality or ["good"] * len(values))
    return pa.table({"ts": ts, "value": pa.array(values, type=pa.float64()), "quality": quality})


def test_compare_series_stats_do_not_depend_on_the_width():
    n = 5_000
    values = [float(i % 100) for i in range(n)]
    quality = ["bad" if i < 10 else "good" for i in range(n)]
    table = _series(values, quality=quality)
    end = n * 60 * 10**9
    wide, narrow = tc.compare_series(table, 0, end, 800), tc.compare_series(table, 0, end, 20)
    assert set(wide) == {"ts", "values", "n_raw", "stats"}
    assert wide["n_raw"] == narrow["n_raw"] == n
    assert len(narrow["ts"]) < len(wide["ts"]) < n
    assert wide["stats"] == narrow["stats"]
    stats = wide["stats"]
    assert (stats["min"], stats["max"]) == (0.0, 99.0)
    assert (stats["first_ts"], stats["first_value"]) == (10 * 60 * 10**9, 10.0)
    usable = values[10:]
    assert stats["mean"] == pytest.approx(sum(usable) / len(usable))
    # Only bad samples in the window: points to draw, nothing to normalise with.
    bad = tc.compare_series(table, 0, 10 * 60 * 10**9, 50)
    assert bad["n_raw"] == 10 and len(bad["ts"]) == 10 and bad["stats"] is None
    with pytest.raises(ValueError):
        tc.compare_series(table, end, 0, 50)


def test_scatter_points_and_cap():
    n = 3000
    x = [float(i % 50) for i in range(n)]
    y = [2 * v + (300.0 if 1500 <= i < 1503 else 0.0) for i, v in enumerate(x)]
    tables = {"a": _series(x), "b": _series(y)}
    end = n * 60 * 10**9
    full = tc.scatter(tables, {}, "a", "b", 0, end, max_points=5000)
    assert set(full) == {"grid_ns", "n_bins", "r", "ts", "x", "y", "missing"}
    assert full["grid_ns"] == 60 * 10**9 and full["n_bins"] == n and full["missing"] == []
    assert full["x"] == x and full["y"] == y and full["ts"][1] == 60 * 10**9
    capped = tc.scatter(tables, {}, "a", "b", 0, end, max_points=200)
    assert capped["n_bins"] == n and 100 < len(capped["ts"]) <= 200
    assert capped["r"] == full["r"] and 0.5 < capped["r"] < 1.0
    # The three bins off the line are shorter than a chunk and still leave a point.
    assert sum(1 for a, b in zip(capped["x"], capped["y"]) if b - 2 * a > 200) == 1
    coarse = tc.scatter(tables, {}, "b", "a", 0, end, grid="1h")
    assert coarse["grid_ns"] == 3600 * 10**9 and coarse["n_bins"] == n // 60
    tables["b"] = _series(y, quality=["bad"] * n)
    missing = tc.scatter(tables, {}, "a", "b", 0, end)
    assert missing["missing"] == ["b"] and missing["ts"] == [] and missing["r"] is None
    with pytest.raises(ValueError, match="grid: cannot parse duration"):
        tc.scatter(tables, {}, "a", "b", 0, end, grid="soon")
    with pytest.raises(ValueError, match="no table for series x"):
        tc.scatter(tables, {}, "a", "x", 0, end)
    with pytest.raises(ValueError, match="max_points"):
        tc.scatter(tables, {}, "a", "b", 0, end, max_points=0)


def test_scatter_does_not_depend_on_the_order_of_the_rows():
    """Two samples of one minute are both in its mean, whatever order the rows arrive in."""
    minute = 60 * 10**9

    def table(ts, values):
        return pa.table({"ts": pa.array(ts, pa.timestamp("ns", tz="UTC")), "value": values})

    ts, values = [0, minute, 0, 2 * minute], [0.0, 1.0, 10.0, 2.0]
    order = sorted(range(4), key=lambda i: ts[i])
    flat = table([0, minute, 2 * minute], [1.0, 1.0, 1.0])
    kwargs = {"grid": "1m", "quality_col": None}
    unsorted = tc.scatter({"a": table(ts, values), "b": flat}, {}, "a", "b", 0, 3 * minute, **kwargs)
    in_order = tc.scatter(
        {"a": table([ts[i] for i in order], [values[i] for i in order]), "b": flat},
        {},
        "a",
        "b",
        0,
        3 * minute,
        **kwargs,
    )
    assert unsorted == in_order and unsorted["x"] == [5.0, 1.0, 2.0]


def test_residual_of_a_balance_and_a_pair():
    n = 600
    tables = {
        "in": _series([300.0] * n),
        "a": _series([98.0] * n),
        "b": _series([98.0] * n),
        "c": _series([68.6 if 200 <= i < 400 else 98.0 for i in range(n)]),
    }
    members = [("in", 1.0), ("a", -1.0), ("b", -1.0), ("c", -1.0)]
    end = n * 60 * 10**9
    grid = tc.residual(tables, {}, members, 0, end)
    assert set(grid) == {"grid_ns", "missing", "ts", "residual", "sum_in"}
    assert grid["grid_ns"] == 60 * 10**9 and grid["missing"] == [] and len(grid["ts"]) == n
    assert grid["sum_in"] == [300.0] * n
    chart = tc.residual(tables, {}, members, 0, end, buckets=1000, loss=(-0.01, 0.05))
    assert set(chart) == {"grid_ns", "missing", "ts", "residual", "lo", "hi"}
    outside = [r < lo or r > hi for r, lo, hi in zip(chart["residual"], chart["lo"], chart["hi"])]
    assert outside == [200 <= i < 400 for i in range(n)]

    pair = tc.residual(tables, {}, [("a", 1.0), ("c", -1.0)], 0, end, buckets=1000)
    assert set(pair) == {"grid_ns", "missing", "ts", "residual"}
    assert pair["residual"][0] == 0.0 and pair["residual"][300] == pytest.approx(29.4)

    tables["b"] = _series([98.0] * n, quality=["bad"] * n)
    missing = tc.residual(tables, {}, members, 0, end, buckets=1000, loss=(-0.01, 0.05))
    assert missing["missing"] == ["b"] and missing["ts"] == [] and missing["residual"] == []
    coarse = tc.residual(tables, {}, [("a", 1.0), ("c", -1.0)], 0, end, grid="1h")
    assert coarse["grid_ns"] == 3600 * 10**9 and len(coarse["ts"]) == n // 60
    with pytest.raises(ValueError, match="grid: cannot parse duration"):
        tc.residual(tables, {}, members, 0, end, grid="soon")
    with pytest.raises(ValueError, match="no table for member x"):
        tc.residual(tables, {}, [("a", 1.0), ("x", -1.0)], 0, end)


def test_latency_with_ingest_column():
    batch = tc.synth(n=300)
    ts = batch.column("ts")
    late = pa.array([t.value + 10 * 60 * 10**9 for t in ts], type=pa.timestamp("ns", tz="UTC"))
    table = pa.table({"ts": ts, "value": batch.column("value"), "arrived": late})
    report = tc.run_checks(table, {"id": "l"}, configs=[{"id": "tby.latency"}], ingest_col="arrived")
    assert [f["check_id"] for f in report["findings"]] == ["tby.latency"]
    assert report["score"]["method_version"] == "v2"


def test_bad_input_raises():
    with pytest.raises(ValueError):
        tc.run_checks(pa.table({"a": [1, 2]}), {"id": "x"})


def test_cache_round_trip_pyarrow(tmp_path):
    cache = tc.Cache({"url": str(tmp_path / "cache")})
    batch = tc.synth(n=24 * 60)  # one day of minutes
    report = cache.write("raw", "src", batch, {"id": "series-1"}, quality_col="quality")
    assert report["rows"] == 24 * 60 and len(report["files"]) >= 1
    ts = batch.column("ts")
    start, end = ts[60].value, ts[120].value
    got = cache.read("raw", "src", ["series-1", "missing"], start, end)
    assert list(got) == ["series-1", "missing"]
    part = got["series-1"]
    assert isinstance(part, pa.RecordBatch) and part.num_rows == 60
    assert part.column("ts")[0].value == start
    assert part.column("value").to_pylist() == batch.column("value").slice(60, 60).to_pylist()
    assert got["missing"].num_rows == 0


def test_cache_read_with_a_row_limit(tmp_path):
    cache = tc.Cache({"url": str(tmp_path / "cache")})
    batch = tc.synth(n=24 * 60)
    cache.write("raw", "src", batch, {"id": "series-1"}, quality_col="quality")
    ts = batch.column("ts")
    start, end = ts[0].value, ts[-1].value + 1
    whole = cache.read("raw", "src", ["series-1"], start, end)
    assert cache.read("raw", "src", ["series-1"], start, end, max_rows=None) == whole
    assert cache.read("raw", "src", ["series-1"], start, end, max_rows=24 * 60) == whole
    with pytest.raises(tc.RowLimitError, match="more than 1439 rows") as caught:
        cache.read("raw", "src", ["series-1"], start, end, max_rows=24 * 60 - 1)
    # Not a ValueError, which is what a store that cannot be read raises.
    assert not isinstance(caught.value, ValueError) and tc.RowLimitError is not ValueError
    # A second write of the same rows is counted, though the read returns each row once.
    cache.write("raw", "src", batch, {"id": "series-1"}, quality_col="quality")
    with pytest.raises(tc.RowLimitError):
        cache.read("raw", "src", ["series-1"], start, end, max_rows=24 * 60)
    assert cache.read("raw", "src", ["series-1"], start, end, max_rows=2 * 24 * 60) == whole
    # Only the window's rows count.
    assert cache.read("raw", "src", ["series-1"], ts[60].value, ts[120].value, max_rows=120)["series-1"].num_rows == 60
    with pytest.raises((TypeError, OverflowError)):
        cache.read("raw", "src", ["series-1"], start, end, max_rows=-1)


def test_cache_rejects_unknown_scheme(tmp_path):
    with pytest.raises(ValueError, match="unsupported"):
        tc.Cache({"url": "gs://bucket"})


def test_run_checks_multi():
    tables = {sid: tc.synth(n=1440, seed=seed) for sid, seed in (("pt-a", 1), ("pt-b", 2), ("pt-c", 3))}
    groups = [
        {"id": "g-pt", "name": "PT-101", "kind": "redundant", "members": [{"series_id": "pt-a"}, {"series_id": "pt-b"}]},
        {"id": "g-gone", "name": "Gone", "kind": "related", "members": [{"series_id": "pt-c"}, {"series_id": "pt-x"}]},
    ]
    out = tc.run_checks_multi(tables, {"pt-a": {"id": "pt-a", "unit": "bar"}}, groups, quality_col="quality")
    assert set(out["reports"]) == {"pt-a", "pt-b", "pt-c"}
    assert out["groups_skipped"] == [{"group_id": "g-gone", "reason": "members without data", "missing": ["pt-x"]}]
    # Each report has the single-series shape and matches a single run of that series.
    single = tc.run_checks(tables["pt-b"], {"id": "pt-b"}, quality_col="quality")
    multi = out["reports"]["pt-b"]
    assert multi["findings"] == single["findings"] and multi["score"] == single["score"]
    assert multi["window"] == single["window"]
    assert out["reports"]["pt-a"]["profile"]["expected_interval_ns"] == 60_000_000_000


def test_run_checks_multi_masks_a_well_signal_during_shut_in():
    """Spec 073: a well group's state series masks a shut-in well's signal series."""
    n = 180
    pressure = [50.0 + 0.1 * (i % 7) for i in range(n)]
    for i in range(60, 120):
        pressure[i] = 0.0  # the well is shut in: the pressure tag sits at zero for an hour
    state = [0.0 if 55 <= i < 125 else 1.0 for i in range(n)]
    tables = {"p": _series(pressure), "st": _series(state)}
    metas = {"p": {"id": "p", "unit": "bar"}, "st": {"id": "st", "kind": "status"}}
    configs = [{"id": "tby.flatline"}, {"id": "tby.non_negative"}]
    # Without the companion group the flat zero of the shut-in period is reported.
    alone = tc.run_checks_multi(tables, metas, [], configs=configs)
    assert [f["check_id"] for f in alone["reports"]["p"]["findings"]] == ["tby.flatline"]
    group = {
        "id": "w",
        "name": "Well 3W-1",
        "kind": "well",
        "params": {"state_max": 0.0},
        "members": [{"series_id": "p", "role": "signal"}, {"series_id": "st", "role": "state"}],
    }
    masked = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert masked["groups_skipped"] == []
    assert masked["reports"]["p"]["findings"] == []
    assert masked["reports"]["st"]["findings"] == []
    metrics = {m["name"]: m["value"] for m in masked["reports"]["p"]["metrics"]}
    assert metrics["shut_in_fraction"] == pytest.approx(70 / n)
    # Bad group params are refused, naming the group.
    bad = dict(group, params={"hold": "soon"})
    with pytest.raises(ValueError, match="group w"):
        tc.run_checks_multi(tables, metas, [bad], configs=configs)


def test_run_checks_multi_uses_given_profiles():
    """A series with a stored baseline is judged against it, the others against themselves."""
    tables = {sid: tc.synth(n=1440, seed=seed) for sid, seed in (("pt-a", 1), ("pt-b", 2))}
    configs = [{"id": "tby.rate_of_change"}]
    own = tc.run_checks_multi(tables, configs=configs, quality_col="quality")["reports"]
    assert all(r["findings"] == [] for r in own.values())
    # A baseline that knows only tiny rates: ordinary steps of pt-a now exceed 3 x p99.9.
    calm = dict(own["pt-a"]["profile"], rate_p999=own["pt-a"]["profile"]["rate_p999"] / 1000)
    out = tc.run_checks_multi(
        tables, configs=configs, quality_col="quality", profiles={"pt-a": calm, "pt-gone": calm}
    )["reports"]
    assert {f["check_id"] for f in out["pt-a"]["findings"]} == {"tby.rate_of_change"}
    assert out["pt-a"]["profile"]["rate_p999"] == calm["rate_p999"]
    assert out["pt-b"] == own["pt-b"]
    # A stored profile written before a field existed still loads.
    old = {k: v for k, v in calm.items() if k not in ("noise_mad", "quantiles")}
    again = tc.run_checks_multi(tables, configs=configs, quality_col="quality", profiles={"pt-a": old})
    assert again["reports"]["pt-a"]["findings"] == out["pt-a"]["findings"]
    with pytest.raises(ValueError):
        tc.run_checks_multi(tables, quality_col="quality", profiles={"pt-a": {"n_samples": "many"}})


def test_run_checks_multi_extra_findings_join_the_score():
    """Plugin findings (spec 046) are built and scored by the core like its own."""
    batch = tc.synth(n=1440)
    ts = batch.column("ts")
    window = (ts[0].value, ts[len(ts) - 1].value + 1)
    configs = [{"id": "tby.rate_of_change"}]
    plain = tc.run_checks_multi({"a": batch}, configs=configs, window=window, quality_col="quality")
    extra = {
        "check_id": "plugin.example.round_numbers",
        "dimension": "plausibility",
        "severity": "medium",
        "window": {"start": window[0], "end": window[1]},
        "affected_fraction": 0.5,
        "summary": "half of the values are whole numbers",
        "evidence": {"share": 0.5},
    }
    out = tc.run_checks_multi(
        {"a": batch}, configs=configs, window=window, quality_col="quality", extra_findings={"a": [extra]}
    )
    report = out["reports"]["a"]
    (finding,) = [f for f in report["findings"] if f["check_id"] == extra["check_id"]]
    assert finding["series_id"] == "a" and finding["dimension"] == "plausibility"
    assert finding["score_impact"] == pytest.approx(0.15)
    assert finding["evidence"] == {"share": 0.5}
    before = plain["reports"]["a"]["score"]
    assert before["dimensions"]["plausibility"] == 100.0
    assert report["score"]["dimensions"]["plausibility"] == pytest.approx(85.0)
    assert report["score"]["n_findings"] == before["n_findings"] + 1
    assert report["score"]["overall"] < before["overall"]
    for bad in ({"a": [dict(extra, check_id="tby.spikes")]}, {"b": [extra]}, {"a": [dict(extra, severity="x")]}):
        with pytest.raises(ValueError):
            tc.run_checks_multi({"a": batch}, configs=configs, window=window, extra_findings=bad)


def test_run_checks_multi_series_configs_replace_a_series_checks():
    """Spec 047: a series with an entry runs its entry's single-series checks, the others
    those of `configs`; entries for unknown series or cross-series checks are refused."""
    tables = {sid: tc.synth(n=1440, seed=7) for sid in ("a", "b", "c")}
    low, high = {"min": 0.0, "max": 1.0}, {"min": -1e9, "max": 1e9}
    configs = [{"id": "tby.physical_range", "params": low}]
    per_series = {"b": [{"id": "tby.physical_range", "params": high}], "c": []}
    out = tc.run_checks_multi(tables, configs=configs, quality_col="quality", series_configs=per_series)
    found = {sid: {f["check_id"] for f in r["findings"]} for sid, r in out["reports"].items()}
    assert found == {"a": {"tby.physical_range"}, "b": set(), "c": set()}
    plain = tc.run_checks_multi(tables, configs=configs, quality_col="quality")
    assert out["reports"]["a"] == plain["reports"]["a"]
    assert plain["reports"]["b"]["findings"] != []
    # No entries at all is a run without the argument.
    assert tc.run_checks_multi(tables, configs=configs, quality_col="quality", series_configs={}) == plain
    # A disabled check of an entry does not run.
    off = {"b": [{"id": "tby.physical_range", "params": low, "enabled": False}]}
    out = tc.run_checks_multi(tables, configs=configs, quality_col="quality", series_configs=off)
    assert out["reports"]["b"]["findings"] == []
    with pytest.raises(ValueError, match="series z"):
        tc.run_checks_multi(tables, configs=configs, series_configs={"z": []})
    with pytest.raises(ValueError, match="per series"):
        tc.run_checks_multi(tables, configs=configs, series_configs={"a": [{"id": "tby.balance_residual"}]})
    with pytest.raises(ValueError):
        tc.run_checks_multi(tables, configs=configs, series_configs={"a": [{"id": "tby.nope"}]})
    with pytest.raises(ValueError):
        tc.run_checks_multi(tables, configs=configs, series_configs={"a": [{"id": "tby.physical_range", "params": {"min": "x"}}]})


def test_run_checks_multi_window_and_errors():
    batch = tc.synth(n=60)
    start = batch.column("ts")[0].value
    window = (start, start + 2 * 3600 * 10**9)
    out = tc.run_checks_multi({"a": batch}, configs=[{"id": "tby.completeness"}], window=window, now_ns=window[1] - 1)
    report = out["reports"]["a"]
    assert report["window"] == {"start": window[0], "end": window[1]}
    # One hour of data in a two-hour window: completeness is judged against the window.
    assert {f["check_id"] for f in report["findings"]} == {"tby.completeness"}
    with pytest.raises(ValueError, match="names series"):
        tc.run_checks_multi({"a": batch}, {"a": {"id": "b"}})
    with pytest.raises(ValueError, match="not before"):
        tc.run_checks_multi({"a": batch}, window=(5, 5))
    with pytest.raises(ValueError, match="invalid group"):
        tc.run_checks_multi({"a": batch}, groups=[{"id": "g", "name": "G", "kind": "balance", "members": [{"series_id": "a", "role": "input"}]}])


def test_run_checks_multi_with_a_metering_group():
    """Spec 042: half-hourly kWh, a daily register and kvarh of one meter. The intervals of the
    third day are 10 % low, and one interval has reactive energy without active energy."""
    half_hour, day = 1800 * 10**9, 86400 * 10**9
    t0 = 1_704_067_200 * 10**9
    n = 6 * 48
    kwh = [float(2 + i % 5) for i in range(n)]
    register = [5000.0 + sum(kwh[: d * 48]) / 4 for d in range(7)]
    kwh[2 * 48 : 3 * 48] = [v * 0.9 for v in kwh[2 * 48 : 3 * 48]]
    kvarh = [0.5] * n
    kwh[4 * 48 + 10], kvarh[4 * 48 + 10] = 0.0, 300.0
    kwh[4 * 48 + 11] += float(2 + (4 * 48 + 10) % 5)  # the fourth day still reconciles

    def table(ts, values):
        return pa.table({"ts": pa.array(ts, pa.timestamp("ns", tz="UTC")), "value": values})

    intervals = [t0 + (i + 1) * half_hour for i in range(n)]
    tables = {
        "kwh": table(intervals, kwh),
        "reg": table([t0 + d * day for d in range(7)], register),
        "kvarh": table(intervals, kvarh),
    }
    group = {
        "id": "g-m7",
        "name": "Meter 7",
        "kind": "metering",
        "params": {"multiplier": 4},
        "members": [
            {"series_id": "kwh", "role": "interval"},
            {"series_id": "reg", "role": "register"},
            {"series_id": "kvarh", "role": "reactive"},
        ],
    }
    configs = [
        {"id": "energy.metering.register_reconciliation"},
        {"id": "energy.metering.reactive_without_active"},
        {"id": "energy.metering.usage_plausibility"},
    ]
    metas = {"kwh": {"id": "kwh", "unit": "kWh"}, "kvarh": {"id": "kvarh", "unit": "kvarh"}}
    out = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert out["groups_skipped"] == []
    reconciliation, reactive = out["reports"]["kwh"]["findings"]
    assert reconciliation["check_id"] == "energy.metering.register_reconciliation"
    assert (reconciliation["dimension"], reconciliation["severity"]) == ("consistency", "high")
    assert reconciliation["window"] == {"start": t0 + 2 * day, "end": t0 + 3 * day}
    evidence = reconciliation["evidence"]
    assert evidence["group_id"] == "g-m7" and evidence["members"] == ["kwh", "reg", "kvarh"]
    assert (evidence["period_count"], evidence["multiplier"], evidence["rollover_value"]) == (1, 4.0, None)
    [period] = evidence["periods"]
    assert period["tolerance"] == 8.0 and period["diff"] == pytest.approx(-0.1 * period["advance"])
    assert reactive["check_id"] == "energy.metering.reactive_without_active"
    assert (reactive["dimension"], reactive["severity"]) == ("plausibility", "medium")
    assert (reactive["evidence"]["intervals"], reactive["evidence"]["threshold"]) == (1, 16.0)
    names = {m["name"] for m in out["reports"]["kwh"]["metrics"]}
    assert names == {"reconciliation_diff", "zero_intervals", "daily_usage"}
    # The register and the reactive series are no interval energy: check 26 says why it did not run.
    for sid in ("reg", "kvarh"):
        report = out["reports"][sid]
        assert report["findings"] == []
        assert report["skipped"] == [
            {"check_id": "energy.metering.usage_plausibility", "missing": "not a metering series"}
        ]
    with pytest.raises(ValueError, match="exactly one interval"):
        tc.run_checks_multi(tables, metas, [dict(group, members=group["members"][1:])], configs=configs)


def _daily_curve(t0, days, centre_minute, peak):
    """Ten-minute samples of `days` days from `t0` (ns): a half sine of 15 hours around `centre_minute` UTC."""
    ten = 600 * 10**9
    ts = [t0 + i * ten for i in range(days * 144)]
    minutes = [(i % 144) * 10 for i in range(days * 144)]
    values = [peak * max(0.0, math.sin((m - centre_minute + 450) / 900 * math.pi)) for m in minutes]
    return ts, values


def _ns_table(ts, values):
    return pa.table({"ts": pa.array(ts, pa.timestamp("ns", tz="UTC")), "value": values})


def test_run_checks_multi_with_location_and_an_irradiance_group():
    """Spec 043: GHI and DHI of a site on the Greenwich meridian at 48°N and the power of its plant, twenty
    June days. The location is in the metas. GHI reads 3000 W/m² for half an hour and DHI twice GHI for two
    hours of the sixth day; the plant's timestamps are two hours late."""
    t0 = 1_717_200_000 * 10**9  # 2024-06-01T00:00Z
    day = 86400 * 10**9
    ts, ghi = _daily_curve(t0, 20, 720, 800.0)
    dhi = [v / 3 for v in ghi]
    at = 5 * 144 + 48  # 08:00 of the sixth day
    dhi[at : at + 12] = [2 * v for v in ghi[at : at + 12]]
    ghi[at + 12 : at + 15] = [3000.0] * 3
    _, power = _daily_curve(t0, 20, 840, 5.0)
    tables = {"ghi": _ns_table(ts, ghi), "dhi": _ns_table(ts, dhi), "pv": _ns_table(ts, power)}
    site = {"latitude": 48.0, "longitude": 0.0}
    metas = {
        "ghi": {"id": "ghi", "unit": "W/m2", **site},
        "dhi": {"id": "dhi", "unit": "W/m²"},
        "pv": {"id": "pv", "unit": "kW", **site},
    }
    group = {
        "id": "g-s3",
        "name": "Site 3",
        "kind": "irradiance",
        "members": [{"series_id": "ghi", "role": "ghi"}, {"series_id": "dhi", "role": "dhi"}],
    }
    configs = [
        {"id": "energy.pv.irradiance_limits"},
        {"id": "energy.pv.irradiance_consistency"},
        {"id": "energy.pv.time_shift"},
    ]
    out = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert out["groups_skipped"] == []
    limits, consistency = out["reports"]["ghi"]["findings"]
    assert limits["check_id"] == "energy.pv.irradiance_limits"
    assert (limits["dimension"], limits["severity"]) == ("validity", "high")
    assert limits["window"] == {"start": ts[at + 12], "end": ts[at + 15]}
    evidence = limits["evidence"]
    assert (evidence["rule"], evidence["component"], evidence["samples"]) == ("possible_max", "ghi", 3)
    assert (evidence["worst_value"], evidence["latitude"], evidence["longitude"]) == (3000.0, 48.0, 0.0)
    assert 20 < evidence["zenith_at_worst"] < 35 and 1500 < evidence["worst_limit"] < 2100
    assert consistency["check_id"] == "energy.pv.irradiance_consistency"
    assert (consistency["dimension"], consistency["severity"]) == ("consistency", "medium")
    assert consistency["window"] == {"start": ts[at], "end": ts[at + 12]}
    evidence = consistency["evidence"]
    assert evidence["group_id"] == "g-s3" and evidence["members"] == ["ghi", "dhi"]
    assert (evidence["rule"], evidence["samples"], evidence["limit"]) == ("diffuse_ratio", 12, 1.05)
    assert evidence["worst_ratio"] == pytest.approx(2.0)
    assert out["reports"]["ghi"]["skipped"] == []
    # GHI's own curve is centred on noon: its offsets are a metric, and no finding.
    offsets = [m["value"] for m in out["reports"]["ghi"]["metrics"] if m["name"] == "solar_noon_offset_minutes"]
    assert len(offsets) == 20 and all(abs(x) < 5 for x in offsets)
    names = {m["name"] for m in out["reports"]["ghi"]["metrics"]}
    assert names == {"limit_violations", "clearsky_index_max", "solar_noon_offset_minutes"}

    [shift] = out["reports"]["pv"]["findings"]
    assert shift["check_id"] == "energy.pv.time_shift"
    assert (shift["dimension"], shift["severity"]) == ("integrity", "critical")
    assert shift["window"] == {"start": t0, "end": t0 + 20 * day}
    evidence = shift["evidence"]
    assert evidence["offset_minutes"] == pytest.approx(120, abs=5)
    assert (evidence["days"], evidence["pattern"], evidence["shift_min_minutes"]) == (20, "time_zone", 30.0)
    assert (evidence["from"], evidence["to"]) == (t0, t0 + 20 * day)
    assert (evidence["days_judged"], evidence["days_left_out"]) == (20, 0)
    assert "2 hours late against the sun" in shift["summary"]
    assert out["reports"]["pv"]["skipped"] == [
        {"check_id": "energy.pv.irradiance_limits", "missing": "not an irradiance series"}
    ]
    # The diffuse series has no location of its own: the group takes the GHI member's.
    assert out["reports"]["dhi"]["findings"] == []
    assert out["reports"]["dhi"]["skipped"] == [
        {"check_id": "energy.pv.irradiance_limits", "missing": "latitude"},
        {"check_id": "energy.pv.time_shift", "missing": "latitude"},
    ]

    # The same through a single-series run; without the location the check is skipped by name.
    report = tc.run_checks(tables["pv"], metas["pv"], configs=[{"id": "energy.pv.time_shift"}])
    assert [f["evidence"]["pattern"] for f in report["findings"]] == ["time_zone"]
    report = tc.run_checks(tables["pv"], {"id": "pv", "unit": "kW"}, configs=[{"id": "energy.pv.time_shift"}])
    assert report["findings"] == []
    assert report["skipped"] == [{"check_id": "energy.pv.time_shift", "missing": "latitude"}]
    # Half a location, or one off the globe, is refused.
    with pytest.raises(ValueError, match="latitude without longitude"):
        tc.run_checks(tables["pv"], {"id": "pv", "unit": "kW", "latitude": 48.0})
    with pytest.raises(ValueError, match="longitude must be within"):
        tc.run_checks_multi(tables, dict(metas, pv={"id": "pv", "latitude": 48.0, "longitude": 190.0}))
    # The irradiance component is metadata too: GHI's limits are the default, a diffuse series has
    # lower ones, and irradiance in the plane of the array is not judged.
    limits_only = [{"id": "energy.pv.irradiance_limits"}]
    high = _ns_table(ts, [min(2 * v, 1500.0) for v in ghi])

    def judged(component):
        meta = {"id": "x", "unit": "W/m2", **site, **({"irradiance_component": component} if component else {})}
        return tc.run_checks(high, meta, configs=limits_only)

    assert {f["evidence"]["component"] for f in judged("dhi")["findings"]} == {"dhi"}
    assert all(f["evidence"]["component"] == "ghi" for f in judged(None)["findings"])
    assert len(judged("dhi")["findings"]) > len(judged("ghi")["findings"]) == len(judged(None)["findings"])
    plane = judged("poa")
    assert plane["findings"] == [] and plane["skipped"] == [
        {"check_id": "energy.pv.irradiance_limits", "missing": "plane-of-array irradiance is not judged"}
    ]
    with pytest.raises(ValueError, match="unknown variant"):
        judged("tilted")
    # A declared DNI series without data is optional: the group runs, and the diffuse rule with it.
    with_dni = dict(group, members=[*group["members"], {"series_id": "dni", "role": "dni"}])
    consistency_only = [{"id": "energy.pv.irradiance_consistency"}]
    out = tc.run_checks_multi(tables, metas, [with_dni], configs=consistency_only)
    assert out["groups_skipped"] == []
    assert [f["evidence"]["rule"] for f in out["reports"]["ghi"]["findings"]] == ["diffuse_ratio"]
    # Without the GHI series the group is skipped, with every member that has no data.
    without_ghi = {k: v for k, v in tables.items() if k != "ghi"}
    out = tc.run_checks_multi(without_ghi, metas, [with_dni], configs=consistency_only)
    assert out["groups_skipped"] == [
        {"group_id": "g-s3", "reason": "members without data", "missing": ["ghi", "dni"]}
    ]
    # A member in another unit: the check is skipped for the group, naming it.
    in_kw = dict(metas, dhi={"id": "dhi", "name": "Site 3 DHI", "unit": "kW/m2"})
    out = tc.run_checks_multi(tables, in_kw, [group], configs=consistency_only)
    assert out["reports"]["ghi"]["findings"] == []
    assert out["reports"]["ghi"]["skipped"] == [
        {"check_id": "energy.pv.irradiance_consistency", "missing": "Site 3 DHI is in kW/m2, not W/m²"}
    ]
    with pytest.raises(ValueError, match="exactly one ghi"):
        members = [{"series_id": "pv", "role": "dni"}, {"series_id": "dhi", "role": "dhi"}]
        tc.run_checks_multi(tables, metas, [dict(group, members=members)], configs=configs)


def test_run_checks_multi_with_a_capacity_and_a_turbine_group():
    """Spec 044: a PV plant of 100 kW that its inverters cut at 80 kW, twelve days, with the capacity in the
    metas; and a turbine on its curve that gives no power for an hour at 8 m/s."""
    t0 = 1_717_200_000 * 10**9  # 2024-06-01T00:00Z
    day, step = 86400 * 10**9, 600 * 10**9
    ts, dc = _daily_curve(t0, 12, 720, 100.0)
    pv = [min(v, 80.0) for v in dc]
    wind = [8.5 + 5.5 * math.sin(math.tau * i / 97) for i in range(len(ts))]
    at = 2 * 144 + 12
    wind[at : at + 6] = [8.0] * 6
    power = [2000.0 * min(max((w - 3) / 9, 0.0), 1.0) ** 3 for w in wind]
    power[at : at + 6] = [0.0] * 6
    tables = {"pv": _ns_table(ts, pv), "p": _ns_table(ts, power), "w": _ns_table(ts, wind)}
    metas = {
        "pv": {"id": "pv", "unit": "kW", "ac_capacity": 100.0},
        "p": {"id": "p", "name": "WT 1 power", "unit": "kW"},
        "w": {"id": "w", "name": "WT 1 wind speed", "unit": "m/s"},
    }
    group = {
        "id": "g-wt1",
        "name": "WT 1",
        "kind": "turbine",
        "members": [{"series_id": "p", "role": "power"}, {"series_id": "w", "role": "wind_speed"}],
    }
    configs = [{"id": "energy.pv.clipping"}, {"id": "energy.wind.power_curve_outlier"}]
    out = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert out["groups_skipped"] == []
    (clipping,) = out["reports"]["pv"]["findings"]
    assert (clipping["check_id"], clipping["dimension"], clipping["severity"]) == (
        "energy.pv.clipping",
        "plausibility",
        "low",
    )
    assert clipping["window"] == {"start": t0, "end": t0 + 12 * day}
    evidence = clipping["evidence"]
    assert evidence["level"] == pytest.approx(80.0) and evidence["level_share"] == pytest.approx(0.8)
    assert (evidence["ac_capacity"], evidence["days"]) == (100.0, 12)
    assert evidence["clipped_samples"] == evidence["unflagged_samples"] > 12 * 20
    assert set(evidence) == {
        "level",
        "level_share",
        "ac_capacity",
        "days",
        "clipped_samples",
        "unflagged_samples",
        "longest_minutes",
        "flat_top_from",
        "flat_top_to",
        "from",
        "to",
    }
    metrics = [m for m in out["reports"]["pv"]["metrics"] if m["check_id"] == "energy.pv.clipping"]
    assert [m["name"] for m in metrics] == ["clipped_share"] * 12 + ["clipping_level"]
    assert all(m["value"] > 0.3 for m in metrics[:12]) and metrics[-1]["value"] == pytest.approx(80.0)
    (stopped,) = out["reports"]["p"]["findings"]
    assert (stopped["check_id"], stopped["severity"]) == ("energy.wind.power_curve_outlier", "medium")
    assert stopped["window"] == {"start": t0 + at * step, "end": t0 + (at + 6) * step}
    assert stopped["evidence"] == {
        "group_id": "g-wt1",
        "group_name": "WT 1",
        "members": ["p", "w"],
        "rule": "stopped",
        "samples": 6,
        "from": t0 + at * step,
        "to": t0 + (at + 6) * step,
        "rated_power": 2000.0,
        "wind_speed_mean": 8.0,
        "cut_in": 3.0,
        "cut_out": 25.0,
        "unflagged_samples": 6,
    }
    assert stopped["summary"].startswith("WT 1 power gives no power for 1h from 2024-06-03 02:00Z")
    names = {m["name"] for m in out["reports"]["p"]["metrics"] if m["check_id"] == stopped["check_id"]}
    assert names == {"off_curve_share", "stopped_minutes"}
    assert out["reports"]["w"]["findings"] == []
    # The clipping check is skipped by name on the series that are no PV plant's.
    assert out["reports"]["p"]["skipped"] == [{"check_id": "energy.pv.clipping", "missing": "ac_capacity"}]
    assert out["reports"]["w"]["skipped"] == [{"check_id": "energy.pv.clipping", "missing": "not a power series"}]
    # Without the capacity the plant is skipped the same way; the same plant without clipping passes.
    report = tc.run_checks(tables["pv"], {"id": "pv", "unit": "kW"}, configs=configs[:1])
    assert report["findings"] == []
    assert report["skipped"] == [{"check_id": "energy.pv.clipping", "missing": "ac_capacity"}]
    report = tc.run_checks(_ns_table(ts, dc), metas["pv"], configs=configs[:1])
    assert report["findings"] == [] and report["skipped"] == []
    assert {m["value"] for m in report["metrics"]} == {0.0}
    # A capacity that is no number above 0 is refused wherever a frame is built.
    for bad in (0, -5.0):
        with pytest.raises(ValueError, match="ac_capacity must be a number above 0"):
            tc.run_checks(tables["pv"], {"id": "pv", "unit": "kW", "ac_capacity": bad})
    for bad in (float("nan"), float("inf")):  # no JSON numbers: refused before the frame is built
        with pytest.raises(ValueError):
            tc.run_checks(tables["pv"], {"id": "pv", "unit": "kW", "ac_capacity": bad})
    with pytest.raises(ValueError, match="expected f64"):
        tc.run_checks_multi(tables, dict(metas, pv={"id": "pv", "ac_capacity": "big"}))
    # The group's params set the turbine: with a cut-out below 8 m/s no power there is what it does.
    quiet = tc.run_checks_multi(tables, metas, [dict(group, params={"cut_out": 7.5})], configs=configs)
    assert quiet["reports"]["p"]["findings"] == []
    with pytest.raises(ValueError, match="rated_power must be a number above 0"):
        tc.run_checks_multi(tables, metas, [dict(group, params={"rated_power": 0})], configs=configs)
    # A member in another unit: the check is skipped for the group with the member's name and unit.
    other = dict(metas, w={"id": "w", "name": "WT 1 wind speed", "unit": "km/h"})
    out = tc.run_checks_multi(tables, other, [group], configs=configs)
    assert out["reports"]["p"]["findings"] == []
    assert {"check_id": stopped["check_id"], "missing": "WT 1 wind speed is in km/h, not m/s"} in out["reports"]["p"][
        "skipped"
    ]
    # A turbine group takes one power and one wind-speed series, and nothing else.
    with pytest.raises(ValueError, match="exactly one power and one wind_speed"):
        members = [{"series_id": "p", "role": "power"}, {"series_id": "pv", "role": "power"}]
        tc.run_checks_multi(tables, metas, [dict(group, members=members)], configs=configs)
    with pytest.raises(ValueError, match="`power`, `wind_speed`, `temperature`, `air_pressure`"):
        members = [{"series_id": "p", "role": "power"}, {"series_id": "w", "role": "member"}]
        tc.run_checks_multi(tables, metas, [dict(group, members=members)], configs=configs)
    # Spec 072: the turbine's event log (role `event_log`) explains the stoppage; without an
    # entry in its window the hour is reported.
    log_group = dict(group, members=[*group["members"], {"series_id": "e", "role": "event_log"}])
    log_metas = dict(metas, e={"id": "e", "name": "WT 1 event log"})
    log_configs = [{"id": "energy.wind.event_log"}]
    logged = dict(tables, e=_ns_table([t0 + (at + 2) * step], [12.0]))
    out = tc.run_checks_multi(logged, log_metas, [log_group], configs=log_configs)
    assert out["groups_skipped"] == []
    assert out["reports"]["p"]["findings"] == []
    values = [m["value"] for m in out["reports"]["p"]["metrics"] if m["name"] == "logged_minutes"]
    assert sum(values) == 60.0
    unlogged = dict(tables, e=_ns_table([t0], [12.0]))
    out = tc.run_checks_multi(unlogged, log_metas, [log_group], configs=log_configs)
    (finding,) = out["reports"]["p"]["findings"]
    assert finding["check_id"] == "energy.wind.event_log"
    assert (finding["severity"], finding["evidence"]["rule"]) == ("low", "unlogged_stop")
    assert finding["evidence"]["samples"] == 6
    values = [m["value"] for m in out["reports"]["p"]["metrics"] if m["name"] == "unlogged_minutes"]
    assert sum(values) == 60.0


def test_check_catalogue_and_validate_configs():
    catalogue = tc.check_catalogue()
    assert [c["id"] for c in catalogue][:28] == tc.builtin_checks()
    assert len(catalogue) == 42 and {c["scope"] for c in catalogue[28:]} == {"group"}
    assert {c["scope"] for c in catalogue[:28]} == {"series"}
    by_id = {c["id"]: c for c in catalogue}
    spikes = by_id["tby.spikes"]
    assert spikes["scope"] == "series" and spikes["defaults"]["min_scale"] is None
    assert spikes["auto"]["min_scale"]["source"] == "baseline"
    assert by_id["tby.physical_range"]["auto"]["min"]["source"] == "metadata"
    assert by_id["tby.balance_residual"]["defaults"]["loss_max"] == 0.05
    # Spec 090: the checks that judge the running samples only on a series with operating modes.
    assert [c["id"] for c in catalogue if c["mode_aware"]] == [
        "tby.flatline",
        "tby.operational_range",
        "tby.spikes",
        "tby.rate_of_change",
        "tby.resolution_loss",
        "tby.interpolation_artifacts",
        "tby.scale_shift",
        "tby.noise_level",
        "tby.level_drift",
        "tby.distribution_drift",
        "tby.changepoint",
        "tby.seasonality_break",
    ]
    # Spec 042: the metering checks, one for a series and two for a metering group.
    usage = by_id["energy.metering.usage_plausibility"]
    assert usage["scope"] == "series" and usage["auto"] == {}
    assert usage["defaults"] == {
        "zeros_quantile": 0.99,
        "min_days": 14,
        "pct": 0.25,
        "recent": "30d",
        "min_coverage": 0.9,
        "severity": "medium",
    }
    reconciliation = by_id["energy.metering.register_reconciliation"]
    assert reconciliation["scope"] == "group" and reconciliation["auto"] == {}
    assert reconciliation["defaults"] == {
        "multipliers": 2.0,
        "pct": 0.0,
        "period": "",
        "stamp": "end",
        "severity": "high",
    }
    reactive = by_id["energy.metering.reactive_without_active"]
    assert reactive["scope"] == "group"
    assert reactive["defaults"] == {"reactive_pulses": 4.0, "min_duration": "", "severity": "medium"}
    # Spec 043: the PV checks, two for a series and one for an irradiance group.
    limits = by_id["energy.pv.irradiance_limits"]
    assert limits["scope"] == "series" and limits["auto"]["component"]["source"] == "metadata"
    assert limits["defaults"] == {
        "component": None,
        "night_zenith": 95.0,
        "night_max": 6.0,
        "rare": False,
        "min_duration": "30m",
        "severity": "high",
    }
    shift = by_id["energy.pv.time_shift"]
    assert shift["scope"] == "series" and shift["auto"] == {}
    assert shift["defaults"] == {
        "shift_min": "30m",
        "zscore_cutoff": 2.0,
        "threshold": 0.05,
        "min_days": 5,
        "penalty": 3.0,
        "severity": "critical",
    }
    consistency = by_id["energy.pv.irradiance_consistency"]
    assert consistency["scope"] == "group" and consistency["auto"] == {}
    assert consistency["defaults"] == {
        "sum_tolerance": 0.08,
        "sum_tolerance_low_sun": 0.15,
        "diffuse_ratio_max": 1.05,
        "diffuse_ratio_max_low_sun": 1.1,
        "min_irradiance": 50.0,
        "min_duration": "30m",
        "severity": "medium",
    }
    assert [c["id"] for c in catalogue][22:24] == ["energy.pv.irradiance_limits", "energy.pv.time_shift"]
    assert catalogue[-9]["id"] == "energy.pv.irradiance_consistency"
    # Spec 044: clipping for a series with a capacity, the power curve for a turbine group.
    clipping = by_id["energy.pv.clipping"]
    assert clipping["scope"] == "series" and clipping["auto"] == {}
    assert clipping["defaults"] == {
        "slope_max": 0.0001,
        "power_min": 0.75,
        "power_quantile": 0.995,
        "min_flat": "1h",
        "margin": 0.01,
        "min_duration": "30m",
        "min_days": 10,
        "severity": "low",
    }
    curve = by_id["energy.wind.power_curve_outlier"]
    assert curve["scope"] == "group" and curve["auto"] == {}
    assert curve["defaults"] == {
        "k": 3.0,
        "bin_width": 0.5,
        "min_bin": 20,
        "zero_power": 0.01,
        "min_duration": "30m",
        "severity": "medium",
        "iec_filter": False,
        "ref_air_density": 1.225,
        "sector_centre": 0.0,
        "sector_width": 0.0,
        "status_ok": [0],
    }
    assert catalogue[24]["id"] == "energy.pv.clipping"
    assert catalogue[-7]["id"] == "energy.wind.icing"
    # Spec 064: clear-sky and daily insolation limits for GHI, and capacity data shifts.
    clearsky = by_id["energy.pv.clearsky"]
    assert clearsky["scope"] == "series" and clearsky["auto"] == {}
    assert clearsky["defaults"] == {
        "csi_max": 1.1,
        "zenith_max": 80.0,
        "min_duration": "30m",
        "insolation_min": 0.4,
        "insolation_max": 1.25,
        "min_coverage": 0.8,
        "severity": "high",
    }
    capacity = by_id["energy.pv.capacity_shift"]
    assert capacity["scope"] == "series" and capacity["auto"] == {}
    assert capacity["defaults"] == {"min_days": 7, "min_change": 0.1, "severity": "medium"}
    # Spec 065: the wind-speed limits and the turbine icing signature.
    limits = by_id["energy.wind.speed_limits"]
    assert limits["scope"] == "series" and limits["auto"] == {}
    assert limits["defaults"] == {
        "min": -0.5,
        "max": 60.0,
        "min_duration": "30m",
        "severity": "high",
    }
    assert [c["id"] for c in catalogue][25:28] == [
        "energy.pv.clearsky",
        "energy.pv.capacity_shift",
        "energy.wind.speed_limits",
    ]
    icing = by_id["energy.wind.icing"]
    assert icing["scope"] == "group" and icing["auto"] == {}
    assert icing["defaults"] == {
        "temp_max": 0.0,
        "zero_power": 0.01,
        "derate": 0.25,
        "bin_width": 0.5,
        "min_bin": 20,
        "min_duration": "2h",
        "severity": "medium",
    }
    # Spec 067: the plant's irradiance sensor against a reference, soiling and drift.
    reference = by_id["energy.pv.reference_ratio"]
    assert reference["scope"] == "group" and reference["auto"] == {}
    assert reference["defaults"] == {
        "min_irradiance": 100.0,
        "min_pairs": 6,
        "soiling_loss": 0.03,
        "recovery_gain": 0.01,
        "min_days": 7,
        "drift_change": 0.02,
        "drift_min_days": 28,
        "severity": "medium",
    }
    assert catalogue[-6]["id"] == "energy.pv.reference_ratio"
    # Spec 068: the daily performance ratio of a plant against the reference and its gap.
    performance = by_id["energy.pv.performance_ratio"]
    assert performance["scope"] == "group" and performance["auto"] == {}
    assert performance["defaults"] == {
        "min_irradiance": 100.0,
        "min_pairs": 6,
        "max_gap": 0.10,
        "pr_min": 0.70,
        "min_days": 7,
        "severity": "medium",
    }
    assert catalogue[-5]["id"] == "energy.pv.performance_ratio"
    # Spec 070: the falling performance ratio over the judged days of the window.
    trend = by_id["energy.pv.performance_trend"]
    assert trend["scope"] == "group" and trend["auto"] == {}
    assert trend["defaults"] == {
        "min_irradiance": 100.0,
        "min_pairs": 6,
        "max_gap": 0.10,
        "max_drop": 0.05,
        "min_days": 14,
        "severity": "medium",
    }
    assert catalogue[-4]["id"] == "energy.pv.performance_trend"
    # Spec 071: a signal's mean with its min, max and std channels.
    statistics = by_id["tby.statistics_channels"]
    assert statistics["scope"] == "group" and statistics["auto"] == {}
    assert statistics["defaults"] == {
        "tolerance": 0.001,
        "min_duration": "",
        "severity": "medium",
    }
    assert catalogue[-3]["id"] == "tby.statistics_channels"
    # Spec 072: the turbine's stoppages matched against its event log.
    log = by_id["energy.wind.event_log"]
    assert log["scope"] == "group" and log["auto"] == {}
    assert log["defaults"] == {
        "temp_max": 0.0,
        "zero_power": 0.01,
        "bin_width": 0.5,
        "min_bin": 20,
        "min_duration": "30m",
        "match_before": "15m",
        "match_after": "15m",
        "codes": [],
        "severity": "low",
    }
    assert catalogue[-2]["id"] == "energy.wind.event_log"
    # Spec 077: the choke against the flow of a well group, and the pair preset of check 22.
    choke_flow = catalogue[-1]
    assert choke_flow["id"] == "tby.choke_flow" and choke_flow["scope"] == "group"
    assert choke_flow["auto"] == {}
    assert choke_flow["defaults"] == {
        "open_at": 0.5,
        "closed_at": 0.0,
        "zero_flow": 0.0,
        "min_duration": "1h",
        "severity": "medium",
    }
    assert by_id["tby.correlation_break"]["defaults"]["preset"] == "none"

    tc.validate_configs([{"id": "tby.spikes", "params": {"window": 21}}, {"id": "tby.balance_residual"}])
    with pytest.raises(ValueError, match="unknown check id: tby.nope"):
        tc.validate_configs([{"id": "tby.nope"}])
    with pytest.raises(ValueError, match="invalid parameters for tby.spikes"):
        tc.validate_configs([{"id": "tby.spikes", "params": {"window": "wide"}}])


def test_repair_window_and_ranges():
    minute = 60 * 10**9
    ts = [m * minute for m in (0, 1, 4, 5, 6, 8, 9)]
    table = pa.table({"ts": pa.array(ts, pa.timestamp("ns", tz="UTC")), "value": [1.0] * 7})
    meta = {"id": "s", "expected_interval_ns": minute}
    out = tc.repair(table, meta, 2 * minute, 9 * minute, {"method": "impute.linear"})
    assert set(out) == {"method", "unrepaired", "changed", "added", "removed", "rows", "ranges", "window", "steps"}
    assert out["steps"] == []
    assert (out["method"], out["unrepaired"]) == ("impute.linear", 0)
    assert (out["changed"], out["added"], out["removed"], out["rows"]) == (0, 3, 0, 7)
    assert out["ranges"] == [
        {"start_ns": 2 * minute, "end_ns": 3 * minute + 1, "changed": 0, "added": 2, "removed": 0},
        {"start_ns": 7 * minute, "end_ns": 7 * minute + 1, "changed": 0, "added": 1, "removed": 0},
    ]
    window = out["window"]
    assert window.schema.names[:3] == ["ts", "value", "quality"]
    # Only the window's rows, the estimated ones marked as such; the table is as it was.
    assert window.column("ts").cast(pa.int64()).to_pylist() == [m * minute for m in range(2, 9)]
    assert window.column("value").to_pylist() == [1.0] * 7
    estimated = [q for q in window.column("quality").to_pylist() if q != window.column("quality")[2].as_py()]
    assert len(estimated) == 3 and table.num_rows == 7
    joined = tc.repair(table, meta, 2 * minute, 9 * minute, {"method": "impute.linear"}, max_ranges=1)
    assert joined["ranges"] == [
        {"start_ns": 2 * minute, "end_ns": 7 * minute + 1, "changed": 0, "added": 3, "removed": 0}
    ]
    # Rows in any order give the same answer.
    shuffled = table.take([3, 0, 6, 1, 5, 2, 4])
    again = tc.repair(shuffled, meta, 2 * minute, 9 * minute, {"method": "impute.linear"})
    assert again["window"].equals(window) and again["ranges"] == out["ranges"]


def test_repair_seasonal_and_kalman_from_json():
    """Spec 061: both operations run from JSON, with their defaults and with parameters."""
    hour = 3600 * 10**9
    day = 24 * hour
    # Five days every hour: the hour of the day, 10 higher on day 2. Hours 5 to 7 of day 2 are missing.
    gap = [2 * 24 + h for h in (5, 6, 7)]
    hours = [h for h in range(5 * 24) if h not in gap]
    values = [float(h % 24) + (10.0 if h // 24 == 2 else 0.0) for h in hours]
    table = pa.table({"ts": pa.array([h * hour for h in hours], pa.timestamp("ns", tz="UTC")), "value": values})
    meta = {"id": "s", "expected_interval_ns": hour}
    for op in (
        {"method": "impute.seasonal"},
        {"method": "impute.seasonal", "period_ns": day, "periods": 2},
        {"method": "impute.kalman", "period_ns": day},
        {"method": "impute.kalman", "period_ns": day, "periods": 2, "max_gap_ns": 4 * hour},
    ):
        out = tc.repair(table, meta, 2 * day, 3 * day, op)
        assert (out["method"], out["added"], out["changed"], out["unrepaired"]) == (op["method"], 3, 0, 0)
        window = out["window"]
        at = window.column("ts").cast(pa.int64()).to_pylist()
        filled = [window.column("value")[at.index(h * hour)].as_py() for h in gap]
        # The rhythm of the other days at the level of day 2.
        assert filled == pytest.approx([15.0, 16.0, 17.0], abs=1.0), op
        assert out["ranges"] == [
            {"start_ns": gap[0] * hour, "end_ns": gap[-1] * hour + 1, "changed": 0, "added": 3, "removed": 0}
        ]
    # Without a period the smoother draws the level between the samples around the gap.
    plain = tc.repair(table, meta, 2 * day, 3 * day, {"method": "impute.kalman"})
    assert (plain["method"], plain["added"], plain["unrepaired"]) == ("impute.kalman", 3, 0)
    # A gap above the limit stays.
    short = tc.repair(table, meta, 2 * day, 3 * day, {"method": "impute.kalman", "max_gap_ns": 3 * hour})
    assert (short["added"], short["unrepaired"]) == (0, 3)


def test_repair_clear_sky_and_power_curve_from_json():
    """Spec 066: both operations run from JSON; the power curve takes a wind-speed table."""
    hour = 3600 * 10**9
    day = 24 * hour
    start = 19_875 * day  # 2024-06-01
    # Seven days every hour at 48° N, 11° E: a bell around 11:00 UTC, nothing at night; the
    # third day is at 40 % of the others. Hours 10 to 12 of that day are missing.
    gap = [2 * 24 + h for h in (10, 11, 12)]
    hours = [h for h in range(7 * 24) if h not in gap]

    def bell(h: int) -> float:
        level = 0.4 if h // 24 == 2 else 1.0
        return level * max(0.0, 100.0 - 3.0 * (h % 24 - 11) ** 2)

    table = pa.table(
        {
            "ts": pa.array([start + h * hour for h in hours], pa.timestamp("ns", tz="UTC")),
            "value": [bell(h) for h in hours],
        }
    )
    meta = {"id": "pv", "expected_interval_ns": hour, "latitude": 48.0, "longitude": 11.0, "ac_capacity": 120.0}
    window = (start + 2 * day, start + 3 * day)
    for op in ({"method": "impute.clear_sky"}, {"method": "impute.clear_sky", "days": 2}):
        out = tc.repair(table, meta, *window, op)
        assert (out["method"], out["added"], out["changed"], out["unrepaired"]) == ("impute.clear_sky", 3, 0, 0)
        at = out["window"].column("ts").cast(pa.int64()).to_pylist()
        filled = [out["window"].column("value")[at.index(start + h * hour)].as_py() for h in gap]
        # The shape of the other days at the level of this one, not at theirs.
        assert filled == pytest.approx([bell(h) for h in gap], rel=0.05), op
    # A series without a location is refused, here and when the operation is validated.
    nowhere = {"id": "pv", "expected_interval_ns": hour}
    with pytest.raises(ValueError, match="needs the series' location"):
        tc.repair(table, nowhere, *window, {"method": "impute.clear_sky"})
    with pytest.raises(ValueError, match="needs the series' location"):
        tc.validate_repair(nowhere, {"method": "impute.clear_sky"})
    tc.validate_repair(meta, {"method": "impute.clear_sky", "days": 60})
    with pytest.raises(ValueError, match="days must be 1 to 60"):
        tc.validate_repair(meta, {"method": "impute.clear_sky", "days": 61})

    # A turbine every minute for two hours: the wind speed steps through 4 to 13 m/s and the
    # power is 10 times it. Minutes 60 to 64 of the power are missing.
    minute = 60 * 10**9
    minutes = list(range(120))
    speeds = [4.0 + m % 10 for m in minutes]
    kept = [m for m in minutes if not 60 <= m < 65]
    power = pa.table(
        {
            "ts": pa.array([m * minute for m in kept], pa.timestamp("ns", tz="UTC")),
            "value": [10.0 * speeds[m] for m in kept],
        }
    )
    wind = pa.table({"ts": pa.array([m * minute for m in minutes], pa.timestamp("ns", tz="UTC")), "value": speeds})
    turbine = {"id": "p", "expected_interval_ns": minute}
    op = {"method": "impute.power_curve", "bin_width": 0.5, "min_bin": 5}
    out = tc.repair(power, turbine, 0, 120 * minute, op, wind_speed=wind, wind_speed_meta={"id": "w", "unit": "m/s"})
    assert (out["method"], out["added"], out["unrepaired"]) == ("impute.power_curve", 5, 0)
    assert out["window"].column("value").to_pylist() == [10.0 * s for s in speeds]
    assert out["ranges"] == [
        {"start_ns": 60 * minute, "end_ns": 64 * minute + 1, "changed": 0, "added": 5, "removed": 0}
    ]
    # The wind speed's rows in any order, and without metadata, give the same answer.
    again = tc.repair(power, turbine, 0, 120 * minute, {"method": "impute.power_curve"}, wind_speed=wind.take(minutes[::-1]))
    assert again["window"].equals(out["window"])
    # Where the wind speed is missing the power stays missing, and is counted.
    part = tc.repair(power, turbine, 0, 120 * minute, op, wind_speed=wind.take([m for m in minutes if m != 62]))
    assert (part["added"], part["unrepaired"]) == (4, 1)
    # As a step of a precedence the curve gets the table too.
    steps = {"method": "impute.precedence", "steps": [op, {"method": "impute.linear"}]}
    both = tc.repair(power, turbine, 0, 120 * minute, steps, wind_speed=wind.take([m for m in minutes if m != 62]))
    assert both["steps"] == [{"method": "impute.power_curve", "filled": 4}, {"method": "impute.linear", "filled": 1}]
    # Without the table the operation is refused; whether it could run is not what
    # validate_repair asks, which takes the operation and its parameters.
    with pytest.raises(ValueError, match="needs the wind speed of the turbine"):
        tc.repair(power, turbine, 0, 120 * minute, op)
    with pytest.raises(ValueError, match="needs the wind speed of the turbine"):
        tc.repair(power, turbine, 0, 120 * minute, steps)
    tc.validate_repair(turbine, op)
    tc.validate_repair(turbine, {"method": "impute.power_curve"})
    tc.validate_repair(turbine, steps)
    for bad, message in [({"bin_width": 0}, "bin_width"), ({"min_bin": 0}, "min_bin"), ({"series": "w"}, "unknown field")]:
        with pytest.raises(ValueError, match=message):
            tc.validate_repair(turbine, {"method": "impute.power_curve", **bad})


def test_repair_refuses_a_bad_operation():
    minute = 60 * 10**9
    table = pa.table({"ts": pa.array([0, minute], pa.timestamp("ns", tz="UTC")), "value": [1.0, 2.0]})
    meta = {"id": "s", "expected_interval_ns": minute}
    for op, message in [
        ({"method": "smooth"}, "unknown variant"),
        ({"method": "clamp", "minimum": 1.0}, "unknown field"),
        ({"method": "mask", "unexpected": 1}, "unknown field"),
        ({"method": "transform.affine", "scale": 0.0}, "scale"),
        ({"method": "impute.like_day", "days": 0}, "days"),
        ({"method": "impute.previous_year", "years": 5}, "years"),
        ({"method": "impute.precedence", "steps": []}, "at least one step"),
        ({"method": "impute.precedence", "steps": [{"method": "mask"}]}, "not an imputing operation"),
        ({"method": "impute.seasonal", "periods": 61}, "periods"),
        ({"method": "impute.seasonal", "period_ns": minute}, "period_ns"),
        ({"method": "impute.kalman", "max_gap_ns": 0}, "max_gap_ns"),
        ({"method": "impute.kalman", "period_ns": -1}, "period_ns"),
        ({"method": "align.resample"}, "grid_ns"),
    ]:
        with pytest.raises(ValueError, match=message):
            tc.repair(table, meta, 0, 2 * minute, op)
        with pytest.raises(ValueError, match=message):
            tc.validate_repair(meta, op)
    with pytest.raises(ValueError, match="window"):
        tc.repair(table, meta, minute, minute, {"method": "mask"})
    for op in [
        {"method": "mask"},
        {"method": "clamp", "min": 0.0},
        {"method": "dedupe", "keep": "mean"},
        {"method": "impute.linear", "max_gap_ns": 5 * minute},
        {"method": "impute.like_day", "days": 2, "same_weekday": True},
        {"method": "impute.zero"},
        {"method": "impute.previous_year", "years": 2},
        {"method": "impute.precedence", "steps": [{"method": "impute.zero"}]},
        {"method": "impute.precedence", "steps": [{"method": "impute.seasonal"}, {"method": "impute.kalman"}]},
        {"method": "impute.seasonal"},
        {"method": "impute.seasonal", "period_ns": 2 * minute, "periods": 60},
        {"method": "impute.kalman"},
        {"method": "impute.kalman", "period_ns": 1440 * minute, "periods": 2, "max_gap_ns": 5 * minute},
        {"method": "align.resample", "grid_ns": 15 * minute},
        {"method": "transform.affine", "scale": 2.0, "offset": 1.0},
    ]:
        tc.validate_repair(meta, op)
    # An interval of more than a century: the samples the operation is tried on still fit.
    tc.validate_repair({"id": "s", "expected_interval_ns": 4 * 10**18}, {"method": "mask"})
    # Without metadata there is still an interval to try the operation on.
    tc.validate_repair({"id": "s"}, {"method": "impute.like_day"})


def test_repair_precedence_reports_what_each_step_filled():
    minute = 60 * 10**9
    ts = [m * minute for m in (0, 1, 2, 3)]
    table = pa.table({"ts": pa.array(ts, pa.timestamp("ns", tz="UTC")), "value": [1.0, float("nan"), 3.0, 4.0]})
    meta = {"id": "s", "expected_interval_ns": minute}
    op = {
        "method": "impute.precedence",
        "steps": [{"method": "impute.linear", "max_gap_ns": 5 * minute}, {"method": "impute.zero"}],
    }
    out = tc.repair(table, meta, 0, 4 * minute, op)
    assert out["method"] == "impute.precedence"
    assert out["steps"] == [{"method": "impute.linear", "filled": 1}, {"method": "impute.zero", "filled": 0}]
    assert (out["changed"], out["added"], out["unrepaired"]) == (1, 0, 0)
    assert out["window"].column("value").to_pylist() == [1.0, 2.0, 3.0, 4.0]


def test_spec_064_clearsky_and_capacity_shift_runs():
    """Spec 064 through the bindings: a clear June GHI day gives its daily coverage and
    insolation ratio and no exceeding sample; a step in the daily peak over `ac_capacity`
    from 0.9 to 0.6 gives one `capacity_shift` finding; a bad parameter of each id is
    refused."""
    t0 = 1_717_200_000 * 10**9  # 2024-06-01T00:00Z
    day = 86400 * 10**9
    # A clear June day at 48°N, 0°E: a half sine of 900 W/m² around solar noon (12:00 UTC).
    ts, ghi = _daily_curve(t0, 2, 720, 900.0)
    report = tc.run_checks(
        _ns_table(ts, ghi),
        {"id": "ghi", "unit": "W/m2", "latitude": 48.0, "longitude": 0.0},
        configs=[{"id": "energy.pv.clearsky"}],
    )
    assert report["skipped"] == []
    assert report["findings"] == []
    metric_names = [m["name"] for m in report["metrics"]]
    assert metric_names.count("daylight_coverage") == 2 and metric_names.count("insolation_ratio") == 2
    coverage = [m["value"] for m in report["metrics"] if m["name"] == "daylight_coverage"]
    ratios = [m["value"] for m in report["metrics"] if m["name"] == "insolation_ratio"]
    assert coverage == [1.0, 1.0] and all(abs(r - 1.0) < 0.05 for r in ratios), (coverage, ratios)

    ts, power = _daily_curve(t0, 10, 840, 90.0)
    ts2, power2 = _daily_curve(t0 + 10 * day, 14, 840, 60.0)
    table = _ns_table([*ts, *ts2], [*power, *power2])
    meta = {"id": "pv", "unit": "kW", "ac_capacity": 100.0}
    report = tc.run_checks(table, meta, configs=[{"id": "energy.pv.capacity_shift"}])
    [finding] = report["findings"]
    assert finding["check_id"] == "energy.pv.capacity_shift"
    assert (finding["dimension"], finding["severity"]) == ("consistency", "medium")
    ev = finding["evidence"]
    assert ev["before"] == pytest.approx(0.9) and ev["after"] == pytest.approx(0.6)
    assert ev["change_pct"] == pytest.approx(-100.0 / 3.0)
    assert ev["day_of_change"] == t0 + 10 * day
    assert (finding["window"]["start"], finding["window"]["end"]) == (t0 + 10 * day, t0 + 24 * day)
    assert "fell from 90 % to 60 %" in finding["summary"]

    with pytest.raises(ValueError, match="invalid parameters for energy.pv.capacity_shift"):
        tc.run_checks(table, meta, configs=[{"id": "energy.pv.capacity_shift", "params": {"min_change": 2}}])
    with pytest.raises(ValueError, match="invalid parameters for energy.pv.clearsky"):
        tc.run_checks(table, meta, configs=[{"id": "energy.pv.clearsky", "params": {"csi_max": -1}}])


def test_spec_067_reference_ratio_runs():
    """Spec 067 through the bindings: a plant sensor at 95 % of its reference for ten days
    gives one `soiling` finding and a `ratio` metric per judged day; a bad parameter and a
    bad reference group are refused."""
    t0 = 1_717_200_000 * 10**9  # 2024-06-01T00:00Z
    day = 86400 * 10**9
    ts, reference = _daily_curve(t0, 14, 720, 800.0)
    plant = [v * (0.95 if 2 <= i // 144 <= 11 else 1.0) for i, v in enumerate(reference)]
    tables = {"plant": _ns_table(ts, plant), "ref": _ns_table(ts, reference)}
    metas = {
        "plant": {"id": "plant", "name": "Plant GHI", "unit": "W/m2"},
        "ref": {"id": "ref", "name": "Reference GHI", "unit": "W/m2"},
    }
    group = {
        "id": "g-ref",
        "name": "Plant reference",
        "kind": "reference",
        "members": [
            {"series_id": "plant", "role": "plant"},
            {"series_id": "ref", "role": "reference"},
        ],
    }
    configs = [{"id": "energy.pv.reference_ratio"}]
    out = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert out["groups_skipped"] == []
    [finding] = out["reports"]["plant"]["findings"]
    assert finding["check_id"] == "energy.pv.reference_ratio"
    assert (finding["dimension"], finding["severity"]) == ("consistency", "medium")
    ev = finding["evidence"]
    assert ev["rule"] == "soiling" and ev["days"] == 10
    assert ev["loss_pct"] == pytest.approx(5.0) and ev["limit_pct"] == pytest.approx(3.0)
    assert ev["worst_ratio"] == pytest.approx(0.95) and ev["clean_ratio"] == pytest.approx(1.0)
    assert ev["worst_day"] == t0 + 2 * day
    assert (finding["window"]["start"], finding["window"]["end"]) == (t0 + 2 * day, t0 + 12 * day)
    assert ev["group_id"] == "g-ref" and ev["members"] == ["plant", "ref"]
    ratios = [m for m in out["reports"]["plant"]["metrics"] if m["name"] == "ratio"]
    assert len(ratios) == 14 and ratios[0]["value"] == pytest.approx(1.0)
    assert ratios[2]["value"] == pytest.approx(0.95)

    with pytest.raises(ValueError, match="invalid parameters for energy.pv.reference_ratio"):
        tc.run_checks_multi(
            tables, metas, [group], configs=[{"id": "energy.pv.reference_ratio", "params": {"soiling_loss": 2}}]
        )
    same_role = [{"series_id": "plant", "role": "plant"}, {"series_id": "ref", "role": "plant"}]
    with pytest.raises(ValueError, match="exactly one plant and one reference"):
        tc.run_checks_multi(tables, metas, [dict(group, members=same_role)], configs=configs)
    wrong_role = [{"series_id": "plant", "role": "plant"}, {"series_id": "ref", "role": "ghi"}]
    with pytest.raises(ValueError, match="`plant`, `reference` and `power` only"):
        tc.run_checks_multi(tables, metas, [dict(group, members=wrong_role)], configs=configs)


def test_spec_068_performance_ratio_runs():
    """Spec 068 through the bindings: a plant of 100 kW at PR 0.6 for ten days against its
    reference gives one `low_pr` finding and a `pr` and `gap_pct` metric per judged day; a
    reference group without power is skipped; a bad parameter and a second power are refused."""
    t0 = 1_717_200_000 * 10**9  # 2024-06-01T00:00Z
    day = 86400 * 10**9
    ts, reference = _daily_curve(t0, 14, 720, 800.0)
    plant = [v * 0.98 for v in reference]
    power = [v / 1000.0 * 100.0 * (0.6 if 2 <= i // 144 <= 11 else 0.8) for i, v in enumerate(reference)]
    tables = {
        "plant": _ns_table(ts, plant),
        "ref": _ns_table(ts, reference),
        "power": _ns_table(ts, power),
        "power2": _ns_table(ts, power),
    }
    metas = {
        "plant": {"id": "plant", "name": "Plant GHI", "unit": "W/m2"},
        "ref": {"id": "ref", "name": "Reference GHI", "unit": "W/m2"},
        "power": {"id": "power", "name": "Plant power", "unit": "kW", "ac_capacity": 100.0},
        "power2": {"id": "power2", "name": "Plant power 2", "unit": "kW", "ac_capacity": 100.0},
    }
    members = [
        {"series_id": "plant", "role": "plant"},
        {"series_id": "ref", "role": "reference"},
        {"series_id": "power", "role": "power"},
    ]
    group = {"id": "g-ref", "name": "Plant reference", "kind": "reference", "members": members}
    configs = [{"id": "energy.pv.performance_ratio"}]
    out = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert out["groups_skipped"] == []
    [finding] = out["reports"]["power"]["findings"]
    assert finding["check_id"] == "energy.pv.performance_ratio"
    assert (finding["dimension"], finding["severity"]) == ("consistency", "medium")
    ev = finding["evidence"]
    assert ev["rule"] == "low_pr" and ev["days"] == 10
    assert ev["mean_pr"] == pytest.approx(0.6) and ev["worst_pr"] == pytest.approx(0.6)
    assert ev["limit"] == pytest.approx(0.7) and ev["gap_pct"] == pytest.approx(0.0, abs=1e-6)
    assert ev["worst_day"] == t0 + 2 * day
    assert (finding["window"]["start"], finding["window"]["end"]) == (t0 + 2 * day, t0 + 12 * day)
    assert ev["group_id"] == "g-ref" and ev["members"] == ["plant", "ref", "power"]
    prs = [m for m in out["reports"]["power"]["metrics"] if m["name"] == "pr"]
    gaps = [m for m in out["reports"]["power"]["metrics"] if m["name"] == "gap_pct"]
    assert len(prs) == 14 and len(gaps) == 14
    assert prs[0]["value"] == pytest.approx(0.8) and prs[2]["value"] == pytest.approx(0.6)
    assert all(g["value"] == pytest.approx(0.0, abs=1e-6) for g in gaps)

    # A reference group without a power series: the check is skipped with its reason.
    skipped = tc.run_checks_multi(tables, metas, [dict(group, members=members[:2])], configs=configs)
    assert skipped["reports"]["plant"]["skipped"] == [
        {"check_id": "energy.pv.performance_ratio", "missing": "no power series in the group"}
    ]

    with pytest.raises(ValueError, match="invalid parameters for energy.pv.performance_ratio"):
        tc.run_checks_multi(
            tables, metas, [group], configs=[{"id": "energy.pv.performance_ratio", "params": {"max_gap": 0}}]
        )
    two_power = members + [{"series_id": "power2", "role": "power"}]
    with pytest.raises(ValueError, match="at most one power series"):
        tc.run_checks_multi(tables, metas, [dict(group, members=two_power)], configs=configs)


def test_spec_071_statistics_channels_runs():
    """Spec 071 through the bindings: a mean with a min and a std channel; two bins where the
    minimum is above the mean give one `min_above_mean` finding on the min series and per-day
    `implausible_samples` metrics; a bad parameter and a bad group are refused."""
    t0 = 1_717_200_000 * 10**9  # 2024-06-01T00:00Z
    step = 10 * 60 * 10**9
    ts = [t0 + i * step for i in range(2 * 144)]
    mean = [6.0 + (i % 5) * 0.2 for i in range(len(ts))]
    low = [m - 0.5 for m in mean]
    for k in (20, 21):
        low[k] = mean[k] + 0.4
    std = [0.2] * len(ts)
    tables = {"ws": _ns_table(ts, mean), "ws-min": _ns_table(ts, low), "ws-std": _ns_table(ts, std)}
    metas = {
        "ws": {"id": "ws", "name": "WT 1 wind speed", "unit": "m/s"},
        "ws-min": {"id": "ws-min", "name": "WT 1 wind speed min", "unit": "m/s"},
        "ws-std": {"id": "ws-std", "name": "WT 1 wind speed std", "unit": "m/s"},
    }
    group = {
        "id": "g-ws",
        "name": "WT 1 statistics",
        "kind": "statistics",
        "members": [
            {"series_id": "ws", "role": "mean"},
            {"series_id": "ws-min", "role": "min"},
            {"series_id": "ws-std", "role": "std"},
        ],
    }
    configs = [{"id": "tby.statistics_channels"}]
    out = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert out["groups_skipped"] == []
    (f,) = out["reports"]["ws-min"]["findings"]
    assert (f["check_id"], f["dimension"], f["severity"]) == (
        "tby.statistics_channels",
        "plausibility",
        "medium",
    )
    assert f["window"] == {"start": t0 + 20 * step, "end": t0 + 22 * step}
    assert f["evidence"]["rule"] == "min_above_mean" and f["evidence"]["samples"] == 2
    assert f["evidence"]["channel"] == "min" and f["evidence"]["tolerance"] == 0.001
    assert f["summary"].startswith("WT 1 wind speed min is above WT 1 wind speed for 20m from ")
    metrics = [m for m in out["reports"]["ws-min"]["metrics"] if m["check_id"] == "tby.statistics_channels"]
    assert [m["name"] for m in metrics] == ["implausible_samples", "implausible_samples"]
    assert [m["value"] for m in metrics] == [2.0, 0.0]
    assert out["reports"]["ws"]["findings"] == [] and out["reports"]["ws-std"]["findings"] == []
    # A channel in another unit skips the group with the member's name and unit.
    out = tc.run_checks_multi(tables, {**metas, "ws-min": {"id": "ws-min", "name": "WT 1 wind speed min", "unit": "km/h"}}, [group], configs=configs)
    assert out["reports"]["ws"]["findings"] == []
    assert {"check_id": "tby.statistics_channels", "missing": "WT 1 wind speed min is in km/h, not m/s"} in out["reports"]["ws"]["skipped"]
    with pytest.raises(ValueError, match="tolerance must be a number of 0 or more"):
        tc.run_checks_multi(tables, metas, [group], configs=[{"id": "tby.statistics_channels", "params": {"tolerance": -1}}])
    with pytest.raises(ValueError, match="exactly one mean series"):
        bad = [{"series_id": "ws", "role": "min"}, {"series_id": "ws-min", "role": "max"}]
        tc.run_checks_multi(tables, metas, [dict(group, members=bad)], configs=configs)
    with pytest.raises(ValueError, match="at most one min, one max and one std series"):
        bad = [
            {"series_id": "ws", "role": "mean"},
            {"series_id": "ws-min", "role": "min"},
            {"series_id": "ws-std", "role": "min"},
        ]
        tc.run_checks_multi(tables, metas, [dict(group, members=bad)], configs=configs)


def test_spec_070_performance_trend_runs():
    """Spec 070 through the bindings: a plant of 100 kW whose PR falls from 0.9 to 0.7 over 30
    days against its reference gives one `declining_pr` finding; a flat PR gives none; a
    reference group without power is skipped; a bad parameter is refused."""
    t0 = 1_717_200_000 * 10**9  # 2024-06-01T00:00Z
    day = 86400 * 10**9
    ts, reference = _daily_curve(t0, 30, 720, 800.0)
    plant = [v * 0.98 for v in reference]
    power = [
        v / 1000.0 * 100.0 * (0.9 - 0.2 * (i // 144) / 29.0) for i, v in enumerate(reference)
    ]
    flat = [v / 1000.0 * 100.0 * 0.8 for v in reference]
    tables = {
        "plant": _ns_table(ts, plant),
        "ref": _ns_table(ts, reference),
        "power": _ns_table(ts, power),
        "flat": _ns_table(ts, flat),
    }
    metas = {
        "plant": {"id": "plant", "name": "Plant GHI", "unit": "W/m2"},
        "ref": {"id": "ref", "name": "Reference GHI", "unit": "W/m2"},
        "power": {"id": "power", "name": "Plant power", "unit": "kW", "ac_capacity": 100.0},
        "flat": {"id": "flat", "name": "Plant power flat", "unit": "kW", "ac_capacity": 100.0},
    }
    members = [
        {"series_id": "plant", "role": "plant"},
        {"series_id": "ref", "role": "reference"},
        {"series_id": "power", "role": "power"},
    ]
    group = {"id": "g-ref", "name": "Plant reference", "kind": "reference", "members": members}
    configs = [{"id": "energy.pv.performance_trend"}]
    out = tc.run_checks_multi(tables, metas, [group], configs=configs)
    assert out["groups_skipped"] == []
    [finding] = out["reports"]["power"]["findings"]
    assert finding["check_id"] == "energy.pv.performance_trend"
    assert (finding["dimension"], finding["severity"]) == ("consistency", "medium")
    ev = finding["evidence"]
    assert ev["rule"] == "declining_pr" and ev["days"] == 30
    assert ev["drop"] == pytest.approx(0.2, abs=1e-6)
    assert ev["slope_per_day"] == pytest.approx(-0.2 / 29.0, abs=1e-6)
    assert ev["first_pr"] == pytest.approx(0.9, abs=1e-6)
    assert ev["last_pr"] == pytest.approx(0.7, abs=1e-6)
    assert ev["limit"] == pytest.approx(0.05)
    assert (finding["window"]["start"], finding["window"]["end"]) == (t0, t0 + 30 * day)
    assert ev["group_id"] == "g-ref" and ev["members"] == ["plant", "ref", "power"]
    assert [m for m in out["reports"]["power"]["metrics"] if m["name"] == "pr"] == []

    # A flat PR at 0.8: no finding.
    flat_members = [
        {"series_id": "plant", "role": "plant"},
        {"series_id": "ref", "role": "reference"},
        {"series_id": "flat", "role": "power"},
    ]
    quiet = tc.run_checks_multi(tables, metas, [dict(group, members=flat_members)], configs=configs)
    assert quiet["reports"]["flat"]["findings"] == []

    # A reference group without a power series: the check is skipped with its reason.
    skipped = tc.run_checks_multi(tables, metas, [dict(group, members=members[:2])], configs=configs)
    assert skipped["reports"]["plant"]["skipped"] == [
        {"check_id": "energy.pv.performance_trend", "missing": "no power series in the group"}
    ]

    with pytest.raises(ValueError, match="invalid parameters for energy.pv.performance_trend"):
        tc.run_checks_multi(
            tables, metas, [group], configs=[{"id": "energy.pv.performance_trend", "params": {"max_drop": 0}}]
        )


def test_spec_075_compression_in_the_meta():
    """Spec 075: a pressure tag as a client retrieves it from a compressing historian, two days at one
    minute: flowing (noisy), steady for 3 h and 2 h, lines between archived points, and frozen for 10 h.
    With the compression in the metadata the flat runs within CompMax and the lines are said once each."""
    t0, step = 1_717_200_000 * 10**9, 60 * 10**9
    knots = [0.0, 2.0, 1.0, 3.0, 0.5, 2.5, 1.5, 3.5]

    def noisy(i):
        return 180 + 0.7 * math.sin(1.7 * i) + 0.4 * math.sin(0.31 * i)

    def line(i):
        k, at = divmod(i, 30)
        a, b = knots[k % 8], knots[(k + 1) % 8]
        return 180 + a + (b - a) * at / 30

    values = (
        [noisy(i) for i in range(360)]
        + [183.0] * 180
        + [line(i) for i in range(600)]
        + [noisy(i) for i in range(360)]
        + [181.0] * 600
        + [noisy(i) for i in range(300)]
        + [183.0] * 120
        + [line(i) for i in range(360)]
    )
    assert len(values) == 2880
    table = _ns_table([t0 + i * step for i in range(len(values))], values)
    checks = ["tby.flatline", "tby.interpolation_artifacts", "tby.resolution_loss"]
    configs = [{"id": c} for c in checks]
    meta = {"id": "p", "unit": "bar"}
    compression = {"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_ns": 8 * 3600 * 10**9}

    def by_check(report):
        return {c: [f for f in report["findings"] if f["check_id"] == c] for c in checks}

    plain = by_check(tc.run_checks(table, meta, configs=configs))
    assert [f["evidence"]["run_samples"] for f in plain["tby.flatline"]] == [180, 600, 120]
    # Spec 074 groups the linear runs within `merge_gap` (1 h here) into episodes: the two
    # straight stretches are two episodes, not the 32 runs.
    plain_lines = plain["tby.interpolation_artifacts"]
    assert [(f["evidence"]["samples"], f["evidence"]["runs"]) for f in plain_lines] == [(600, 20), (360, 12)]
    assert {f["severity"] for f in plain["tby.flatline"] + plain["tby.interpolation_artifacts"]} == {"high", "medium"}
    assert plain["tby.resolution_loss"] == []

    report = tc.run_checks(table, dict(meta, compression=compression), configs=configs)
    found = by_check(report)
    stuck, held_back = found["tby.flatline"]
    assert (stuck["severity"], stuck["evidence"]["run_samples"]) == ("high", 600)
    assert stuck["evidence"]["compression"] == compression
    assert "for 10h (600 samples), longer than CompMax (CompDev 0.2, ExcDev 0.1, CompMax 8h)" in stuck["summary"]
    assert held_back["severity"] == "low"
    assert held_back["window"] == {"start": t0 + 360 * step, "end": t0 + 2520 * step}
    assert held_back["evidence"] == {
        "rule": "compressed",
        "explained_by_compression": True,
        "compression": compression,
        "compressed_runs": 2,
        "run_samples": 300,
        "longest_run_ns": 3 * 3600 * 10**9,
    }
    assert held_back["summary"].startswith("2 flat runs (300 samples, the longest 3h) within CompMax")
    (lines,) = found["tby.interpolation_artifacts"]
    assert (lines["severity"], lines["evidence"]["explained_by_compression"]) == ("low", True)
    assert lines["evidence"]["compression"] == compression
    assert lines["evidence"]["linear_runs"] == 32
    assert lines["evidence"]["linear_share"] == pytest.approx(960 / 2880, abs=0.01)
    assert lines["summary"].startswith("33% of the samples lie on 32 straight lines (the longest 31m)")
    assert found["tby.resolution_loss"] == []
    metrics = {(m["check_id"], m["name"]): m["value"] for m in report["metrics"]}
    assert metrics["tby.flatline", "compressed_runs"] == 2
    assert metrics["tby.interpolation_artifacts", "compression_linear_share"] == lines["evidence"]["linear_share"]
    assert metrics["tby.interpolation_artifacts", "linear_share"] == lines["evidence"]["linear_share"]

    # A compression that does not compress is none: the report is the one without the key.
    idle = tc.run_checks(table, dict(meta, compression={"comp_dev": 0, "comp_max_ns": 60 * 10**9}), configs=configs)
    assert idle == tc.run_checks(table, meta, configs=configs)
    # The same through the multi-series entry point.
    multi = tc.run_checks_multi({"p": table}, {"p": dict(meta, compression=compression)}, configs=configs)
    assert multi["reports"]["p"]["findings"] == report["findings"]
    # Refused wherever a frame is built: a negative deviation, a CompMax that is not above 0.
    for bad, field in (({"comp_dev": -0.2}, "comp_dev"), ({"exc_dev": -1}, "exc_dev"), ({"comp_max_ns": 0}, "comp_max_ns")):
        with pytest.raises(ValueError, match=f"series p: compression.{field} must be"):
            tc.run_checks(table, dict(meta, compression=bad), configs=configs)
    with pytest.raises(ValueError):
        tc.run_checks(table, dict(meta, compression={"comp_dev": "wide"}), configs=configs)


def test_spec_090_operating_modes_in_the_meta():
    """Spec 090: a pump at one minute for three days that stops for six hours on the second night and is
    serviced on the third day. The meta carries the modes; the profile's ``by_mode`` round-trips."""
    t0, step, hour = 1_717_200_000 * 10**9, 60 * 10**9, 60
    values = [50 + 0.4 * math.sin(1.7 * i) + 0.3 * math.sin(0.31 * i) for i in range(3 * 1440)]
    stop, service = (1440 + hour, 1440 + 7 * hour), (2 * 1440 + 8 * hour, 2 * 1440 + 10 * hour)
    values[stop[0] : stop[1]] = [0.2] * (stop[1] - stop[0])
    values[service[0] : service[1]] = [120.0] * (service[1] - service[0])
    at = lambda i: t0 + i * step  # noqa: E731
    table = _ns_table([at(i) for i in range(len(values))], values)
    meta = {"id": "p", "unit": "bar"}
    modes = {
        "idle": {"below": 0.5, "min_duration_ns": 10 * step},
        "maintenance": [{"from_ns": at(service[0]), "to_ns": at(service[1])}],
    }
    configs = [{"id": c} for c in ("tby.flatline", "tby.operational_range", "tby.physical_range")]

    plain = tc.run_checks(table, meta, configs=configs)
    assert {f["check_id"] for f in plain["findings"]} == {"tby.flatline"}
    assert all("mode" not in f["evidence"] for f in plain["findings"])
    assert plain["profile"]["by_mode"] == {}
    assert tc.modes(table, meta) == {
        "defined": False,
        "shares": {"running": 0.0, "idle": 0.0, "maintenance": 0.0},
        "windows": [],
        "truncated": False,
    }

    with_modes = dict(meta, operating_modes=modes)
    report = tc.run_checks(table, with_modes, configs=configs)
    assert report["findings"] == []
    metrics = {m["name"]: m["value"] for m in report["metrics"] if m["check_id"] == "tby.operating_modes"}
    assert metrics == {"idle_fraction": 360 / 4320, "maintenance_fraction": 120 / 4320}
    by_mode = report["profile"]["by_mode"]
    assert sorted(by_mode) == ["idle", "running"]
    assert (by_mode["idle"]["min"], by_mode["idle"]["max"], by_mode["idle"]["n_finite"]) == (0.2, 0.2, 360)
    assert by_mode["running"]["min"] > 49 and by_mode["running"]["max"] < 51
    assert by_mode["running"]["n_finite"] == 4320 - 360 - 120
    assert (report["profile"]["min"], report["profile"]["max"]) == (0.2, 120.0)
    assert tc.profile(table, with_modes)["by_mode"] == by_mode
    assert report["profile"]["modes"] == {
        "idle": {"below": 0.5, "above": None, "min_duration_ns": 10 * step},
        "maintenance": modes["maintenance"],
    }
    assert plain["profile"]["modes"] is None

    # A stored profile with its by_mode is what the multi run judges against: the same report. A profile
    # stored before the modes (no by_mode) makes the checks profile the running samples themselves.
    stored = {"p": report["profile"]}
    multi = tc.run_checks_multi({"p": table}, {"p": with_modes}, configs=configs, profiles=stored)
    assert multi["reports"]["p"]["findings"] == []
    kept = multi["reports"]["p"]["profile"]
    assert sorted(kept["by_mode"]) == ["idle", "running"] and kept["modes"] == report["profile"]["modes"]
    # A float may come back from the JSON a last digit off, so the statistics are compared closely.
    for mode in ("idle", "running"):
        assert kept["by_mode"][mode]["n_finite"] == by_mode[mode]["n_finite"]
        for key in ("min", "max", "median", "mad", "p001", "p999", "quantiles"):
            assert kept["by_mode"][mode][key] == pytest.approx(by_mode[mode][key], rel=1e-12)
    excursion = list(values)
    excursion[600:660] = [80.0 + 0.01 * i for i in range(60)]
    faulty = _ns_table([at(i) for i in range(len(values))], excursion)
    found = tc.run_checks_multi({"p": faulty}, {"p": with_modes}, configs=configs, profiles=stored)
    (finding,) = found["reports"]["p"]["findings"]
    assert (finding["check_id"], finding["evidence"]["mode"]) == ("tby.operational_range", "running")
    assert (finding["evidence"]["baseline"], finding["evidence"]["count"]) == ("baseline", 60)
    old = {"p": {k: v for k, v in report["profile"].items() if k not in ("by_mode", "modes")}}
    quiet = tc.run_checks_multi({"p": table}, {"p": with_modes}, configs=configs, profiles=old)
    assert quiet["reports"]["p"]["findings"] == []

    # The windows, the newest first, cut to a window and to a limit.
    listed = tc.modes(table, with_modes)
    assert listed == {
        "defined": True,
        "shares": {"running": (4320 - 480) / 4320, "idle": 360 / 4320, "maintenance": 120 / 4320},
        "windows": [
            {"mode": "maintenance", "from_ns": at(service[0]), "to_ns": at(service[1])},
            {"mode": "idle", "from_ns": at(stop[0]), "to_ns": at(stop[1])},
        ],
        "truncated": False,
    }
    cut = tc.modes(table, with_modes, window=(at(stop[0] + 30), at(service[0] + 30)))
    assert cut["windows"] == [
        {"mode": "maintenance", "from_ns": at(service[0]), "to_ns": at(service[0] + 30)},
        {"mode": "idle", "from_ns": at(stop[0] + 30), "to_ns": at(stop[1])},
    ]
    first = tc.modes(table, with_modes, limit=1)
    assert first["truncated"] and [w["mode"] for w in first["windows"]] == ["maintenance"]

    # An empty definition is none; one the core cannot use is refused where the meta enters it.
    assert tc.run_checks(table, dict(meta, operating_modes={}), configs=configs)["findings"] == plain["findings"]
    for bad, message in [
        ({"idle": {"below": 1, "above": 2}}, "takes one of below and above"),
        ({"idle": {}}, "needs below or above"),
        ({"idle": {"below": 1, "min_duration_ns": 0}}, "min_duration_ns must be above 0"),
        ({"maintenance": [{"from_ns": 5, "to_ns": 5}]}, "from must be before its to"),
    ]:
        with pytest.raises(ValueError, match=f"series p: operating_modes.*{message}"):
            tc.run_checks(table, dict(meta, operating_modes=bad), configs=configs)
