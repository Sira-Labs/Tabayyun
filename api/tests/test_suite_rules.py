"""Rules per series of a suite's checks (spec 047): their shape, glob matching, the first
match, metadata conditions, resolution to configurations per series, and the validation of
rules with the checks (`suites.validate_checks`). No database."""

from __future__ import annotations

import time
from typing import Any

import pytest
import structlog

from plugin_support import load, series
from tabayyun.db.models import SERIES_KINDS
from tabayyun.jobs import names
from tabayyun.plugins import host
from tabayyun.plugins.registry import Registry
from tabayyun.services import dataset_runs, rescoring, suite_rules, suite_yaml, suites
from tabayyun.services import runs as runs_service
from tabayyun.services.suite_rules import (
    RuleError,
    SeriesFacts,
    decide,
    glob_match,
    matches,
    normalise,
    resolve,
)

SPIKES = "tby.spikes"
FEEDER = SeriesFacts(id="1", name="feeder-north", external_id="F.N.01", unit="kW", metadata={"site": "north"})
OTHER = SeriesFacts(id="2", name="pump-7", external_id="feeder-pump", unit="bar")
STATUS = SeriesFacts(id="3", name="breaker", external_id="BRK", unit=None, kind="status")


def _rule(where: dict[str, Any], **decision: Any) -> dict[str, Any]:
    return {"where": where, **(decision or {"skip": True})}


def _error(raw: object) -> RuleError:
    with pytest.raises(RuleError) as caught:
        normalise(raw)
    return caught.value


def test_the_kinds_are_those_of_the_series_model():
    assert suite_rules.KINDS == SERIES_KINDS


def test_rules_are_stored_with_unit_and_kind_as_lists():
    raw = [
        {"where": {"name": "feeder-*", "unit": ["kW", "MW", "kW"]}, "params": {"t": 8}},
        {"where": {"kind": "status", "metadata": {"site": "north", "line": 3, "spare": False}}, "skip": True},
        {"where": {"unit": "kW"}, "params": {"t": 5}, "skip": None},
    ]
    assert normalise(raw) == [
        {"where": {"name": "feeder-*", "unit": ["kW", "MW"]}, "params": {"t": 8}},
        {
            "where": {"kind": ["status"], "metadata": {"site": "north", "line": 3, "spare": False}},
            "skip": True,
        },
        {"where": {"unit": ["kW"]}, "params": {"t": 5}},
    ]
    assert normalise(None) == [] and normalise([]) == []
    # What is stored is accepted again unchanged.
    assert normalise(normalise(raw)) == normalise(raw)


@pytest.mark.parametrize(
    ("raw", "place", "message"),
    [
        ({"where": {}}, "rules", "must be a list"),
        ("skip", "rules", "must be a list"),
        (["skip"], "rules[0]", "must be an object"),
        ([{"params": {"t": 1}}], "rules[0]", "needs `where`"),
        ([{"where": {"unit": "kW"}}], "rules[0]", "exactly one of `params` and `skip: true`"),
        ([_rule({"unit": "kW"}, params={"t": 1}, skip=True)], "rules[0]", "exactly one of"),
        ([_rule({"unit": "kW"}, skip=False)], "rules[0].skip", "must be `true`"),
        ([_rule({"unit": "kW"}, skip="yes")], "rules[0].skip", "must be `true`"),
        ([_rule({"unit": "kW"}, params={})], "rules[0].params", "at least one parameter"),
        ([_rule({"unit": "kW"}, params=[1])], "rules[0].params", "must be an object"),
        ([_rule({"unit": "kW"}, params={1: 2})], "rules[0].params", "a key that is not text"),
        ([{"where": {"unit": "kW"}, "skip": True, "then": 1}], "rules[0].then", "unknown key"),
        ([_rule({})], "rules[0].where", "at least one of name, unit, kind, metadata"),
        ([_rule([])], "rules[0].where", "must be an object"),
        ([_rule({"tag": "x"})], "rules[0].where.tag", "unknown key"),
        ([_rule({1: "x"})], "rules[0].where", "a key that is not text"),
        ([_rule({"name": ""})], "rules[0].where.name", "must not be empty"),
        ([_rule({"name": 5})], "rules[0].where.name", "must be text"),
        ([_rule({"name": ["a*"]})], "rules[0].where.name", "must be text"),
        ([_rule({"name": "a" * 201})], "rules[0].where.name", "at most 200 characters"),
        ([_rule({"name": "a\x00*"})], "rules[0].where.name", "NUL"),
        ([_rule({"unit": []})], "rules[0].where.unit", "at least one value"),
        ([_rule({"unit": ["kW"] * 21})], "rules[0].where.unit", "at most 20 values"),
        ([_rule({"unit": ["kW", 5]})], "rules[0].where.unit[1]", "must be text"),
        ([_rule({"unit": {"is": "kW"}})], "rules[0].where.unit", "must be text"),
        ([_rule({"unit": "k" * 65})], "rules[0].where.unit", "at most 64 characters"),
        ([_rule({"unit": True})], "rules[0].where.unit", "quote a value that reads as"),
        # YAML reads an unquoted `on` as a boolean.
        ([_rule({"kind": True})], "rules[0].where.kind", "quote a value that reads as"),
        ([_rule({"kind": "sensor"})], "rules[0].where.kind", "one of measurement, counter, setpoint, status"),
        ([_rule({"kind": ["status", "x"]})], "rules[0].where.kind[1]", "one of measurement"),
        ([_rule({"metadata": {}})], "rules[0].where.metadata", "at least one key"),
        ([_rule({"metadata": "north"})], "rules[0].where.metadata", "must be an object"),
        ([_rule({"metadata": {"site": ["north"]}})], "rules[0].where.metadata.site", "text, a number or a"),
        ([_rule({"metadata": {"site": None}})], "rules[0].where.metadata.site", "text, a number or a"),
        ([_rule({"metadata": {"x": float("nan")}})], "rules[0].where.metadata.x", "finite"),
        ([_rule({"metadata": {"x": float("inf")}})], "rules[0].where.metadata.x", "finite"),
        ([_rule({"metadata": {"x": 2**63}})], "rules[0].where.metadata.x", "64 bits"),
        ([_rule({"metadata": {"x": "y" * 257}})], "rules[0].where.metadata.x", "at most 256"),
        ([_rule({"metadata": {"": 1}})], "rules[0].where.metadata", "keys must be 1 to 128"),
        ([_rule({"metadata": {str(i): i for i in range(21)}})], "rules[0].where.metadata", "at most 20 keys"),
        ([_rule({"unit": "kW"}), _rule({"unit": 1})], "rules[1].where.unit", "must be text"),
        ([_rule({"unit": "kW"})] * 51, "rules", "at most 50 rules"),
    ],
)
def test_a_rule_of_the_wrong_shape_is_refused_with_its_place(raw, place, message):
    error = _error(raw)
    assert error.place == place
    assert message in error.message, error.message
    assert str(error) == f"{place}: {error.message}"


def test_fifty_rules_are_allowed():
    assert len(normalise([_rule({"unit": "kW"})] * 50)) == 50


@pytest.mark.parametrize(
    ("pattern", "text", "expected"),
    [
        ("feeder-*", "feeder-north", True),
        ("feeder-*", "feeder-", True),
        ("feeder-*", "Feeder-north", False),  # case-sensitive
        ("feeder-*", "a feeder-north", False),  # the whole name
        ("*north", "feeder-north", True),
        ("*", "", True),
        ("*", "anything", True),
        ("", "", True),
        ("", "a", False),
        ("?", "", False),
        ("?", "a", True),
        ("?", "ab", False),
        ("f??der", "feeder", True),
        ("a*b*c", "a-b-b-c", True),
        ("a*b*c", "a-b-b", False),
        ("**a**", "bab", True),
        ("*.PV", "FIC101.PV", True),
        ("*.PV", "FIC101xPV", False),  # a dot is a dot
        # No classes, no escapes, no regular expressions: these characters stand for themselves.
        ("FIC[101]", "FIC[101]", True),
        ("FIC[101]", "FIC1", False),
        ("[a-z]*", "abc", False),
        ("[a-z]*", "[a-z]bc", True),
        ("a\\*", "a\\b", True),
        ("a\\*", "a*", False),
        ("(a|b)+$", "a", False),
        ("(a|b)+$", "(a|b)+$", True),
        ("a.c", "abc", False),
        ("ä*", "äöü", True),
        ("*é", "café", True),
    ],
)
def test_glob_matching(pattern, text, expected):
    assert glob_match(pattern, text) is expected


def test_both_ways_of_matching_a_glob_agree():
    """A pattern without `?` is matched by searching for its pieces; that must give what the
    walk over single characters gives, for every pattern and text over a small alphabet."""
    alphabet = "ab*"
    patterns = [""]
    for _ in range(5):
        patterns = [""] + [p + c for p in patterns for c in alphabet]
    texts = [""]
    for _ in range(6):
        texts = [""] + [t + c for t in texts for c in "ab"]
    patterns, texts = sorted(set(patterns)), sorted(set(texts))
    assert len(patterns) == 364 and len(texts) == 127
    for pattern in patterns:
        for text in texts:
            assert glob_match(pattern, text) == suite_rules._glob_walk(pattern, text), (pattern, text)
    # With a `?` there is one way only; a few fixed points of it.
    assert glob_match("a?c*", "abcde") and not glob_match("a?c*", "ac")
    assert glob_match("*?", "a") and not glob_match("*?", "")


def test_a_glob_cannot_be_made_slow():
    """The pattern a backtracking regular expression chokes on: at most pattern x text steps."""
    pattern = "*a" * 99 + "*b"  # 200 characters, the longest allowed
    assert len(pattern) == suite_rules.MAX_GLOB
    started = time.perf_counter()
    assert glob_match(pattern, "a" * 20_000) is False
    assert glob_match(pattern, "a" * 20_000 + "b") is True
    slow = "*a?" * 66 + "*b"  # with `?`: the walk over single characters
    assert len(slow) == suite_rules.MAX_GLOB
    assert glob_match(slow, "a" * 5_000) is False
    assert glob_match(slow, "a" * 5_000 + "b") is True
    assert time.perf_counter() - started < 5


def test_a_glob_matches_the_name_or_the_external_id():
    assert matches({"name": "feeder-*"}, FEEDER)  # the name
    assert matches({"name": "F.N.*"}, FEEDER)  # the external id
    assert matches({"name": "feeder-*"}, OTHER)  # its external id is `feeder-pump`
    assert not matches({"name": "feeder-*"}, STATUS)


def test_every_condition_must_hold():
    where = normalise([_rule({"name": "feeder-*", "unit": ["kW", "MW"], "kind": "measurement"})])[0]["where"]
    assert matches(where, FEEDER)
    assert not matches(where, OTHER)  # the name matches, the unit does not
    assert not matches({"unit": ["kW"]}, STATUS)  # a series without a unit matches no unit
    assert not matches({"unit": ["kw"]}, FEEDER)  # units compare as written
    assert matches({"kind": ["status", "counter"]}, STATUS)
    assert not matches({"kind": ["status"]}, FEEDER)


def test_metadata_conditions_compare_as_equal():
    facts = SeriesFacts(
        id="9", name="n", external_id="e", metadata={"site": "north", "line": 3, "spare": False, "gain": 1.5}
    )
    assert matches({"metadata": {"site": "north"}}, facts)
    assert matches({"metadata": {"site": "north", "line": 3}}, facts)
    assert matches({"metadata": {"line": 3.0}}, facts)  # numbers compare by value
    assert matches({"metadata": {"gain": 1.5, "spare": False}}, facts)
    assert not matches({"metadata": {"site": "south"}}, facts)
    assert not matches({"metadata": {"site": "north", "line": 4}}, facts)
    assert not matches({"metadata": {"line": "3"}}, facts)  # text is not a number
    assert not matches({"metadata": {"spare": 0}}, facts)  # a boolean is not a number
    assert not matches(
        {"metadata": {"line": True}}, SeriesFacts(id="9", name="n", external_id="e", metadata={"line": 1})
    )
    # A condition on a key the series lacks does not match.
    assert not matches({"metadata": {"area": "north"}}, facts)
    assert not matches({"metadata": {"site": "north"}}, OTHER)
    # A stored value that is not a scalar equals nothing.
    nested = SeriesFacts(id="9", name="n", external_id="e", metadata={"site": {"name": "north"}})
    assert not matches({"metadata": {"site": "north"}}, nested)


def _spikes(rules: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
    return {
        "id": SPIKES,
        "enabled": True,
        "params": {"t": 6, "window": 11},
        "rules": normalise(rules),
        **more,
    }


EXAMPLE = [
    _rule({"name": "feeder-*", "unit": ["kW", "MW"]}, params={"t": 8}),
    _rule({"kind": "status"}),
]


def test_the_first_rule_that_matches_decides():
    check = _spikes(
        [
            _rule({"unit": "kW"}, params={"t": 8}),
            _rule({"name": "feeder-*"}),  # would skip the feeder, but the first rule decided
            _rule({"name": "*"}, params={"t": 9}),
        ]
    )
    feeder, other = decide(check, FEEDER), decide(check, OTHER)
    # The rule's parameters lie over the check's.
    assert (feeder.rule, feeder.params, feeder.skipped) == (0, {"t": 8, "window": 11}, False)
    assert (other.rule, other.params, other.skipped) == (1, None, True)
    assert decide(check, STATUS).rule == 2
    # A series no rule matches gets the check's parameters.
    plain = decide(_spikes([_rule({"unit": "MW"}, params={"t": 8})]), FEEDER)
    assert (plain.rule, plain.params) == (None, {"t": 6, "window": 11})
    assert decide({"id": SPIKES}, FEEDER) == suite_rules.Decision(rule=None, params={})


def test_resolution_gives_each_series_its_checks_and_counts_the_rules():
    checks = [
        {"id": "tby.completeness", "enabled": True, "params": {}},
        _spikes(EXAMPLE),
        # A disabled check's rules are kept and not applied.
        {"id": "tby.flatline", "enabled": False, "params": {}, "rules": normalise([_rule({"name": "*"})])},
    ]
    assert suite_rules.has_rules(checks)
    resolved = resolve(checks, [FEEDER, OTHER, STATUS])
    assert resolved.per_series == {
        "1": [("tby.completeness", {}), (SPIKES, {"t": 8, "window": 11})],
        "2": [("tby.completeness", {}), (SPIKES, {"t": 6, "window": 11})],
        "3": [("tby.completeness", {})],
    }
    assert resolved.counts == [
        {"check": SPIKES, "rule": 0, "series": 1, "skip": False},
        {"check": SPIKES, "rule": 1, "series": 1, "skip": True},
    ]
    assert resolved.params_for("1", SPIKES) == {"t": 8, "window": 11}
    assert resolved.params_for("3", SPIKES) is None
    # A rule that decided no series is counted with 0.
    assert resolve(checks, [OTHER]).counts[0] == {"check": SPIKES, "rule": 0, "series": 0, "skip": False}
    assert not suite_rules.has_rules(checks[:1]) and not suite_rules.has_rules(None)
    assert not suite_rules.has_rules([checks[2]])


def test_the_core_gets_an_entry_only_for_series_whose_checks_differ():
    checks = [
        {"id": "tby.completeness", "enabled": True, "params": {}},
        _spikes(EXAMPLE),
        {"id": "tby.balance_residual", "enabled": True, "params": {}},
        {"id": "plugin.p.c", "enabled": True, "params": {}, "rules": normalise([_rule({"name": "*"})])},
    ]
    configs = dataset_runs.run_configs(checks)
    resolved = resolve(checks, [FEEDER, OTHER, STATUS])
    assert dataset_runs.series_configs(configs, resolved) == {
        "1": [{"id": "tby.completeness", "params": None}, {"id": SPIKES, "params": {"t": 8, "window": 11}}],
        "3": [{"id": "tby.completeness", "params": None}],
    }
    assert dataset_runs.series_configs(configs, None) == {}
    # The plugin check: skipped everywhere by its rule.
    plugin_checks = dataset_runs.plugin_configs(checks)
    assert dataset_runs.plugin_series_params(plugin_checks, resolved) == {
        "plugin.p.c": {"1": None, "2": None, "3": None}
    }
    assert dataset_runs.plugin_series_params(plugin_checks, None) == {}
    # The run still belongs to a worker that has the plugins.
    assert runs_service.queue_for(checks) == names.PLUGINS_QUEUE


def test_rescoring_resolves_the_rules_for_its_series():
    checks = [
        {"id": "tby.completeness", "enabled": True, "params": {}},
        _spikes(EXAMPLE),
        {"id": "tby.balance_residual", "enabled": True, "params": {}},
    ]

    def configs(facts: SeriesFacts | None) -> tuple[Any, list[str]]:
        return rescoring.single_series_configs(checks, dataset_run=True, series=facts)

    plain = [{"id": "tby.completeness", "params": None}, {"id": SPIKES, "params": {"t": 6, "window": 11}}]
    assert configs(None) == (plain, ["tby.balance_residual"])
    assert configs(OTHER) == (plain, ["tby.balance_residual"])
    assert configs(FEEDER)[0][1] == {"id": SPIKES, "params": {"t": 8, "window": 11}}
    assert configs(STATUS) == ([{"id": "tby.completeness", "params": None}], ["tby.balance_residual"])


# Validation with the checks


def _check_error(checks: list[dict[str, Any]], plugins: Registry = suites.NO_PLUGINS) -> suites.SuiteError:
    with pytest.raises(suites.SuiteError) as caught:
        suites.validate_checks(checks, plugins)
    return caught.value


def test_rules_are_validated_and_stored_with_their_check():
    stored = suites.validate_checks(
        [
            {"id": "tby.completeness"},
            {"id": SPIKES, "params": {"t": 6}, "rules": EXAMPLE},
            {"id": "tby.flatline", "enabled": False, "rules": []},
        ]
    )
    assert stored == [
        {"id": "tby.completeness", "enabled": True, "params": {}},
        {"id": SPIKES, "enabled": True, "params": {"t": 6}, "rules": normalise(EXAMPLE)},
        # A check without rules is stored as before spec 047.
        {"id": "tby.flatline", "enabled": False, "params": {}},
    ]
    assert suites.validate_checks(stored) == stored


@pytest.mark.parametrize(
    ("rules", "place", "message"),
    [
        # A parameter the check does not have.
        (
            [_rule({"unit": "kW"}, params={"treshold": 8})],
            "rules[0].params.treshold",
            "has no parameter `treshold`",
        ),
        # One the core refuses, alone and merged with the check's own.
        ([_rule({"unit": "kW"}, params={"t": "high"})], "rules[0].params", SPIKES),
        ([_rule({"unit": "kW"}), _rule({"unit": "MW"}, params={"window": -1})], "rules[1].params", SPIKES),
        ([_rule({"unit": "kW"}, params={"t": float("nan")})], "rules[0].params.t", "finite number"),
        ([_rule({"unit": "kW"}, params={"t": float("-inf")})], "rules[0].params.t", "finite number"),
        ([_rule({"unit": "kW"}, params={"t": 2**64})], "rules[0].params.t", "64 bits"),
        ([_rule({"unit": "kW"}, params={"cluster_gap": "1h\x00"})], "rules[0].params.cluster_gap", "NUL"),
        ([_rule({"unit": "kW"}, params={"t": [[[[[[[[[1]]]]]]]]]})], "rules[0].params.t", "nested deeper"),
        ([_rule({"unit": []})], "rules[0].where.unit", "at least one value"),
        ([_rule({"unit": "kW"}, params={"t": 8}, skip=True)], "rules[0]", "exactly one of"),
        ([_rule({"unit": "kW"})] * 51, "rules", "at most 50 rules"),
    ],
)
def test_a_wrong_rule_is_a_suite_error_that_names_the_check_and_the_rule(rules, place, message):
    error = _check_error([{"id": "tby.completeness"}, {"id": SPIKES, "params": {"t": 6}, "rules": rules}])
    assert error.field == "checks"
    assert error.place == f"checks[1].{place}"
    assert error.message.startswith(f"`{SPIKES}` {place}: ")
    assert message in error.detail, error.detail


def test_rules_are_refused_on_checks_across_series():
    for check_id in ("tby.balance_residual", "energy.pv.irradiance_consistency"):
        error = _check_error([{"id": check_id, "rules": [_rule({"unit": "kW"})]}])
        assert error.place == "checks[0].rules"
        assert "not allowed on a check across the series of a group" in error.message
        assert check_id in error.message
    # Without rules such a check is fine, also with an empty list.
    assert suites.validate_checks([{"id": "tby.balance_residual", "rules": []}])


def test_check_errors_carry_their_place():
    """What spec 027 refuses keeps its message; the place is new (the YAML routes answer it)."""
    cases = [
        ([{"id": "tby.nope"}], "checks[0].id", "unknown check `tby.nope`"),
        (
            [{"id": SPIKES}, {"id": "plugin.x.y"}],
            "checks[1].id",
            "plugin check `plugin.x.y` is not installed",
        ),
        ([{"id": SPIKES}, {"id": SPIKES}], "checks[1].id", f"`{SPIKES}` is listed twice"),
        (
            [{"id": SPIKES, "params": {"nope": 1}}],
            "checks[0].params.nope",
            f"`{SPIKES}` has no parameter `nope`",
        ),
        ([{"id": SPIKES, "params": {"t": "high"}}], "checks[0].params", SPIKES),
        (
            [{"id": "tby.sampling_regularity", "params": {"timezone": "Mars/Olympus"}}],
            "checks[0].params",
            "tby.sampling_regularity",
        ),
        ([], "checks", "a suite needs at least one check"),
        ([{"id": SPIKES, "enabled": False}], "checks", "at least one check must be switched on"),
    ]
    for checks, place, message in cases:
        error = _check_error(checks)
        assert (error.field, error.place) == ("checks", place)
        assert message in error.message
        assert error.detail == error.message


ECHO = """
    return [finding(context, summary=f"step={params['step']} label={params['label']}")]
"""


@pytest.fixture
def echo(tmp_path) -> Registry:
    """A plugin whose check says which parameters it got."""
    # The plugin harness, which a test of `test_plugins_sandbox.py` runs in this process, points
    # structlog at a stream that pytest has closed by now; the host logs when a child starts.
    structlog.reset_defaults()
    plugin = load(tmp_path, "echo", {"params": ECHO}, defaults={"step": 1.0, "label": "plain"})
    return Registry(directory=tmp_path, plugins={plugin.id: plugin})


def test_a_plugin_checks_rules_are_validated_against_its_manifest(echo):
    check_id = "plugin.echo.params"
    rules = [_rule({"unit": "kW"}, params={"step": 2.5}), _rule({"kind": "status"})]
    stored = suites.validate_checks([{"id": check_id, "params": {"label": "x"}, "rules": rules}], echo)
    assert stored[0]["rules"] == normalise(rules)
    error = _check_error([{"id": check_id, "rules": [_rule({"unit": "kW"}, params={"stride": 2})]}], echo)
    assert error.place == "checks[0].rules[0].params.stride" and "no parameter `stride`" in error.detail
    error = _check_error([{"id": check_id, "rules": [_rule({"unit": "kW"}, params={"step": "wide"})]}], echo)
    assert error.place == "checks[0].rules[0].params" and "`step` must be a finite number" in error.detail


def test_the_plugin_host_gives_each_series_its_parameters_and_leaves_skipped_ones_out(echo):
    """The host's part of the acceptance criterion; the sandbox is not needed to see that a
    skipped series is not sent (`relaxed` runs where no sandbox is available)."""
    check_id = "plugin.echo.params"
    deps = host.Deps(registry=echo, config=host.HostConfig(mode="relaxed"))
    checks = [{"id": check_id, "params": {"label": "suite"}}]
    decided = {check_id: {"a": {"label": "suite", "step": 2.5}, "c": None}}
    outcome = host.run_checks(
        deps, checks, series("a", "b", "c"), window=(0, 10**18 * 2), now_ns=10**18, series_params=decided
    )
    summaries = {sid: [f["summary"] for f in found] for sid, found in outcome.findings.items()}
    assert summaries == {"a": ["step=2.5 label=suite"], "b": ["step=1.0 label=suite"]}
    # A series a rule skips is not listed as a check that did not run.
    assert outcome.skipped == {}

    # A plugin that is not installed: the skipped series is not reported for it either.
    gone = host.run_checks(
        host.Deps(registry=Registry(), config=host.HostConfig()),
        checks,
        series("a", "c"),
        window=(0, 2),
        now_ns=1,
        series_params={check_id: {"c": None}},
    )
    assert gone.skipped == {"a": [{"check": check_id, "reason": host.NOT_INSTALLED}]}

    # Parameters the manifest here does not take cost that series, not the others.
    odd = host.run_checks(
        deps,
        checks,
        series("a", "b"),
        window=(0, 10**18 * 2),
        now_ns=10**18,
        series_params={check_id: {"a": {"stride": 1}}},
    )
    assert list(odd.findings) == ["b"]
    assert odd.skipped["a"][0]["reason"].startswith("invalid parameters:")


# A cron expression may repeat a value, so its length has no natural end.
LONGEST_SCHEDULE = ",".join(["5"] * 124) + " * * * *"


def _wide_rules(n_rules: int) -> list[dict[str, Any]]:
    """Rules at the limits of one rule: 20 metadata keys of 128 characters, values of 256."""
    return [
        {
            "where": {"metadata": {f"{r:02d}{k:02d}".ljust(128, "k"): "v" * 256 for k in range(20)}},
            "skip": True,
        }
        for r in range(n_rules)
    ]


def test_checks_too_large_for_their_yaml_form_are_refused():
    # 50 such rules are within every single limit and 384 000 bytes of keys and values.
    with pytest.raises(suites.SuiteError) as caught:
        suites.validate_checks([{"id": SPIKES, "rules": _wide_rules(50)}])
    assert caught.value.field == "checks"
    assert "are larger than 248 KiB written as YAML" in caught.value.message


def test_the_largest_checks_the_api_stores_come_back_from_their_yaml_form():
    stored = suites.validate_checks([{"id": SPIKES, "rules": _wide_rules(30)}])
    text = suite_yaml.export(
        name="\U0001f600" * 256, dataset="\x07" * 256, schedule=LONGEST_SCHEDULE, enabled=False, checks=stored
    )
    doc = suite_yaml.parse(text)
    assert doc.schedule == LONGEST_SCHEDULE
    assert suites.validate_checks(doc.checks) == stored


def test_a_schedule_is_limited_in_length():
    assert len(LONGEST_SCHEDULE) == suites.MAX_SCHEDULE - 1
    assert suites.validate_schedule(LONGEST_SCHEDULE) == LONGEST_SCHEDULE
    with pytest.raises(suites.SuiteError) as caught:
        suites.validate_schedule("5,5," + LONGEST_SCHEDULE)
    assert (caught.value.field, caught.value.message) == ("schedule", "must be at most 256 characters")
