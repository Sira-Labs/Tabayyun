"""Estimation presets without a database (spec 057): the preset table against the core's
repair operations, the substitution codes a precedence reports, and the read margin of the
new imputing operations."""

from __future__ import annotations

import pyarrow as pa
import pytest
import tabayyun_core

from tabayyun.services import corrections, estimation

HOUR = 3600 * 10**9
DAY = 24 * HOUR
META = {"id": "s", "expected_interval_ns": HOUR}
# 2024-01-01T00:00Z.
T0 = 1_704_067_200 * 10**9


def table(hours: list[int]) -> pa.Table:
    """Hourly samples `(ts, value = hour, quality = good)` at the hours given."""
    return pa.table(
        {
            "ts": pa.array([T0 + h * HOUR for h in hours], pa.timestamp("ns", tz="UTC")),
            "value": pa.array([float(h) for h in hours], pa.float64()),
            "quality": pa.array([0] * len(hours), pa.uint8()),
        }
    )


def steps_of(preset_id: str) -> list[dict[str, object]]:
    """The steps of a known preset as an operation's; fails if the table lost it."""
    found = estimation.preset(preset_id)
    assert found is not None, preset_id
    return estimation.operation_steps(found)


def test_every_preset_is_a_valid_operation_of_the_core():
    """Each preset's steps pass the core's validation as one `impute.precedence`, and every
    step names a code and the publication it comes from."""
    for found in estimation.PRESETS:
        op = {"method": "impute.precedence", "steps": estimation.operation_steps(found)}
        tabayyun_core.validate_repair(META, op)
        assert found.steps, found.id
        for step in found.steps:
            assert step.code and step.source, (found.id, step.method)


def test_the_aemo_preset_tries_the_published_substitution_types_in_order():
    """Type 17 linear ≤2 h, 14 like-day, 15 average like-day, 51 previous-year like day,
    19 zero, with the parameters of the two-hour limit and the two like-day forms."""
    aemo = estimation.preset("aemo")
    assert aemo is not None
    assert [(s.method, s.code) for s in aemo.steps] == [
        ("impute.linear", "17"),
        ("impute.like_day", "14"),
        ("impute.like_day", "15"),
        ("impute.previous_year", "51"),
        ("impute.zero", "19"),
    ]
    assert aemo.steps[0].params == {"max_gap_ns": 2 * HOUR}
    assert aemo.steps[1].params == {"days": 4, "same_weekday": True}
    assert aemo.steps[2].params == {"days": 4}
    assert aemo.steps[3].params == {"years": 1}
    ubp = estimation.preset("ubp")
    assert ubp is not None
    assert [s.method for s in ubp.steps] == ["impute.linear", "impute.like_day"]
    assert ubp.steps[0].params == {"max_gap_ns": 2 * HOUR}
    assert ubp.steps[1].params == {"days": 52, "same_weekday": True}
    assert estimation.preset("nope") is None


def test_only_the_steps_that_wrote_samples_carry_a_code():
    """A step that filled nothing contributes no code; the codes keep the preset's order,
    each once, and a missing steps list gives none."""
    aemo = estimation.preset("aemo")
    assert aemo is not None
    written = [
        {"method": "impute.linear", "filled": 0},
        {"method": "impute.like_day", "filled": 0},
        {"method": "impute.like_day", "filled": 3},
        {"method": "impute.previous_year", "filled": 0},
        {"method": "impute.zero", "filled": 2},
    ]
    assert estimation.codes_used(aemo, written) == ["15", "19"]
    only_first = [{"method": "impute.linear", "filled": 2}] + [{"filled": 0}] * 4
    assert estimation.codes_used(aemo, only_first) == ["17"]
    assert estimation.codes_used(aemo, None) == []
    assert estimation.codes_used(aemo, []) == []


def test_presets_serialise_ns_parameters_as_strings():
    """The route returns `*_ns` parameters as decimal strings, as everywhere."""
    ubp = estimation.to_dict(estimation.preset("ubp"))
    assert ubp["id"] == "ubp" and ubp["name"] == "UBP"
    assert ubp["steps"][0]["params"] == {"max_gap_ns": str(2 * HOUR)}
    assert ubp["steps"][0]["code"] == "estimated"
    assert set(ubp) == {"id", "name", "standard", "summary", "steps"}
    assert set(ubp["steps"][0]) == {"method", "params", "code", "source"}


def test_a_proposal_names_a_preset_or_a_method_not_both():
    """`_resolve` turns a preset into one precedence operation and refuses the rest."""
    with pytest.raises(corrections.InvalidCorrectionError, match="not both"):
        corrections._resolve("mask", {}, "aemo")
    with pytest.raises(corrections.InvalidCorrectionError, match="not both"):
        corrections._resolve(None, {"days": 2}, "aemo")
    with pytest.raises(corrections.InvalidCorrectionError, match="unknown preset"):
        corrections._resolve(None, {}, "nope")
    with pytest.raises(corrections.InvalidCorrectionError, match="method is required"):
        corrections._resolve(None, {}, None)
    method, params = corrections._resolve(None, {}, "aemo")
    assert method == "impute.precedence"
    assert params == {"steps": steps_of("aemo")}
    assert corrections._resolve("mask", {"keep": "last"}, None) == ("mask", {"keep": "last"})
    assert corrections._resolve("mask", {}, None) == ("mask", {})


def test_ns_parameters_inside_steps_are_converted_too():
    """`params_in` and `params_out` reach into the steps of a precedence and leave their
    `method` names alone."""
    params = {"steps": [{"method": "impute.linear", "max_gap_ns": str(2 * HOUR)}, {"method": "impute.zero"}]}
    stored = corrections.params_in(params)
    assert stored["steps"][0] == {"method": "impute.linear", "max_gap_ns": 2 * HOUR}
    assert corrections.params_out(stored) == params
    with pytest.raises(corrections.InvalidCorrectionError):
        corrections.params_in({"steps": [{"method": "impute.linear", "max_gap_ns": "soon"}]})
    with pytest.raises(corrections.InvalidCorrectionError, match="must not name the method"):
        corrections.params_in({"method": "mask"})


def test_the_new_imputers_read_around_their_window():
    """`impute.zero` one day, or two sampling intervals for a series sparser than that,
    `impute.previous_year` its calendar years plus one interval, `impute.precedence` the
    widest of its steps."""
    margin = corrections.context_margin_ns
    assert margin("impute.zero", {}, HOUR) == DAY
    assert margin("impute.zero", {}, 7 * DAY) == 14 * DAY
    assert margin("impute.zero", {}, None) == DAY
    assert margin("impute.previous_year", {}, None) == 366 * DAY
    assert margin("impute.previous_year", {"years": 2}, HOUR) == 2 * 366 * DAY + HOUR
    aemo = steps_of("aemo")
    assert margin("impute.precedence", {"steps": aemo}, HOUR) == 366 * DAY + HOUR
    ubp = steps_of("ubp")
    assert margin("impute.precedence", {"steps": ubp}, HOUR) == 52 * 7 * DAY + HOUR
    assert margin("impute.precedence", {}, HOUR) == 0
    assert margin("impute.precedence", {"steps": "nonsense"}, HOUR) == 0


def test_a_preset_correction_reports_the_steps_that_filled_samples():
    """Fifty hours on two days, hours 10–12 of the first day missing: the AEMO preset's
    linear step cannot bridge the 4-hour gap, its like-day steps find the same hours of the
    second day, and only code 15 is reported."""
    hours = [h for h in range(48) if h not in (10, 11, 12)]
    op = {"method": "impute.precedence", "steps": steps_of("aemo")}
    out = tabayyun_core.repair(
        table(hours),
        META,
        T0 + 8 * HOUR,
        T0 + 16 * HOUR,
        op,
        quality_col="quality",
        max_ranges=100,
    )
    assert out["method"] == "impute.precedence"
    assert [(s["method"], s["filled"]) for s in out["steps"]] == [
        ("impute.linear", 0),
        ("impute.like_day", 0),
        ("impute.like_day", 3),
        ("impute.previous_year", 0),
        ("impute.zero", 0),
    ]
    aemo = estimation.preset("aemo")
    assert aemo is not None
    assert estimation.codes_used(aemo, out["steps"]) == ["15"]
    assert out["added"] == 3 and out["unrepaired"] == 0
    # A plain operation reports an empty steps list.
    plain = tabayyun_core.repair(
        table(hours),
        META,
        T0 + 8 * HOUR,
        T0 + 16 * HOUR,
        {"method": "impute.zero"},
        quality_col="quality",
        max_ranges=100,
    )
    assert plain["steps"] == [] and plain["added"] == 3


def test_the_codes_travel_with_the_correction_not_the_table(monkeypatch):
    """A correction stores the preset's codes at proposal: editing the table afterwards
    changes none of its codes, and what it used is still reported. Without the stored codes
    (a correction from before they were kept) the table is read, and a table that lost the
    preset gives no code rather than another one."""
    aemo = estimation.preset("aemo")
    assert aemo is not None
    stored = corrections._proposed_substitution("aemo")
    assert stored == {"preset": "aemo", "codes": [], "step_codes": ["17", "14", "15", "51", "19"]}
    assert corrections.substitution_out(stored) == {"preset": "aemo", "codes": []}
    steps_out = [{"filled": n} for n in (0, 0, 3, 0, 0)]
    core_out = {
        "rows": 1,
        "changed": 0,
        "added": 3,
        "removed": 0,
        "unrepaired": 0,
        "ranges": [],
        "steps": steps_out,
    }
    changed = estimation.Preset(id="aemo", name="AEMO", standard="s", summary="s", steps=(aemo.steps[2],))
    monkeypatch.setattr(estimation, "PRESETS", (changed,))
    result = corrections._result(core_out, "aemo", stored["step_codes"])
    assert result.codes == ["15"]
    assert corrections.substitution_out({**stored, "codes": result.codes}) == {
        "preset": "aemo",
        "codes": ["15"],
    }
    # Without the stored codes (a correction from before they were kept) the table is read,
    # position by position: with the table changed to one step, the first filled step gets
    # its one code.
    one_step = corrections._result({**core_out, "steps": [{"filled": 3}]}, "aemo", None)
    assert one_step.codes == ["15"]
    # A correction whose preset is not in the table any more still uses its stored codes.
    monkeypatch.setattr(estimation, "PRESETS", ())
    assert corrections._result(core_out, "aemo", stored["step_codes"]).codes == ["15"]
    assert corrections._result(core_out, "aemo", None).codes == []
