"""The value of a threshold suggestion (spec 086): `suggest`'s arithmetic, and per rule of
`RULES` that the core's findings carry the evidence the rule reads and that the suggested
value does not raise the marked findings again."""

from __future__ import annotations

import json
import math

import pyarrow as pa
import pytest

from suggestion_cases import CASES, HOUR0, MINUTE_NS, MINUTES, Case
from tabayyun import core
from tabayyun.services import suggestion_values as values
from tabayyun.services.suggestion_values import RULES, Rule, suggest

T0_NS = int(HOUR0.timestamp()) * 10**9
SPIKES, FLATLINE = RULES["tby.spikes"], RULES["tby.flatline"]
MINUTE = float(MINUTE_NS)


def rule(**fields) -> Rule:
    """A rule that raises a plain number, unless told otherwise."""
    base = {
        "check_id": "x",
        "param": "p",
        "statistic": "s",
        "direction": "raise",
        "margin": 0.1,
        "limit": 2.0,
        "compared_with": "p",
    }
    return Rule(**(base | fields))


# `suggest`


def test_the_value_is_the_strongest_false_positive_moved_by_the_margin():
    """The story of the spec: a threshold of 5 and a strongest false positive of 6 give 6.3."""
    got = suggest(SPIKES, 5.0, [5.2, 6.0, 5.5], [5.2, 6.0, 5.5, 9.0], [])
    assert got is not None
    assert (got.value, got.number) == (6.3, 6.3) and isinstance(got.value, float)
    assert got.effect == {"findings": 4, "silenced": 3, "silenced_confirmed": 0, "capped": False}
    # Rounded to three significant digits, away from the current value: never below the
    # strongest false positive.
    got = suggest(SPIKES, 4.0, [7.195], [7.195], [])
    assert got is not None and got.value == 7.56 and got.value >= 7.195 * 1.05
    got = suggest(rule(margin=0.05), 0.001, [0.00123456], [], [])
    assert got is not None and got.value == 0.0013


def test_the_value_never_moves_further_than_the_limit():
    """Beyond `limit` times the current value the value is the limit and `capped` is true; a
    limit that silences none of the false positives is no suggestion."""
    got = suggest(SPIKES, 4.0, [5.0, 7.9, 30.0], [5.0, 7.9, 30.0, 6.0], [6.0])
    assert got is not None and got.value == 8.0
    assert got.effect == {"findings": 4, "silenced": 3, "silenced_confirmed": 1, "capped": True}
    assert suggest(SPIKES, 4.0, [30.0, 12.0], [30.0, 12.0], []) is None
    # The limit is rounded towards the current value, the uncapped value away from it.
    got = suggest(rule(limit=1.3333), 3.0, [3.5, 9.0], [], [])
    assert got is not None and (got.value, got.effect["capped"]) == (3.99, True)
    # A rounded value that would pass the limit is the limit.
    got = suggest(rule(margin=0.001, limit=1.0005), 1000.0, [1000.2], [1000.2], [])
    assert got is None or got.number <= 1000.5
    # A bound of the parameter itself holds whatever the limit allows.
    share = rule(ceiling=1.0, limit=5.0, margin=0.05)
    got = suggest(share, 0.5, [0.99], [0.99], [])
    assert got is not None and (got.value, got.effect["capped"]) == (1.0, True)
    assert suggest(share, 1.0, [1.0], [1.0], []) is None


def test_a_rule_can_loosen_downwards():
    """`lower`: the weakest statistic decides, the value goes below it, the limit divides."""
    down = rule(direction="lower", margin=0.1, limit=2.0)
    got = suggest(down, 0.9, [0.8, 0.7, 0.85], [0.8, 0.7, 0.85, 0.3, 0.95], [0.3])
    assert got is not None and got.value == 0.63
    # 0.95 was never raised at 0.9; it counts as silenced because the value would not raise it.
    assert got.effect == {"findings": 5, "silenced": 4, "silenced_confirmed": 0, "capped": False}
    got = suggest(down, 0.9, [0.8, 0.1], [0.8, 0.1], [])
    assert got is not None and (got.value, got.effect) == (
        0.45,
        {"findings": 2, "silenced": 1, "silenced_confirmed": 0, "capped": True},
    )
    assert suggest(down, 0.5, [0.8], [0.8], []) is None  # already below every false positive


def test_no_value_when_nothing_would_change():
    """Already loose enough for every false positive (as after a change to the suite), no
    usable statistic, or no positive current value to take a factor of."""
    assert suggest(SPIKES, 8.0, [5.0, 6.0], [5.0, 6.0], []) is None
    assert suggest(SPIKES, 6.3, [6.0], [6.0], []) is None  # the value would equal the current one
    assert suggest(SPIKES, 4.0, [], [5.0], []) is None
    assert suggest(SPIKES, 4.0, [None, None], [None], []) is None
    assert suggest(SPIKES, 4.0, [math.inf, math.nan], [], []) is None
    for current in (0.0, -1.0, math.nan, math.inf):
        assert suggest(SPIKES, current, [6.0], [6.0], []) is None
    assert suggest(rule(limit=1.0), 4.0, [6.0], [6.0], []) is None
    assert suggest(rule(margin=0.0), 4.0, [6.0], [6.0], []) is None


def test_effect_counts():
    """`findings` counts every finding, also one without a statistic, which is never silenced;
    `silenced_confirmed` those of the confirmed ones the value would not raise."""
    got = suggest(SPIKES, 4.0, [5.0, None, 6.0], [5.0, 6.0, None, 6.3, 6.31, 20.0], [6.3, 20.0, None])
    assert got is not None and got.value == 6.3
    assert got.effect == {"findings": 6, "silenced": 3, "silenced_confirmed": 1, "capped": False}
    # `>=` in the check: a statistic equal to the value is still raised.
    got = suggest(rule(inclusive=True, margin=0.05), 4.0, [6.0], [6.0, 6.3], [])
    assert got is not None and (got.value, got.effect["silenced"]) == (6.3, 1)


def test_an_integer_parameter_gets_an_integer_rounded_in_the_loosening_direction():
    up = rule(kind="integer", margin=0.05, limit=4.0, inclusive=True)
    got = suggest(up, 10.0, [12.0, 11.0], [12.0, 11.0, 13.0], [])
    assert got is not None and (got.value, type(got.value)) == (13, int)
    assert got.effect["silenced"] == 2  # 13 samples are still a run of at least 13
    capped = suggest(up, 3.0, [11.0, 20.0], [11.0, 20.0], [])
    assert capped is not None and (capped.value, capped.effect["capped"]) == (12, True)
    down = rule(kind="integer", direction="lower", margin=0.05, limit=4.0)
    got = suggest(down, 10.0, [8.0, 7.0], [8.0, 7.0], [])
    assert got is not None and (got.value, type(got.value)) == (6, int)
    assert values.number_of(up, 10) == 10.0 and values.number_of(up, 10.5) is None
    assert values.number_of(up, True) is None


def test_a_duration_parameter_gets_text_the_core_reads():
    """Whole minutes from ten minutes on, whole seconds below, rounded up, in the largest
    unit that divides the value."""
    got = suggest(FLATLINE, 60 * MINUTE, [62 * MINUTE, 80 * MINUTE], [62 * MINUTE, 80 * MINUTE], [])
    assert got is not None and (got.value, got.number) == ("84m", 84 * MINUTE)
    got = suggest(FLATLINE, 60 * MINUTE, [400 * MINUTE, 100 * MINUTE], [400 * MINUTE, 100 * MINUTE], [])
    assert got is not None and (got.value, got.effect["capped"], got.effect["silenced"]) == ("4h", True, 1)
    got = suggest(FLATLINE, 30e9, [100e9], [100e9], [])
    assert got is not None and got.value == "105s"
    got = suggest(FLATLINE, 1e9, [2.0004e9], [], [])
    assert got is not None and got.value == "2101ms"
    assert suggest(FLATLINE, 2.0**62, [2.0**62 * 1.95], [], []) is None  # beyond 64 bits of ns
    for text, ns in (("5m", 300e9), ("90s", 90e9), ("1.5h", 5400e9), ("250ms", 0.25e9), (" 2 d ", 172800e9)):
        assert values.number_of(FLATLINE, text) == ns, text
    for text in ("auto", "", "5", "m", "1.2.3m", "5 weeks", "-5m", None, 300):
        assert values.number_of(FLATLINE, text) is None, text
    for ns in (84 * 60 * 10**9, 7200 * 10**9, 86400 * 10**9, 105 * 10**9, 2101 * 10**6):
        assert values.parse_duration(values.format_duration(ns)) == ns


def test_the_current_value_is_the_stored_one_or_the_threshold_of_the_newest_false_positive():
    assert values.current_number(FLATLINE, "auto", 3600e9) == 3600e9
    assert values.current_number(FLATLINE, "2h", 3600e9) == 7200e9
    assert values.current_number(FLATLINE, "auto", None) is None
    # `min_gap` is a floor under `gap_factor` intervals: the larger threshold applied.
    assert values.current_number(RULES["tby.completeness"], "5m", 10800e9) == 10800e9
    assert values.current_number(SPIKES, 4.0, None) == 4.0
    # A directly compared number is never replaced by a threshold of the evidence, looser or not.
    assert values.current_number(SPIKES, 4.0, 5.0) == 4.0
    assert values.current_number(RULES["tby.value_type"], 0.01, 0.05) == 0.01
    assert values.current_number(rule(direction="lower"), 0.9, 0.8) == 0.9
    assert values.current_number(rule(direction="lower", floor=True), 0.9, 0.8) == 0.8
    assert values.current_number(rule(floor=True), 0.9, 0.8) == 0.9
    assert [r.check_id for r in RULES.values() if r.floor] == ["tby.completeness"]


def test_the_limit_is_a_factor_of_the_stored_value_not_of_an_older_threshold():
    """Findings measured with `t` = 5 and a peak of 8, the suite lowered to 4 since: the
    value is at most 4 times the limit, the value shown as current."""
    evidence = {"peak_z": 8.0, "t": 5.0}
    stat, effective = values.statistic(SPIKES, evidence), values.compared(SPIKES, evidence)
    assert (stat, effective) == (8.0, 5.0)
    current = values.current_number(SPIKES, 4.0, effective)
    assert current == 4.0
    got = suggest(SPIKES, current, [stat], [stat], [])
    # 8 × 1.05 = 8.4 is beyond 4 × 2 = 8: capped at 8.0, which still does not raise a peak of 8.
    assert got is not None and got.value == 8.0 == current * SPIKES.limit and got.effect["capped"] is True
    assert suggest(SPIKES, current, [8.5], [8.5], []) is None  # nothing within the limit silences it


def test_every_value_is_finite_and_json_serialisable():
    for r in (SPIKES, FLATLINE, rule(kind="integer"), RULES["tby.value_type"]):
        for current in (1e-9, 0.5, 4.0, 3.6e12, 1e300):
            for stats in ([current * 1.01], [current * 1.5, current * 1e6], [1e308]):
                got = suggest(r, current, stats, stats, [])
                if got is None:
                    continue
                assert json.loads(json.dumps(got.value, allow_nan=False)) == got.value
                assert math.isfinite(got.number) and current < got.number <= current * r.limit * (1 + 1e-12)


# The rules against the core


def run_check(case: Case, params: dict | None = None) -> list[core.Finding]:
    """The case's check on its series, through the binding."""
    rows = case.rows()
    table = pa.table(
        {
            "ts": pa.array([T0_NS + m * MINUTE_NS for m, _ in rows], pa.timestamp("ns", tz="UTC")),
            "value": pa.array([v for _, v in rows], pa.float64()),
        }
    )
    report = core.run_checks(
        table,
        core.SeriesMetaIn(id="s"),
        [core.CheckConfigIn(id=case.check_id, params=params or {})],
        now_ns=T0_NS + MINUTES * MINUTE_NS,
    )
    return [f for f in report.findings if f.check_id == case.check_id]


def test_every_rule_names_a_parameter_of_a_single_series_check_and_has_a_case():
    catalogue = {c["id"]: c for c in core.check_catalogue()}
    assert set(CASES) == set(RULES)
    assert {"tby.spikes", "tby.flatline"} <= set(RULES)
    for check_id, r in RULES.items():
        assert r.check_id == check_id and catalogue[check_id]["scope"] == "series"
        assert r.param in catalogue[check_id]["defaults"], check_id
        assert r.margin > 0 and r.limit > 1
        default = catalogue[check_id]["defaults"][r.param]
        assert default == CASES[check_id].current
        # The default is a number in the rule's form, or decided at run time (`auto`).
        assert values.number_of(r, default) is not None or default == "auto"


@pytest.mark.parametrize("check_id", sorted(RULES))
def test_the_cores_findings_carry_the_statistic_and_the_value_silences_them(check_id):
    """The evidence keys the rule reads exist in what the core produces, and the check run
    again with the suggested value does not raise the marked findings (a renamed key, or a
    check that compares differently, fails here and not in a suggestion)."""
    r, case = RULES[check_id], CASES[check_id]
    before = run_check(case)
    assert len(before) == case.findings
    mild = [f for f in before if (values.statistic(r, f.evidence) or math.inf) < case.mild_below]
    assert len(mild) == 3
    for finding in mild:
        assert r.statistic in finding.evidence and r.compared_with in finding.evidence, finding.evidence
    stats = [values.statistic(r, f.evidence) for f in mild]
    assert tuple(round(s, 3) for s in stats if s is not None) == case.mild

    effective = values.compared(r, mild[-1].evidence)
    current = values.current_number(r, case.current, effective)
    assert current is not None and current == effective  # the default is what the run compared with
    got = suggest(r, current, stats, [values.statistic(r, f.evidence) for f in before], [])
    assert got is not None and got.value == case.suggested
    assert got.effect == {
        "findings": case.findings,
        "silenced": case.silenced,
        "silenced_confirmed": 0,
        "capped": False,
    }
    core.validate_configs([{"id": check_id, "params": {r.param: got.value}}])

    after = run_check(case, {r.param: got.value})
    marked = {f.window["start"] for f in mild}
    assert marked.isdisjoint(f.window["start"] for f in after)
    # What the effect promised: the others are raised as before.
    assert len(after) == case.findings - case.silenced
    assert {f.window["start"] for f in after} == {f.window["start"] for f in before} - marked
    # The value is the smallest of its form: one step tighter raises the strongest again.
    for finding in after:
        if (stat := values.statistic(r, finding.evidence)) is not None:
            assert not values.silences(r, got.number, stat)


def test_findings_of_another_form_have_no_statistic():
    """A frozen series is no stuck run that `min_duration` decides, the completeness share
    is no gap: their evidence lacks the threshold the rule compares with."""
    frozen = Case("tby.flatline", lambda minute: 50.0)
    [finding] = run_check(frozen)
    assert "run_duration_ns" in finding.evidence and "frozen_fraction" in finding.evidence
    assert values.statistic(FLATLINE, finding.evidence) is None
    share = [f for f in run_check(CASES["tby.completeness"]) if "completeness" in f.evidence]
    assert len(share) == 1 and values.statistic(RULES["tby.completeness"], share[0].evidence) is None
    for evidence in (None, {}, {"peak_z": 5.0}, {"peak_z": "5", "t": 4.0}, {"peak_z": True, "t": 4.0}):
        assert values.statistic(SPIKES, evidence) is None
    assert values.statistic(SPIKES, {"peak_z": 5, "t": 4}) == 5.0
    assert values.compared(SPIKES, {"peak_z": 5, "t": 4}) == 4.0
