"""VEE rule presets (spec 056): the table, its values against the catalogue and the core's
validation, the published numbers of each standard and the shape of the API route. No
database."""

from __future__ import annotations

from typing import Any

import pytest

from tabayyun.jobs import names
from tabayyun.services import presets, suites

# `tabayyun.jobs` is imported before the services: `services.suites` imported first runs into
# the import cycle `dataset_runs` -> `jobs` -> `dataset_runs` (as in test_suite_yaml).
assert names.QUEUES

RECONCILE = "energy.metering.register_reconciliation"
PLAUSIBILITY = "energy.metering.usage_plausibility"
REACTIVE = "energy.metering.reactive_without_active"
REDUNDANT = "tby.redundant_disagreement"


def _values(preset_id: str) -> dict[tuple[str, str], Any]:
    preset = presets.get(preset_id)
    assert preset is not None, preset_id
    return {(v.check, v.param): v.value for v in preset.values}


def _sources(preset_id: str) -> dict[tuple[str, str], str]:
    preset = presets.get(preset_id)
    assert preset is not None, preset_id
    return {(v.check, v.param): v.source for v in preset.values}


def test_the_presets_are_the_five_of_the_table():
    assert presets.known_ids() == ["ubp", "aemo", "elexon-weekly", "elexon-daily", "mhhs"]
    assert [p.name for p in presets.PRESETS] == ["UBP", "AEMO", "Elexon weekly", "Elexon daily", "MHHS"]
    assert presets.get("nope") is None


def test_every_value_is_a_parameter_of_a_builtin_check_with_its_type():
    known = suites.catalogue()
    for preset in presets.PRESETS:
        assert preset.values, preset.id
        for value in preset.values:
            info = known.get(value.check)
            assert info is not None and info["origin"] == suites.BUILTIN, (preset.id, value.check)
            assert value.param in info["defaults"], (preset.id, value.check, value.param)
            default = info["defaults"][value.param]
            if default is None:
                # Decided at run time (metadata or baseline); the core validates the value.
                assert isinstance(value.value, (bool, int, float, str)), (preset.id, value.param)
            elif isinstance(default, bool):
                assert isinstance(value.value, bool), (preset.id, value.param)
            elif isinstance(default, (int, float)):
                assert isinstance(value.value, (int, float)) and not isinstance(value.value, bool), (
                    preset.id,
                    value.param,
                )
            else:
                assert isinstance(value.value, type(default)), (preset.id, value.param)
            assert value.source.strip(), (preset.id, value.check, value.param)


def test_the_checks_of_a_preset_are_listed_in_the_catalogue_order():
    order = list(suites.catalogue())
    for preset in presets.PRESETS:
        positions = [order.index(v.check) for v in preset.values]
        assert positions == sorted(positions), preset.id


def test_every_preset_is_a_valid_suite():
    catalogue = suites.catalogue()
    builtin_ids = [cid for cid, info in catalogue.items() if info["origin"] == suites.BUILTIN]
    for preset in presets.PRESETS:
        checks = suites.checks_for_preset(preset)
        assert [c["id"] for c in checks] == builtin_ids, preset.id
        assert all(c["enabled"] for c in checks), preset.id
        overrides = preset.params()
        for check in checks:
            assert check["params"] == overrides.get(check["id"], {}), (preset.id, check["id"])


def test_checks_for_is_the_default_suite_without_a_preset():
    assert suites.checks_for(None, None) == suites.default_checks()
    explicit = [{"id": "tby.spikes", "enabled": True, "params": {"t": 6}}]
    assert suites.checks_for(explicit, None) == suites.validate_checks(explicit)


def test_the_published_numbers_are_those_of_the_standards():
    assert _values("ubp") == {
        (RECONCILE, "multipliers"): 2,
        (PLAUSIBILITY, "pct"): 0.25,
        (PLAUSIBILITY, "recent"): "30d",
        (REACTIVE, "reactive_pulses"): 4,
    }
    assert _values("aemo") == {
        (REDUNDANT, "tolerance_pct"): 0.05,
        (PLAUSIBILITY, "zeros_quantile"): 0.99,
    }
    assert _values("elexon-weekly") == {
        (RECONCILE, "pct"): 0.007,
        (RECONCILE, "period"): "7d",
        (RECONCILE, "multipliers"): 0,
    }
    assert _values("elexon-daily") == {
        (RECONCILE, "pct"): 0.05,
        (RECONCILE, "period"): "1d",
        (RECONCILE, "multipliers"): 0,
    }
    assert _values("mhhs") == {
        (RECONCILE, "pct"): 0.001,
        (RECONCILE, "multipliers"): 0,
    }


def test_every_value_cites_its_standard():
    assert _sources("ubp") == {
        (RECONCILE, "multipliers"): "UBP §1.4.3",
        (PLAUSIBILITY, "pct"): "UBP §1.5.1",
        (PLAUSIBILITY, "recent"): "UBP §1.5.1",
        (REACTIVE, "reactive_pulses"): "UBP §1.4.5",
    }
    assert _sources("aemo") == {
        (REDUNDANT, "tolerance_pct"): "AEMO §10.3 (check meter 5 %; applied to the pair's median magnitude)",
        (PLAUSIBILITY, "zeros_quantile"): "AEMO §10.2(c)",
    }
    # The check applies tolerance_pct to the members' median magnitude, not to the main meter
    # alone; the preset says so instead of claiming the published denominator (review of #166).
    aemo = presets.get("aemo")
    assert aemo is not None and "median magnitude" in aemo.summary
    assert all("BSCP502 App. 4.1.5" in source for source in _sources("elexon-weekly").values())
    assert all("BSCP502 App. 4.1.5" in source for source in _sources("elexon-daily").values())
    assert all("METH002" in source for source in _sources("mhhs").values())


def test_the_summary_and_standard_are_not_empty():
    for preset in presets.PRESETS:
        assert preset.standard.strip() and preset.summary.strip(), preset.id


def test_the_api_shape_groups_the_values_by_check():
    listed = presets.listed()
    assert [item["id"] for item in listed] == presets.known_ids()
    ubp = listed[0]
    assert ubp["name"] == "UBP" and ubp["standard"].startswith("NAESB UBP")
    assert ubp["checks"] == [
        {
            "id": PLAUSIBILITY,
            "params": {"pct": 0.25, "recent": "30d"},
            "sources": {"pct": "UBP §1.5.1", "recent": "UBP §1.5.1"},
        },
        {"id": RECONCILE, "params": {"multipliers": 2}, "sources": {"multipliers": "UBP §1.4.3"}},
        {
            "id": REACTIVE,
            "params": {"reactive_pulses": 4},
            "sources": {"reactive_pulses": "UBP §1.4.5"},
        },
    ]
    for item in listed:
        for check in item["checks"]:
            assert set(check["sources"]) == set(check["params"]), item["id"]


def test_a_preset_and_checks_together_are_refused():
    with pytest.raises(suites.SuiteError) as caught:
        suites.checks_for([{"id": "tby.spikes", "enabled": True, "params": {}}], "ubp")
    assert caught.value.field == "preset"
    assert "preset or checks" in caught.value.message


def test_an_unknown_preset_names_the_known_ones():
    with pytest.raises(suites.SuiteError) as caught:
        suites.checks_for(None, "nope")
    assert caught.value.field == "preset"
    for preset_id in presets.known_ids():
        assert preset_id in caught.value.message
