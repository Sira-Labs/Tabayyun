"""Repair flows' validation (spec 059): the steps, their parameters and the flow's fields."""

from __future__ import annotations

from typing import Any

import pytest

from tabayyun.services import repair_flows

TARGET = "00000000-0000-0000-0000-0000000000c1"


def data(**over: Any) -> repair_flows.FlowData:
    """A valid flow, changed by `over`."""
    base: dict[str, Any] = {
        "name": "Nightly gaps",
        "dataset_id": None,
        "after_suite_id": None,
        "schedule": "0 2 * * *",
        "enabled": True,
        "steps": [{"op": "impute.linear", "params": {"max_gap_ns": "7200000000000"}}],
        "approval_policy": "auto",
    }
    base.update(over)
    return repair_flows.FlowData(**base)


def errors_of(**over: Any) -> list[dict[str, str]]:
    with pytest.raises(repair_flows.FlowError) as caught:
        repair_flows.validate(data(**over))
    return caught.value.errors


def test_validate_keeps_the_steps_and_normalises_nanoseconds() -> None:
    """A step is `{op, params}`; `*_ns` values become integers at any depth, and the API's
    form has them back as strings."""
    clean = repair_flows.validate(
        data(
            name="  Nightly gaps  ",
            steps=[
                {
                    "op": "impute.precedence",
                    "params": {
                        "steps": [
                            {"method": "impute.linear", "max_gap_ns": "3600000000000"},
                            {"method": "impute.zero"},
                        ]
                    },
                },
                {"op": "publish", "params": {"target_ids": [TARGET.upper()]}},
            ],
        )
    )
    assert clean.name == "Nightly gaps" and clean.schedule == "0 2 * * *"
    assert clean.steps == [
        {
            "op": "impute.precedence",
            "params": {
                "steps": [
                    {"method": "impute.linear", "max_gap_ns": 3600000000000},
                    {"method": "impute.zero"},
                ]
            },
        },
        {"op": "publish", "params": {"target_ids": [TARGET]}},
    ]
    assert repair_flows.publish_target_ids(clean.steps) == [TARGET]


def test_publish_target_ids() -> None:
    """No publish step is None; a publish step without ids is every enabled target."""
    assert repair_flows.publish_target_ids([{"op": "mask", "params": {}}]) is None
    assert repair_flows.publish_target_ids([{"op": "mask"}, {"op": "publish", "params": {}}]) == []
    assert repair_flows.publish_target_ids([{"op": "publish", "params": {"target_ids": [TARGET]}}]) == [
        TARGET
    ]


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"name": ""}, "name"),
        ({"name": "x" * 101}, "name"),
        ({"name": "two\nlines"}, "name"),
        ({"approval_policy": "dual"}, "approval_policy"),
        ({"schedule": "every day"}, "schedule"),
        ({"schedule": "* * * * *"}, "schedule"),
        ({"dataset_id": "not-a-uuid"}, "dataset_id"),
        ({"steps": []}, "steps"),
        ({"steps": "mask"}, "steps"),
        ({"steps": [{"op": "mask", "params": {}, "extra": 1}]}, "steps[0]"),
        ({"steps": [{"op": ""}]}, "steps[0].op"),
        ({"steps": [{"op": "mask", "params": []}]}, "steps[0].params"),
    ],
)
def test_validate_refuses_the_field(over: dict[str, Any], field: str) -> None:
    """Each wrong field is named in `field`."""
    assert field in [e["field"] for e in errors_of(**over)]


@pytest.mark.parametrize(
    ("steps", "field", "part"),
    [
        ([{"op": "bogus"}], "steps[0]", "unknown variant"),
        ([{"op": "clamp"}], "steps[0]", "clamp needs min or max"),
        ([{"op": "impute.like_day", "params": {"days": 0}}], "steps[0]", "days must be 1 to 60"),
        ([{"op": "impute.linear", "params": {"max_gap_ns": "1.5"}}], "steps[0].params", "nanoseconds"),
        ([{"op": "publish", "params": {}}], "steps[0]", "publish must follow a repair step"),
        (
            [{"op": "mask"}, {"op": "publish", "params": {}}, {"op": "mask"}],
            "steps[1]",
            "publish must be the last step",
        ),
        (
            [{"op": "mask"}, {"op": "publish", "params": {}}, {"op": "publish", "params": {}}],
            "steps[2]",
            "one publish step",
        ),
        (
            [{"op": "mask"}, {"op": "publish", "params": {"target_ids": "x"}}],
            "steps[1].params.target_ids",
            "list",
        ),
        (
            [{"op": "mask"}, {"op": "publish", "params": {"target_ids": ["nope"]}}],
            "steps[1].params.target_ids",
            "UUID",
        ),
        (
            [{"op": "mask"}, {"op": "publish", "params": {"target_ids": [TARGET, TARGET]}}],
            "steps[1].params.target_ids",
            "must not repeat",
        ),
        (
            [{"op": "mask"}, {"op": "publish", "params": {"other": 1}}],
            "steps[1].params",
            "unknown field",
        ),
    ],
)
def test_validate_refuses_the_step(steps: list[dict[str, Any]], field: str, part: str) -> None:
    """An operation the core does not take, or a publish step out of place, is refused with
    the core's message."""
    found = [e for e in errors_of(steps=steps) if e["field"] == field]
    assert found and part in found[0]["message"], errors_of(steps=steps)


def test_validate_reports_every_wrong_field_at_once() -> None:
    """All wrong fields come back together, as the reports API does."""
    found = errors_of(name="", approval_policy="dual", schedule="nope")
    assert sorted(e["field"] for e in found) == ["approval_policy", "name", "schedule"]


def test_too_many_steps() -> None:
    """A flow has at most eight steps."""
    steps = [{"op": "mask"} for _ in range(9)]
    assert errors_of(steps=steps)[0]["field"] == "steps"


def test_editor_policy_takes_one_repair_step() -> None:
    """An `editor` flow has one repair step: steps only chain when the flow approves the one
    before, so several repair steps are refused on `steps`; a publish step may follow and
    `auto` takes the pipeline."""
    pipeline = [{"op": "mask"}, {"op": "impute.linear", "params": {"max_gap_ns": "3600000000000"}}]
    found = errors_of(approval_policy="editor", steps=pipeline)
    assert [e["field"] for e in found] == ["steps"]
    assert "one repair step" in found[0]["message"]

    one = repair_flows.validate(
        data(approval_policy="editor", steps=[pipeline[0], {"op": "publish", "params": {}}])
    )
    assert [s["op"] for s in one.steps] == ["mask", "publish"]
    assert [s["op"] for s in repair_flows.validate(data(approval_policy="auto", steps=pipeline)).steps] == [
        "mask",
        "impute.linear",
    ]


def test_the_physics_aware_steps_are_valid_and_their_parameters_are_judged() -> None:
    """`impute.clear_sky` needs a location and `impute.power_curve` a wind speed, which only
    a member series has: a flow with them is saved, a wrong parameter is still refused, and
    the wind-speed series is never a client's to name (spec 066)."""
    steps = [
        {"op": "impute.clear_sky", "params": {"days": 2}},
        {"op": "impute.power_curve", "params": {}},
    ]
    assert repair_flows.validate(data(steps=steps)).steps == steps
    assert errors_of(steps=[{"op": "impute.clear_sky", "params": {"days": 0}}])
    sent = errors_of(steps=[{"op": "impute.power_curve", "params": {"wind_speed_series_id": "x"}}])
    assert "may not be sent" in sent[0]["message"]
