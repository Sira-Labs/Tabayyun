"""Check 5's workspace timezone fill (spec 060): only a zone the core accepts is stored. No
database."""

from __future__ import annotations

from typing import Any

from tabayyun.jobs import names
from tabayyun.services import suites

# `tabayyun.jobs` is imported before the services: `services.suites` imported first runs into
# the import cycle `dataset_runs` -> `jobs` -> `dataset_runs` (as in test_presets).
assert names.QUEUES


def _check5(**params: Any) -> dict[str, Any]:
    return {"id": suites.SAMPLING_REGULARITY, "enabled": True, "params": dict(params)}


def test_a_zone_the_core_knows_is_filled():
    out = suites.with_workspace_timezone([_check5()], "Europe/Berlin")
    assert out[0]["params"] == {"timezone": "Europe/Berlin"}


def test_utc_adds_no_override():
    checks = [_check5()]
    assert suites.with_workspace_timezone(checks, "UTC") is checks


def test_a_zone_the_core_refuses_is_left_out():
    # `clean_timezone` accepts `Factory` through Python's zoneinfo (Debian tzdata); the core's
    # chrono-tz has no such zone. Storing it would be a suite that can never run (spec 060).
    checks = [_check5()]
    assert suites.with_workspace_timezone(checks, "Factory") == [_check5()]
    assert suites.with_workspace_timezone(checks, "posixrules") == [_check5()]


def test_a_zone_the_suite_sets_itself_is_kept():
    explicit = [_check5(timezone="UTC")]
    assert suites.with_workspace_timezone(explicit, "Europe/Berlin")[0]["params"] == {"timezone": "UTC"}
