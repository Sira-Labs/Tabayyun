"""The scope of a share (spec 040): validation and normalisation per resource type, and the
resolution and clamping of its window (no database)."""

from __future__ import annotations

import uuid

import pytest

from tabayyun.authz.shares import (
    DAY_NS,
    MAX_NS,
    FindingsScope,
    FixedWindow,
    OutsideScopeError,
    OverviewScope,
    RelativeWindow,
    ReportScope,
    ScopeError,
    SeriesScope,
    StoredFilter,
    clamp_window,
    parse_scope,
    parse_window,
    resolve_window,
    scope_to_json,
    trailing,
    window_inside,
    window_of,
)

SERIES = uuid.UUID("00000000-0000-0000-0000-0000000000f1")
SOURCE = uuid.UUID("00000000-0000-0000-0000-0000000000f2")
NOW_NS = 1_800_000_000 * 10**9


def refused(resource_type: str, scope: object) -> str:
    """The field a refused scope names."""
    with pytest.raises(ScopeError) as err:
        parse_scope(resource_type, scope)
    return err.value.field


# Series


def test_series_scope_defaults_to_the_raw_layer_without_a_window():
    for given in (None, {}, {"layer": "raw"}, {"window": None}, {"layer": "raw", "window": None}):
        scope = parse_scope("series", given)
        assert scope == SeriesScope(layer="raw", window=None)
        assert scope_to_json(scope) == {"layer": "raw", "window": None}


def test_series_scope_with_layer_and_windows():
    fixed = parse_scope("series", {"layer": "corrected", "window": {"from_ns": 10, "to_ns": 20}})
    assert fixed == SeriesScope(layer="corrected", window=FixedWindow(10, 20))
    assert scope_to_json(fixed) == {"layer": "corrected", "window": {"from_ns": 10, "to_ns": 20}}
    relative = parse_scope("series", {"window": {"last_days": 30}})
    assert relative == SeriesScope(layer="raw", window=RelativeWindow(30))
    assert scope_to_json(relative) == {"layer": "raw", "window": {"last_days": 30}}


@pytest.mark.parametrize(
    ("scope", "field"),
    [
        ({"layer": "corrected@v2"}, "scope.layer"),
        ({"layer": "corrected@latest"}, "scope.layer"),
        ({"layer": None}, "scope.layer"),
        ({"layer": 1}, "scope.layer"),
        ({"layers": "raw"}, "scope"),
        ({"layer": "raw", "filter": {}}, "scope"),
        ({"layer": "raw", "days": 30}, "scope"),
        ([], "scope"),
        ("raw", "scope"),
    ],
)
def test_series_scope_refusals(scope, field):
    assert refused("series", scope) == field


# Windows


@pytest.mark.parametrize(
    ("window", "field"),
    [
        ({}, "scope.window"),
        ({"from_ns": 1}, "scope.window"),
        ({"to_ns": 1}, "scope.window"),
        ({"from_ns": 1, "to_ns": 2, "last_days": 1}, "scope.window"),
        ({"last_days": 1, "from_ns": 1}, "scope.window"),
        ({"from_ns": 2, "to_ns": 2}, "scope.window"),
        ({"from_ns": 3, "to_ns": 2}, "scope.window"),
        ({"from_ns": -1, "to_ns": 2}, "scope.window"),
        ({"from_ns": 1, "to_ns": MAX_NS + 1}, "scope.window"),
        ({"from_ns": "1", "to_ns": 2}, "scope.window.from_ns"),
        ({"from_ns": 1.0, "to_ns": 2}, "scope.window.from_ns"),
        ({"from_ns": 1, "to_ns": 2.5}, "scope.window.to_ns"),
        ({"from_ns": True, "to_ns": 2}, "scope.window.from_ns"),
        ({"from_ns": 1, "to_ns": None}, "scope.window.to_ns"),
        ({"last_days": 0}, "scope.window.last_days"),
        ({"last_days": 3651}, "scope.window.last_days"),
        ({"last_days": -1}, "scope.window.last_days"),
        ({"last_days": "30"}, "scope.window.last_days"),
        ({"last_days": 30.0}, "scope.window.last_days"),
        ({"last_days": True}, "scope.window.last_days"),
        ({"last": "30d"}, "scope.window"),
        ({"from_ns": 1, "to_ns": 2, "tz": "UTC"}, "scope.window"),
        ("30d", "scope.window"),
        ([1, 2], "scope.window"),
        (30, "scope.window"),
    ],
)
def test_window_refusals(window, field):
    with pytest.raises(ScopeError) as err:
        parse_window(window)
    assert err.value.field == field
    # The same through a scope, for the two resource types that have a window.
    assert refused("series", {"window": window}) == field
    assert refused("findings", {"window": window}) == field


def test_window_bounds():
    assert parse_window(None) is None
    assert parse_window({"last_days": 1}) == RelativeWindow(1)
    assert parse_window({"last_days": 3650}) == RelativeWindow(3650)
    assert parse_window({"from_ns": 0, "to_ns": MAX_NS}) == FixedWindow(0, MAX_NS)


def test_resolve_window():
    assert resolve_window(None, NOW_NS) is None
    assert resolve_window(FixedWindow(5, 9), NOW_NS) == (5, 9)
    assert resolve_window(RelativeWindow(30), NOW_NS) == (NOW_NS - 30 * DAY_NS, NOW_NS)
    # A relative window moves with the moment of reading, and never starts before the epoch.
    assert resolve_window(RelativeWindow(1), NOW_NS + DAY_NS) == (NOW_NS, NOW_NS + DAY_NS)
    assert resolve_window(RelativeWindow(3650), DAY_NS) == (0, DAY_NS)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ((100, 200), (100, 200)),  # the window itself
        ((120, 180), (120, 180)),  # inside
        ((50, 150), (100, 150)),  # reaches in from before
        ((150, 250), (150, 200)),  # reaches out behind
        ((0, 1000), (100, 200)),  # around it
        ((199, 500), (199, 200)),
    ],
)
def test_clamping_keeps_the_part_inside(requested, expected):
    assert clamp_window(requested, (100, 200)) == expected


@pytest.mark.parametrize("requested", [(0, 50), (0, 100), (200, 300), (250, 300)])
def test_a_request_wholly_outside_is_refused(requested):
    """Windows are half-open, so one that only touches the scope's end is outside."""
    with pytest.raises(OutsideScopeError):
        clamp_window(requested, (100, 200))


def test_without_a_scope_window_nothing_is_clamped():
    assert clamp_window((0, 10**18), None) == (0, 10**18)


def test_window_inside_and_trailing():
    assert window_inside((0, 1000), None) == (0, 1000)
    assert window_inside((0, 1000), (500, 2000)) == (500, 1000)
    assert window_inside((0, 1000), (1000, 2000)) is None
    assert window_inside((0, 1000), (2000, 3000)) is None
    assert trailing((0, 1000), 100) == (900, 1000)
    assert trailing((950, 1000), 100) == (950, 1000)


# Findings


def test_findings_scope_defaults_to_open_and_acknowledged_findings():
    for given in (None, {}, {"filter": None}, {"filter": {}}, {"filter": {}, "window": None}):
        scope = parse_scope("findings", given)
        assert scope == FindingsScope(filter=StoredFilter(), window=None)
        assert scope.filter.statuses == ("open", "acked")
        assert scope_to_json(scope) == {"filter": {"status": ["open", "acked"]}, "window": None}


def test_findings_scope_normalises_its_filter():
    scope = parse_scope(
        "findings",
        {
            "filter": {
                "series_id": str(SERIES).upper(),
                "check_id": " tby.flatline ",
                "severity": "critical, high,high",
                "status": ["resolved", "open"],
                "asset": " plant/a/ ",
                "source": str(SOURCE),
            },
            "window": {"last_days": 7},
        },
    )
    assert scope == FindingsScope(
        filter=StoredFilter(
            series_id=SERIES,
            check_id="tby.flatline",
            severities=("high", "critical"),
            statuses=("open", "resolved"),
            asset="plant/a/",
            source=SOURCE,
        ),
        window=RelativeWindow(7),
    )
    stored = scope_to_json(scope)
    assert stored == {
        "filter": {
            "series_id": str(SERIES),
            "check_id": "tby.flatline",
            "severity": ["high", "critical"],
            "status": ["open", "resolved"],
            "asset": "plant/a/",
            "source": str(SOURCE),
        },
        "window": {"last_days": 7},
    }
    # What is stored reads back as the same scope.
    assert parse_scope("findings", stored) == scope


def test_findings_scope_of_every_status():
    scope = parse_scope("findings", {"filter": {"status": "all"}})
    assert scope.filter.statuses is None
    assert scope_to_json(scope) == {"filter": {"status": "all"}, "window": None}
    assert parse_scope("findings", scope_to_json(scope)) == scope


@pytest.mark.parametrize(
    ("filter_", "field"),
    [
        ({"series_id": "not-an-id"}, "scope.filter.series_id"),
        ({"series_id": 5}, "scope.filter.series_id"),
        ({"source": "x"}, "scope.filter.source"),
        ({"check_id": ""}, "scope.filter.check_id"),
        ({"check_id": "  "}, "scope.filter.check_id"),
        ({"check_id": "x" * 129}, "scope.filter.check_id"),
        ({"check_id": 5}, "scope.filter.check_id"),
        ({"severity": "urgent"}, "scope.filter.severity"),
        ({"severity": ""}, "scope.filter.severity"),
        ({"severity": []}, "scope.filter.severity"),
        ({"severity": ["high", 3]}, "scope.filter.severity"),
        ({"severity": 3}, "scope.filter.severity"),
        ({"status": "closed"}, "scope.filter.status"),
        ({"status": ["open", "all"]}, "scope.filter.status"),
        ({"status": []}, "scope.filter.status"),
        ({"asset": ""}, "scope.filter.asset"),
        ({"asset": "x" * 513}, "scope.filter.asset"),
        ({"dimension": "validity"}, "scope.filter"),
        ({"q": "pump"}, "scope.filter"),
        ({"assignee": "me"}, "scope.filter"),
        ("status=open", "scope.filter"),
        ([], "scope.filter"),
    ],
)
def test_findings_filter_refusals(filter_, field):
    assert refused("findings", {"filter": filter_}) == field


def test_findings_scope_refuses_unknown_keys():
    assert refused("findings", {"filter": {}, "layer": "raw"}) == "scope"
    assert refused("findings", {"series_id": str(SERIES)}) == "scope"


# Overview


def test_overview_scope_defaults_to_30_days():
    for given in (None, {}):
        scope = parse_scope("overview", given)
        assert scope == OverviewScope(days=30)
        assert scope_to_json(scope) == {"days": 30}
        assert window_of(scope) is None


def test_overview_scope_with_parameters():
    scope = parse_scope("overview", {"days": 7, "asset": " plant/a ", "source": str(SOURCE)})
    assert scope == OverviewScope(days=7, asset="plant/a", source=SOURCE)
    stored = scope_to_json(scope)
    assert stored == {"days": 7, "asset": "plant/a", "source": str(SOURCE)}
    assert parse_scope("overview", stored) == scope


@pytest.mark.parametrize(
    ("scope", "field"),
    [
        ({"days": 14}, "scope.days"),
        ({"days": "30"}, "scope.days"),
        ({"days": 30.0}, "scope.days"),
        ({"days": True}, "scope.days"),
        ({"days": None}, "scope.days"),
        ({"days": 30, "asset": ""}, "scope.asset"),
        ({"days": 30, "asset": "x" * 201}, "scope.asset"),
        ({"days": 30, "source": "x"}, "scope.source"),
        ({"days": 30, "window": None}, "scope"),
        ({"days": 30, "layer": "raw"}, "scope"),
        ({"days": 30, "filter": {}}, "scope"),
        ([30], "scope"),
    ],
)
def test_overview_scope_refusals(scope, field):
    assert refused("overview", scope) == field


# Report (spec 049)


def test_report_scope_has_no_key():
    for given in (None, {}):
        scope = parse_scope("report", given)
        assert scope == ReportScope()
        assert scope_to_json(scope) == {}
        assert parse_scope("report", scope_to_json(scope)) == scope
    # Each issue has its own window: the share has none to resolve or to clamp into.
    assert window_of(ReportScope()) is None


@pytest.mark.parametrize(
    "scope",
    [
        {"days": 7},
        {"window": None},
        {"window": {"last_days": 30}},
        {"layer": "raw"},
        {"filter": {}},
        {"issue": "00000000-0000-0000-0000-0000000000f1"},
        {"issues": 3},
        {"": None},
        [],
        [7],
        "",
        "{}",
        0,
        False,
    ],
)
def test_report_scope_refuses_every_key_and_every_other_shape(scope):
    assert refused("report", scope) == "scope"


def test_a_refused_report_scope_names_its_keys():
    with pytest.raises(ScopeError) as err:
        parse_scope("report", {"window": None, "days": 7})
    assert err.value.message == "unknown keys: days, window"


def test_unknown_resource_types_have_no_scope():
    for resource_type in ("dataset", "run", "issue", "reports", "", "SERIES", "REPORT"):
        assert refused(resource_type, {}) == "resource_type"


def test_window_of_a_scope():
    assert window_of(SeriesScope(window=RelativeWindow(3))) == RelativeWindow(3)
    assert window_of(FindingsScope(window=FixedWindow(1, 2))) == FixedWindow(1, 2)
    assert window_of(SeriesScope()) is None


def test_scopes_are_immutable():
    scope = parse_scope("series", {"window": {"last_days": 3}})
    with pytest.raises(AttributeError):
        scope.layer = "corrected"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        scope.window.last_days = 3650  # type: ignore[misc, union-attr]
