"""`operating_modes` of a series' metadata (spec 090): what a PATCH refuses, what the core gets."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tabayyun import core
from tabayyun.db.models import Series
from tabayyun.services import baselines, corrections
from tabayyun.services import series as series_service
from tabayyun.services.series import MetadataError, operating_modes_of, validate_operating_modes

MINUTE_NS = 60 * 10**9
FIELD = "metadata.operating_modes"
WINDOW = {"from": "2026-12-01T06:00:00Z", "to": "2026-12-03T18:00:00Z", "note": "seal change"}
# 2026-12-01T06:00:00Z and 2026-12-03T18:00:00Z in ns.
WINDOW_NS = (1_796_104_800 * 10**9, 1_796_320_800 * 10**9)


def refused(modes: Any) -> tuple[str, str]:
    """The field and the message a definition is refused with."""
    with pytest.raises(MetadataError) as caught:
        validate_operating_modes({"operating_modes": modes})
    assert operating_modes_of({"operating_modes": modes}) is None
    return caught.value.field, caught.value.message


def test_a_definition_in_the_cores_form():
    found = operating_modes_of(
        {"operating_modes": {"idle": {"below": 0.5, "min_duration": "10m"}, "maintenance": [WINDOW]}}
    )
    assert found == core.OperatingModesIn(
        idle=core.IdleModeIn(below=0.5, min_duration_ns=10 * MINUTE_NS),
        maintenance=[core.MaintenanceWindowIn(from_ns=WINDOW_NS[0], to_ns=WINDOW_NS[1])],
    )
    assert found is not None
    # What the binding gets: no null key, no note.
    assert found.model_dump(exclude_none=True) == {
        "idle": {"below": 0.5, "min_duration_ns": 10 * MINUTE_NS},
        "maintenance": [{"from_ns": WINDOW_NS[0], "to_ns": WINDOW_NS[1]}],
    }
    # `above`, an integer threshold, the default duration of ten minutes, the limits of it.
    above = operating_modes_of({"operating_modes": {"idle": {"above": 99}}})
    assert above == core.OperatingModesIn(idle=core.IdleModeIn(above=99.0, min_duration_ns=10 * MINUTE_NS))
    for text, ns in (("30s", 30 * 10**9), ("30d", 30 * 86_400 * 10**9), ("1.5h", 90 * MINUTE_NS)):
        found = operating_modes_of({"operating_modes": {"idle": {"below": 0, "min_duration": text}}})
        assert found is not None and found.idle is not None and found.idle.min_duration_ns == ns
    # A null beside the other threshold is as if it were absent.
    assert operating_modes_of({"operating_modes": {"idle": {"below": None, "above": 1}}}) == above.model_copy(
        update={"idle": core.IdleModeIn(above=1.0, min_duration_ns=10 * MINUTE_NS)}
    )
    # An offset and a fraction of a second are read exactly.
    window = {"from": "2026-12-01T08:00:00.000000001+02:00", "to": "2026-12-01T06:00:01Z"}
    found = operating_modes_of({"operating_modes": {"maintenance": [window]}})
    assert found is not None and (found.maintenance[0].from_ns, found.maintenance[0].to_ns) == (
        WINDOW_NS[0] + 1,
        WINDOW_NS[0] + 10**9,
    )


@pytest.mark.parametrize("metadata", [{}, {"tag": "P-1"}, {"operating_modes": {}}, None, [], "x"])
def test_an_empty_or_absent_definition_is_none(metadata: Any):
    assert operating_modes_of(metadata) is None
    if isinstance(metadata, dict):
        validate_operating_modes(metadata)


def test_empty_parts_define_nothing():
    for modes in ({"idle": None}, {"maintenance": []}, {"idle": None, "maintenance": None}):
        validate_operating_modes({"operating_modes": modes})
        assert operating_modes_of({"operating_modes": modes}) is None


@pytest.mark.parametrize(
    ("modes", "field", "message"),
    [
        ([], FIELD, "must be an object"),
        ("idle", FIELD, "must be an object"),
        ({"standby": {}}, f"{FIELD}.standby", "unknown key"),
        ({"idle": []}, f"{FIELD}.idle", "must be an object"),
        ({"idle": {}}, f"{FIELD}.idle", "exactly one of below and above"),
        ({"idle": {"min_duration": "10m"}}, f"{FIELD}.idle", "exactly one of below and above"),
        ({"idle": {"below": 1, "above": 2}}, f"{FIELD}.idle", "exactly one of below and above"),
        ({"idle": {"below": "low"}}, f"{FIELD}.idle.below", "finite number"),
        ({"idle": {"below": True}}, f"{FIELD}.idle.below", "finite number"),
        ({"idle": {"above": float("nan")}}, f"{FIELD}.idle.above", "finite number"),
        ({"idle": {"above": float("inf")}}, f"{FIELD}.idle.above", "finite number"),
        ({"idle": {"above": 10**400}}, f"{FIELD}.idle.above", "finite number"),
        ({"idle": {"below": 1, "hold": "5m"}}, f"{FIELD}.idle.hold", "unknown key"),
        ({"idle": {"below": 1, "min_duration": 600}}, f"{FIELD}.idle.min_duration", "from 30s to 30d"),
        ({"idle": {"below": 1, "min_duration": "soon"}}, f"{FIELD}.idle.min_duration", "from 30s to 30d"),
        ({"idle": {"below": 1, "min_duration": "auto"}}, f"{FIELD}.idle.min_duration", "from 30s to 30d"),
        ({"idle": {"below": 1, "min_duration": "29s"}}, f"{FIELD}.idle.min_duration", "from 30s to 30d"),
        ({"idle": {"below": 1, "min_duration": "31d"}}, f"{FIELD}.idle.min_duration", "from 30s to 30d"),
        ({"idle": {"below": 1, "min_duration": None}}, f"{FIELD}.idle.min_duration", "from 30s to 30d"),
        ({"maintenance": {}}, f"{FIELD}.maintenance", "must be a list"),
        ({"maintenance": [WINDOW] * 201}, f"{FIELD}.maintenance", "at most 200 windows"),
        ({"maintenance": ["monday"]}, f"{FIELD}.maintenance[0]", "must be an object"),
        ({"maintenance": [WINDOW, {"from": WINDOW["from"]}]}, f"{FIELD}.maintenance[1].to", "RFC 3339"),
        ({"maintenance": [{"to": WINDOW["to"]}]}, f"{FIELD}.maintenance[0].from", "RFC 3339"),
        ({"maintenance": [WINDOW | {"from": "2026-12-01"}]}, f"{FIELD}.maintenance[0].from", "RFC 3339"),
        # No offset: not an instant.
        (
            {"maintenance": [WINDOW | {"from": "2026-12-01T06:00:00"}]},
            f"{FIELD}.maintenance[0].from",
            "offset",
        ),
        (
            {"maintenance": [WINDOW | {"to": "2026-02-30T06:00:00Z"}]},
            f"{FIELD}.maintenance[0].to",
            "RFC 3339",
        ),
        ({"maintenance": [WINDOW | {"to": 1_796_320_800}]}, f"{FIELD}.maintenance[0].to", "RFC 3339"),
        # Outside what 64-bit nanoseconds hold.
        (
            {"maintenance": [WINDOW | {"to": "2300-01-01T00:00:00Z"}]},
            f"{FIELD}.maintenance[0].to",
            "RFC 3339",
        ),
        ({"maintenance": [WINDOW | {"to": WINDOW["from"]}]}, f"{FIELD}.maintenance[0].to", "later than from"),
        ({"maintenance": [WINDOW | {"to": "2026-11-30T06:00:00Z"}]}, f"{FIELD}.maintenance[0].to", "later"),
        ({"maintenance": [WINDOW | {"note": "x" * 201}]}, f"{FIELD}.maintenance[0].note", "at most 200"),
        ({"maintenance": [WINDOW | {"note": 7}]}, f"{FIELD}.maintenance[0].note", "at most 200"),
        ({"maintenance": [WINDOW | {"by": "Ali"}]}, f"{FIELD}.maintenance[0].by", "unknown key"),
    ],
)
def test_what_is_refused(modes: Any, field: str, message: str):
    found_field, found_message = refused(modes)
    assert found_field == field
    assert message in found_message


def test_the_limits_are_accepted():
    validate_operating_modes({"operating_modes": {"maintenance": [WINDOW] * 200}})
    validate_operating_modes({"operating_modes": {"maintenance": [WINDOW | {"note": "x" * 200}]}})
    validate_operating_modes({"operating_modes": {"maintenance": [{k: WINDOW[k] for k in ("from", "to")}]}})


def series(metadata: dict[str, Any], **columns: Any) -> Series:
    return Series(
        id=uuid.uuid4(), external_id="pump", name="pump", kind="measurement", metadata_=metadata, **columns
    )


def test_meta_for_core_carries_the_modes_and_ignores_a_stored_one_that_is_not_valid():
    modes = {"idle": {"below": 0.5}, "maintenance": [WINDOW]}
    meta = series_service.meta_for_core("pump", {"metadata": {"operating_modes": modes, "tag": "P-1"}})
    assert meta.operating_modes == operating_modes_of({"operating_modes": modes})
    assert meta.model_dump(exclude_none=True)["operating_modes"] == {
        "idle": {"below": 0.5, "min_duration_ns": 10 * MINUTE_NS},
        "maintenance": [{"from_ns": WINDOW_NS[0], "to_ns": WINDOW_NS[1]}],
    }
    # Without the key, and with a stored definition a PATCH would refuse: a series without modes.
    for metadata in ({}, {"operating_modes": {"idle": {"below": 1, "above": 2}}}, {"operating_modes": {}}):
        meta = series_service.meta_for_core("pump", {"metadata": metadata})
        assert meta.operating_modes is None
        assert "operating_modes" not in meta.model_dump(exclude_none=True)


def test_a_repair_does_not_get_the_modes():
    """Spec 090, behaviour 7: corrections are not changed, so their metadata has no modes."""
    stored = series({"operating_modes": {"idle": {"below": 0.5}}}, unit="bar", expected_interval_ns=MINUTE_NS)
    assert corrections.series_meta(stored) == {
        "id": str(stored.id),
        "name": "pump",
        "unit": "bar",
        "kind": "measurement",
        "expected_interval_ns": MINUTE_NS,
    }


def test_a_baseline_is_profiled_with_the_modes():
    plain = series({"tag": "P-1"}, expected_interval_ns=MINUTE_NS)
    # Without modes the profile is computed from the id alone, as before the spec.
    assert baselines.profile_meta(plain, None) == {"id": str(plain.id)}
    stored = series({"operating_modes": {"idle": {"above": 99, "min_duration": "1h"}}})
    modes = operating_modes_of(stored.metadata_)
    assert baselines.profile_meta(stored, modes) == {
        "id": str(stored.id),
        "operating_modes": {"idle": {"above": 99.0, "min_duration_ns": 60 * MINUTE_NS}, "maintenance": []},
    }
    stored.expected_interval_ns = MINUTE_NS
    assert baselines.profile_meta(stored, modes)["expected_interval_ns"] == MINUTE_NS


def test_baseline_exclusions_stay_in_place_as_nan() -> None:
    """A removed row would open a gap that ends an idle stretch; a NaN does not."""
    import math

    import pyarrow as pa

    from tabayyun.services import baselines, series_chart

    bad = series_chart.QUALITY_CODES["bad"]
    good = series_chart.QUALITY_CODES["good"]
    batch = pa.RecordBatch.from_pydict(
        {
            "ts": pa.array([0, 10, 20, 30, 40], pa.timestamp("ns", tz="UTC")),
            "value": pa.array([1.0, 2.0, 3.0, 4.0, 5.0], pa.float64()),
            "quality": pa.array([good, bad, good, good, good], pa.uint8()),
        }
    )
    out = baselines.excluded_as_nan(batch, [(30, 40)])
    values = out.column("value").to_pylist()
    assert out.num_rows == 5
    assert out.column("ts") == batch.column("ts")
    assert values[0] == 1.0 and values[2] == 3.0 and values[4] == 5.0
    assert math.isnan(values[1]) and math.isnan(values[3])
