"""The synthetic connector bound to the connector contract (spec 092): the points that apply to
a connector without a system behind it, without credentials and without pages."""

from __future__ import annotations

import pyarrow as pa
import pytest

import connector_contract as contract
from connector_fakes import EMPTY_WINDOW, WINDOW
from tabayyun import connectors
from tabayyun.connectors import Connector, NetPolicy
from tabayyun.connectors.base import SECOND_NS
from tabayyun.connectors.synthetic import SyntheticPoint, grid, values

CONFIG = {
    "interval_s": 60,
    "seed": 7,
    "points": [
        {"external_id": "flow", "name": "Inlet flow", "unit": "m3/h", "base": 50, "amplitude": 10},
        {"external_id": "level", "base": 5, "faults": ["flatline"]},
        {"external_id": "flow.spiky", "name": "Flow with spikes", "base": 20, "faults": ["spikes"]},
    ],
}


class SyntheticHarness(contract.Harness):
    type = "synthetic"
    capabilities = frozenset({contract.SEARCH, contract.DESCRIBE})
    points = ("flow", "level", "flow.spiky")
    unknown_point = "nope"
    window = WINDOW
    # The generator has values at every instant: only an empty span holds none.
    empty_window = (EMPTY_WINDOW[1], EMPTY_WINDOW[1])
    search_query = "flow"
    config = CONFIG

    def connector(self) -> Connector:
        return connectors.build("synthetic", CONFIG, None, NetPolicy())

    def expected(self, point: str, start_ns: int, end_ns: int) -> list[contract.Row]:
        [spec] = [SyntheticPoint.model_validate(p) for p in CONFIG["points"] if p["external_id"] == point]  # type: ignore[index]
        interval_ns = 60 * SECOND_NS
        stamps = list(grid(start_ns, end_ns, interval_ns))
        numbers = values(spec, 7, interval_ns, pa.array(stamps, pa.int64())).to_pylist()
        return [(ts, value, "good") for ts, value in zip(stamps, numbers, strict=True)]


@pytest.mark.parametrize("check", contract.applicable(SyntheticHarness), ids=contract.name)
def test_contract(check):
    check(SyntheticHarness())


def test_the_points_of_the_contract_that_apply_to_a_connector_without_a_system():
    applied = [c.__name__ for c in contract.applicable(SyntheticHarness)]
    assert applied == [
        "c01_check_succeeds_against_a_healthy_system",
        "c02_fetch_yields_the_systems_rows_in_the_batch_schema",
        "c02_a_window_inside_the_data_keeps_its_bounds",
        "c03_a_window_without_observations_yields_nothing",
        "c04_an_unknown_point_is_one_failure_and_the_others_are_read",
        "c07_limits_are_within_the_configs",
        "c09_search_returns_at_most_limit_points",
        "c09_describe_returns_one_description_per_point_in_order",
        "c10_the_config_refuses_unknown_keys",
    ]
    # The others need a system that can fail, credentials or pages.
    left_out = [c for c in contract.CHECKS if c.__name__ not in applied]
    assert left_out and all(
        "c01" in c.__name__
        or "c05" in c.__name__
        or "c06" in c.__name__
        or "c08" in c.__name__
        or "c10" in c.__name__
        for c in left_out
    )
