"""`compression_of`: how the historian compressed a series, from its stored metadata (spec 075)."""

from __future__ import annotations

from typing import Any

import pytest
from structlog.testing import capture_logs

from tabayyun import core
from tabayyun.services import series as series_service
from tabayyun.services.series import compression_of

HOUR_NS = 3600 * 10**9
# What the PI Web API connector's metadata import stores for a point with PI's defaults.
PI_DEFAULTS = {
    "excdev": 0.1,
    "excdevpercent": 0.05,
    "excmin": 0,
    "excmax": 600,
    "compdev": 0.2,
    "compdevpercent": 0.1,
    "compmin": 0,
    "compmax": 28800,
    "compressing": 1,
    "description": "Inlet flow",
}


def settings(found: core.CompressionIn | None) -> tuple[float | None, float | None, int | None] | None:
    return None if found is None else (found.exc_dev, found.comp_dev, found.comp_max_ns)


def test_the_users_key_in_the_series_unit_and_seconds():
    found = compression_of({"compression": {"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_s": 28800}})
    assert settings(found) == (0.1, 0.2, 8 * HOUR_NS)
    # Each key is optional; integers and fractions of a second are numbers too.
    assert settings(compression_of({"compression": {"comp_dev": 1}})) == (None, 1.0, None)
    assert settings(compression_of({"compression": {"comp_max_s": 0.5}})) == (None, None, 500_000_000)
    assert settings(compression_of({"compression": {"exc_dev": 0, "comp_dev": 0}})) == (0.0, 0.0, None)


def test_the_users_key_wins_over_the_pi_attributes():
    metadata = {"compression": {"comp_dev": 0.5}, "pi_web_api": PI_DEFAULTS}
    assert settings(compression_of(metadata)) == (None, 0.5, None)
    # An empty object says "not compressed", whatever PI's attributes say.
    assert compression_of({"compression": {}, "pi_web_api": PI_DEFAULTS}) is None
    # A key that is no object is no user's key: PI's attributes are read.
    for not_an_object in (None, "swinging door", 0.2, [0.2], True):
        metadata = {"compression": not_an_object, "pi_web_api": PI_DEFAULTS}
        assert settings(compression_of(metadata)) == (0.1, 0.2, 8 * HOUR_NS), not_an_object


def test_pi_attributes_map_in_engineering_units_and_seconds():
    assert settings(compression_of({"pi_web_api": PI_DEFAULTS})) == (0.1, 0.2, 8 * HOUR_NS)
    # The percent attributes are not used: without the engineering-unit ones there is nothing.
    percent_only = {"excdevpercent": 0.05, "compdevpercent": 0.1, "span": 200.0}
    assert compression_of({"pi_web_api": percent_only}) is None
    # A point whose attributes were not all read.
    assert settings(compression_of({"pi_web_api": {"compdev": 0.2}})) == (None, 0.2, None)


@pytest.mark.parametrize("off", [0, 0.0, False])
def test_compressing_off_drops_the_archives_settings(off: Any):
    found = compression_of({"pi_web_api": {**PI_DEFAULTS, "compressing": off}})
    assert settings(found) == (0.1, None, None)
    # Without an interface dead band either, nothing remains.
    assert compression_of({"pi_web_api": {"compdev": 0.2, "compmax": 28800, "compressing": off}}) is None


@pytest.mark.parametrize("on", [1, 1.0, True, None, "ON"])
def test_compressing_on_or_unknown_keeps_them(on: Any):
    found = compression_of({"pi_web_api": {**PI_DEFAULTS, "compressing": on}})
    assert settings(found) == (0.1, 0.2, 8 * HOUR_NS)


def test_no_metadata_no_compression():
    for stored in (
        None,
        {},
        [],
        "x",
        {"tag": "PV-1"},
        {"pi_web_api": None},
        {"pi_web_api": "x"},
        {"opc_ua": {}},
    ):
        assert compression_of(stored) is None, stored


def test_a_key_that_is_no_number_is_ignored_without_a_log_line():
    with capture_logs() as events:
        found = compression_of(
            {"compression": {"exc_dev": "0.1", "comp_dev": 0.2, "comp_max_s": None, "comp_max_ns": 5}}
        )
        assert settings(found) == (None, 0.2, None)
        assert settings(compression_of({"compression": {"exc_dev": True, "comp_dev": [0.2]}})) is None
        assert settings(compression_of({"pi_web_api": {"compdev": "0.2", "excdev": {}}})) is None
    assert events == []


@pytest.mark.parametrize(
    ("stored", "kept", "dropped"),
    [
        ({"exc_dev": -0.1, "comp_dev": 0.2, "comp_max_s": 28800}, (None, 0.2, 8 * HOUR_NS), ["exc_dev"]),
        ({"exc_dev": 0.1, "comp_dev": -1, "comp_max_s": 28800}, (0.1, None, 8 * HOUR_NS), ["comp_dev"]),
        ({"exc_dev": 0.1, "comp_dev": float("nan")}, (0.1, None, None), ["comp_dev"]),
        ({"exc_dev": float("inf"), "comp_dev": 0.2}, (None, 0.2, None), ["exc_dev"]),
        ({"comp_dev": 10**400, "exc_dev": 0.1}, (0.1, None, None), ["comp_dev"]),
        ({"comp_dev": 0.2, "comp_max_s": 0}, (None, 0.2, None), ["comp_max"]),
        ({"comp_dev": 0.2, "comp_max_s": -60}, (None, 0.2, None), ["comp_max"]),
        ({"comp_dev": 0.2, "comp_max_s": 1e-10}, (None, 0.2, None), ["comp_max"]),
        ({"comp_dev": 0.2, "comp_max_s": 1e10}, (None, 0.2, None), ["comp_max"]),
        ({"comp_dev": 0.2, "comp_max_s": 1e300}, (None, 0.2, None), ["comp_max"]),
        ({"comp_dev": 0.2, "comp_max_s": 10**400}, (None, 0.2, None), ["comp_max"]),
        ({"comp_dev": 0.2, "comp_max_s": float("nan")}, (None, 0.2, None), ["comp_max"]),
        ({"exc_dev": -1, "comp_dev": -1, "comp_max_s": -1}, None, ["exc_dev", "comp_dev", "comp_max"]),
    ],
)
def test_bad_values_are_dropped_one_by_one_with_a_log_line(stored, kept, dropped):
    with capture_logs() as events:
        found = compression_of({"compression": stored}, series_id="FIC101")
    assert settings(found) == kept
    assert [(e["event"], e["log_level"], e["key"]) for e in events] == [
        ("series.compression_ignored", "warning", key) for key in dropped
    ]
    assert all(e["series_id"] == "FIC101" and e["source"] == "compression" and e["reason"] for e in events)
    # What is left is what the core accepts.
    if found is not None:
        core.SeriesMetaIn(id="s", compression=found)


def test_bad_pi_attributes_are_dropped_the_same_way():
    with capture_logs() as events:
        found = compression_of({"pi_web_api": {**PI_DEFAULTS, "compdev": -0.2, "compmax": 0}})
    assert settings(found) == (0.1, None, None)
    assert [(e["event"], e["source"], e["key"]) for e in events] == [
        ("series.compression_ignored", "pi_web_api", "comp_dev"),
        ("series.compression_ignored", "pi_web_api", "comp_max"),
    ]


def test_meta_for_core_carries_the_compression_to_the_core():
    meta = series_service.meta_for_core("s", {"metadata": {"pi_web_api": PI_DEFAULTS}})
    assert settings(meta.compression) == (0.1, 0.2, 8 * HOUR_NS)
    dumped = meta.model_dump(exclude_none=True)
    assert dumped["compression"] == {"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_ns": 8 * HOUR_NS}
    # Only the keys that are set reach the core, and no key at all without compression.
    meta = series_service.meta_for_core("s", {"metadata": {"compression": {"comp_dev": 0.2}}})
    assert meta.model_dump(exclude_none=True)["compression"] == {"comp_dev": 0.2}
    assert "compression" not in series_service.meta_for_core("s", {"metadata": {}}).model_dump(
        exclude_none=True
    )
    assert "compression" not in series_service.meta_for_core("s", {}).model_dump(exclude_none=True)
    # The compression does not depend on the other keys of the object, and the other way round.
    meta = series_service.meta_for_core(
        "s", {"metadata": {"compression": {"comp_dev": -1}, "ac_capacity": 80}}
    )
    assert (meta.compression, meta.ac_capacity) == (None, 80.0)


def test_the_core_runs_with_it_and_refuses_what_the_api_model_refuses():
    import pyarrow as pa

    minute = 60 * 10**9
    values = [50.0 + (i * 7919 % 101) / 10 for i in range(600)]
    values[100:280] = [42.0] * 180
    table = pa.table(
        {"ts": pa.array([i * minute for i in range(600)], pa.timestamp("ns", tz="UTC")), "value": values}
    )
    meta = series_service.meta_for_core("s", {"metadata": {"pi_web_api": PI_DEFAULTS}})
    report = core.run_checks(table, meta, [core.CheckConfigIn(id="tby.flatline")])
    (found,) = report.findings
    assert (found.severity, found.evidence["rule"], found.evidence["compressed_runs"]) == (
        "low",
        "compressed",
        1,
    )
    assert found.evidence["compression"] == {"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_ns": 8 * HOUR_NS}
    plain = core.run_checks(table, core.SeriesMetaIn(id="s"), [core.CheckConfigIn(id="tby.flatline")])
    assert [f.severity for f in plain.findings] == ["high"]
    for bad in ({"comp_dev": -0.1}, {"exc_dev": float("nan")}, {"comp_max_ns": 0}, {"comp_max_ns": 2**63}):
        with pytest.raises(ValueError):
            core.CompressionIn(**bad)
