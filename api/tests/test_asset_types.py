"""Asset types (spec 089): the validation of names, descriptions and thresholds, the
templates of a run's checks, and the routes' refusal of `templates`. No database."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from tabayyun.db.models import AssetType
from tabayyun.jobs import names
from tabayyun.routers.suites import CheckBody
from tabayyun.services import asset_types
from tabayyun.services.admin.errors import InvalidError
from tabayyun.services.asset_types import ThresholdsError, validate_thresholds

# `tabayyun.jobs` is imported before the services (the note in `test_suite_yaml.py`).
assert names.QUEUES

SPIKES = "tby.spikes"


def _refused(raw: object) -> ThresholdsError:
    with pytest.raises(ThresholdsError) as caught:
        validate_thresholds(raw)
    assert caught.value.code == "invalid_thresholds" and caught.value.status == 422
    return caught.value


def _type(thresholds: dict[str, Any], name: str = "Pump pressure", version: int = 2) -> AssetType:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return AssetType(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        name=name,
        thresholds=thresholds,
        version=version,
        created_at=now,
        updated_at=now,
    )


def test_thresholds_are_stored_by_check_without_empty_objects():
    raw = {SPIKES: {"t": 8, "min_scale": None}, "tby.flatline": {}, "tby.completeness": {"severity": "low"}}
    assert validate_thresholds(raw) == {
        SPIKES: {"t": 8, "min_scale": None},
        "tby.completeness": {"severity": "low"},
    }
    assert validate_thresholds({}) == {}


@pytest.mark.parametrize(
    ("raw", "place", "message"),
    [
        ([], "thresholds", "must be an object"),
        ({"tby.nope": {"t": 1}}, "thresholds[tby.nope]", "unknown check `tby.nope`"),
        ({"plugin.p.c": {"t": 1}}, "thresholds[plugin.p.c]", "unknown check"),
        (
            {"tby.balance_residual": {"severity": "low"}},
            "thresholds[tby.balance_residual]",
            "across the series",
        ),
        (
            {SPIKES: {"treshold": 8}},
            "thresholds[tby.spikes].treshold",
            "`tby.spikes` has no parameter `treshold`",
        ),
        ({SPIKES: {"t": "high"}}, "thresholds[tby.spikes]", "invalid parameters for tby.spikes"),
        ({SPIKES: {"t": None}}, "thresholds[tby.spikes]", "invalid parameters for tby.spikes"),
        ({SPIKES: {"t": float("inf")}}, "thresholds[tby.spikes].t", "must be a finite number"),
        ({SPIKES: {"t": 2**70}}, "thresholds[tby.spikes].t", "within 64 bits"),
        ({SPIKES: [8]}, "thresholds[tby.spikes]", "must be an object"),
        ({f"tby.check{i}": {} for i in range(61)}, "thresholds", "must name at most 60 checks"),
    ],
)
def test_thresholds_that_are_refused(raw: object, place: str, message: str):
    error = _refused(raw)
    assert error.place == place and message in error.message


def test_sixty_checks_are_counted_before_they_are_looked_at():
    # 60 names pass the count, and the first unknown one is then refused as such.
    assert _refused({f"tby.check{i}": {} for i in range(60)}).message.startswith("unknown check")


def test_names_and_descriptions():
    assert asset_types.clean_name("  Pump, discharge pressure \n") == "Pump, discharge pressure"
    assert asset_types.clean_name("x" * 100) == "x" * 100
    for bad in ("", "   ", "x" * 101, "a\x00b", 5):
        with pytest.raises(InvalidError, match="invalid_name"):
            asset_types.clean_name(bad)
    assert asset_types.clean_description(None) is None
    assert asset_types.clean_description("   ") is None
    assert asset_types.clean_description(" of the cooling loop ") == "of the cooling loop"
    assert asset_types.clean_description("x" * 500) == "x" * 500
    for bad in ("x" * 501, "a\x00b", 5):
        with pytest.raises(InvalidError, match="invalid_description"):
            asset_types.clean_description(bad)


def test_a_runs_checks_carry_the_thresholds_of_the_asset_types():
    pump = _type({SPIKES: {"t": 8, "no_longer_a_parameter": 1}, "plugin.p.c": {"anything": 2}})
    fan = _type({SPIKES: {"window": 9}, "tby.flatline": {"min_run": 20}}, name="Fan", version=5)
    checks = [
        {"id": "tby.completeness", "enabled": True, "params": {}},
        {"id": SPIKES, "enabled": True, "params": {"t": 6}, "templates": {"sent": {"params": {"t": 1}}}},
        {"id": "tby.flatline", "enabled": False, "params": {}},
        {"id": "plugin.p.c", "enabled": True, "params": {}},
    ]
    out = asset_types.with_templates(checks, [pump, fan])
    assert out[0] == checks[0] and "templates" not in out[0]
    # Only the parameters the built-in check has today; what the check carried is replaced.
    assert out[1]["templates"] == {
        str(pump.id): {"name": "Pump pressure", "version": 2, "params": {"t": 8}},
        str(fan.id): {"name": "Fan", "version": 5, "params": {"window": 9}},
    }
    assert out[1]["params"] == {"t": 6}
    # A disabled check carries them too (it may be the one a re-scoring asks about later),
    # and a plugin check's parameters are taken as they are stored.
    assert out[2]["templates"] == {str(fan.id): {"name": "Fan", "version": 5, "params": {"min_run": 20}}}
    assert out[3]["templates"] == {
        str(pump.id): {"name": "Pump pressure", "version": 2, "params": {"anything": 2}}
    }
    # The suite's own list is not touched, and without asset types nothing is added.
    assert checks[1]["templates"] == {"sent": {"params": {"t": 1}}}
    assert all("templates" not in c for c in asset_types.with_templates(checks, []))


def test_a_request_cannot_send_templates_with_a_check():
    with pytest.raises(ValidationError, match="templates"):
        CheckBody.model_validate({"id": SPIKES, "templates": {"x": {"params": {"t": 1}}}})
