"""The YAML form of a suite (spec 047): parse errors with their places, the guard, the
export's shape, and the round trips in both directions. No database."""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from tabayyun.jobs import names
from tabayyun.services import suite_yaml, suites
from tabayyun.services.suite_yaml import SuiteDocument, SuiteYamlError, export, parse, yaml_place
from tabayyun.yamlguard import plain_yaml

# `tabayyun.jobs` is imported before the services: `services.suites` imported first runs into
# the import cycle `dataset_runs` -> `jobs` -> `dataset_runs` (the note in `dataset_runs`).
assert names.QUEUES

# The example of the spec with the parameter `tby.spikes` has (`t`; the spec wrote `threshold`).
EXAMPLE = """\
suite: Plant A, hourly
dataset: Plant A            # the dataset's name in the workspace
schedule: "5 * * * *"       # optional
enabled: true               # optional, default true
checks:
  - check: tby.completeness
  - check: tby.spikes
    params: {t: 6}
    for_each:
      - where: {name: "feeder-*", unit: [kW, MW]}
        params: {t: 8}
      - where: {kind: status}
        skip: true
  - check: tby.flatline
    enabled: false
"""
EXPORTED = """\
suite: Plant A, hourly
dataset: Plant A
schedule: 5 * * * *
checks:
- check: tby.completeness
- check: tby.spikes
  params:
    t: 6
  for_each:
  - where:
      name: feeder-*
      unit:
      - kW
      - MW
    params:
      t: 8
  - where:
      kind: status
    skip: true
- check: tby.flatline
  enabled: false
"""


def _stored(doc: SuiteDocument) -> list[dict[str, Any]]:
    return suites.validate_checks(doc.checks)


def _export(doc: SuiteDocument, checks: list[dict[str, Any]] | None = None) -> str:
    return export(
        name=suites.validate_name(doc.name),
        dataset=doc.dataset,
        schedule=suites.validate_schedule(doc.schedule),
        enabled=doc.enabled,
        checks=_stored(doc) if checks is None else checks,
    )


def _error(text: str) -> SuiteYamlError:
    with pytest.raises(SuiteYamlError) as caught:
        parse(text)
    return caught.value


def _suite_error(text: str) -> str:
    """The 422 of the YAML routes for a document that parses but is not a valid suite."""
    doc = parse(text)
    with pytest.raises(suites.SuiteError) as caught:
        suites.validate_name(doc.name)
        suites.validate_schedule(doc.schedule)
        suites.validate_checks(doc.checks)
    return f"{yaml_place(caught.value.place)}: {caught.value.detail}"


def test_the_example_is_read_into_the_json_form():
    doc = parse(EXAMPLE)
    assert doc == SuiteDocument(
        name="Plant A, hourly",
        dataset="Plant A",
        schedule="5 * * * *",
        enabled=True,
        checks=[
            {"id": "tby.completeness", "enabled": True, "params": {}},
            {
                "id": "tby.spikes",
                "enabled": True,
                "params": {"t": 6},
                "rules": [
                    {"where": {"name": "feeder-*", "unit": ["kW", "MW"]}, "params": {"t": 8}},
                    {"where": {"kind": "status"}, "skip": True},
                ],
            },
            {"id": "tby.flatline", "enabled": False, "params": {}},
        ],
    )
    assert _stored(doc)[1]["rules"][1] == {"where": {"kind": ["status"]}, "skip": True}


def test_the_optional_keys_have_their_defaults():
    doc = parse("suite: s\nchecks:\n  - check: tby.spikes\n")
    assert (doc.dataset, doc.schedule, doc.enabled) == (None, None, True)
    assert doc.checks == [{"id": "tby.spikes", "enabled": True, "params": {}}]
    # A null is the default too.
    text = "suite: s\ndataset: ~\nschedule: null\nenabled:\nchecks:\n  - check: tby.spikes\n    params:\n"
    assert parse(text) == doc
    text = "suite: s\nchecks:\n  - {check: tby.spikes, enabled: , for_each: }\n"
    assert parse(text) == doc


@pytest.mark.parametrize(
    ("text", "place", "message"),
    [
        ("", None, "the document must be a mapping"),
        ("- suite: s\n", None, "the document must be a mapping"),
        ("just text\n", None, "the document must be a mapping"),
        ("42\n", None, "the document must be a mapping"),
        ("2026-01-01\n", None, "must be text, a number, a boolean, a list or a mapping"),
        ("checks: []\n", "suite", "is required"),
        ("suite: s\n", "checks", "is required"),
        ("suite: s\nchecks:\n", "checks", "is required"),
        ("suite: s\nchecks: tby.spikes\n", "checks", "must be a list of checks"),
        ("suite: s\nchecks: {check: tby.spikes}\n", "checks", "must be a list of checks"),
        ("suite: s\nchecks: [tby.spikes]\n", "checks[0]", "must be a mapping"),
        ("suite: s\nchecks: [{params: {t: 1}}]\n", "checks[0]", "needs `check`"),
        ("suite: s\nchecks: [{check: tby.spikes, params: [1]}]\n", "checks[0].params", "must be a mapping"),
        ("suite: s\nchecks: [{check: tby.spikes, params: 5}]\n", "checks[0].params", "must be a mapping"),
        ("suite: s\nchecks: [{check: tby.spikes, enabled: 1}]\n", "checks[0].enabled", "true or false"),
        ("suite: s\nchecks: [{check: tby.spikes, enabled: 'yes'}]\n", "checks[0].enabled", "true or false"),
        ("suite: s\nchecks: [{check: 1}]\n", "checks[0].check", "must be text"),
        ("suite: s\nchecks: [{check: ''}]\n", "checks[0].check", "1 to 128 characters"),
        (f"suite: s\nchecks: [{{check: {'x' * 129}}}]\n", "checks[0].check", "1 to 128 characters"),
        ("suite: s\nchecks: [{check: a}, {check: b, then: 1}]\n", "checks[1].then", "unknown key"),
        ("suite: s\nchecks: [{check: a, id: b}]\n", "checks[0].id", "unknown key"),
        ("suite: s\nname: t\nchecks: []\n", "name", "unknown key (allowed: suite, dataset, schedule"),
        ("suite: s\n1: x\nchecks: []\n", None, "has a key that is not text: `1`"),
        ("suite: s\nchecks: [{check: a, params: {1: x}}]\n", "checks[0].params", "a key that is not text"),
        ("suite: s\nchecks: [{check: a, params: {true: x}}]\n", "checks[0].params", "a key that is not"),
        # YAML reads these as a number, a boolean and a date.
        ("suite: 2026\nchecks: []\n", "suite", "must be text (quote it"),
        ("suite: yes\nchecks: []\n", "suite", "must be text (quote it"),
        ("suite: 2026-01-01\nchecks: []\n", "suite", "must be text, a number, a boolean"),
        ("suite: s\ndataset: on\nchecks: []\n", "dataset", "must be text (quote it"),
        ("suite: s\ndataset: [a]\nchecks: []\n", "dataset", "must be text"),
        ("suite: s\nschedule: 5\nchecks: []\n", "schedule", "must be text (quote it"),
        ("suite: s\nenabled: 'on'\nchecks: []\n", "enabled", "must be true or false"),
        ("suite: s\nenabled: 1\nchecks: []\n", "enabled", "must be true or false"),
        ("suite: s\nchecks: [{check: a, params: {t: .nan}}]\n", "checks[0].params.t", "finite number"),
        ("suite: s\nchecks: [{check: a, params: {t: -.inf}}]\n", "checks[0].params.t", "finite number"),
        ("suite: s\nchecks: [{check: a, params: {t: 1.0e+999}}]\n", "checks[0].params.t", "finite number"),
        (f"suite: s\nchecks: [{{check: a, params: {{t: {2**64}}}}}]\n", "checks[0].params.t", "64 bits"),
        ("suite: s\nchecks: [{check: a, params: {since: 2026-01-01}}]\n", "checks[0].params.since", "quote"),
        ('suite: "a\\0b"\nchecks: []\n', "suite", "NUL"),
        ('suite: "a\\uD800"\nchecks: []\n', "suite", "half a surrogate pair"),
        ('suite: s\nchecks: [{check: a, params: {"t\\0": 1}}]\n', "checks[0].params", "a key with a NUL"),
        ('suite: s\nchecks: [{check: a, params: {"\\uDC00": 1}}]\n', "checks[0].params", "a key with half"),
        ('suite: s\nchecks: [{check: a, for_each: [{where: {name: "x\\0"}, skip: true}]}]\n',
         "checks[0].for_each[0].where.name", "NUL"),
        (f"suite: s\nchecks: [{{check: a, params: {{x: {'y' * 10_001}}}}}]\n", "checks[0].params.x", "most"),
    ],
)  # fmt: skip
def test_a_document_that_is_not_a_suite_is_refused_with_its_place(text, place, message):
    error = _error(text)
    assert error.place == place
    assert message in error.message, error.message
    assert str(error) == (error.message if place is None else f"{place}: {error.message}")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("suite: [unclosed\n", "not YAML: line 2:"),
        ("suite: s\n  checks: []\n", "not YAML: line 2:"),
        ("suite: s\n---\nsuite: t\n", "not YAML: line 2:"),
        ("suite: \x07\n", "not YAML:"),
        ("suite: \ud800\n", "not YAML:"),
        ("suite: 2026-02-30\n", "holds a value YAML cannot read"),
        # The guard of the plugin manifests, with the line.
        ("base: &b {a: 1}\nsuite: s\n", "line 1: anchors and aliases are not allowed"),
        ("suite: &n s\nchecks: []\n", "line 1: anchors and aliases are not allowed"),
        ("suite: s\nchecks:\n  - check: a\n    params: *p\n", "line 4: anchors and aliases are not allowed"),
        ("suite: s\nchecks:\n  - <<: {check: a}\n", "line 3: merge keys are not allowed"),
        ("suite: !!str 5\n", "line 1: tags are not allowed"),
        ("suite: s\nchecks:\n  - check: !custom a\n", "line 3: tags are not allowed"),
        ("suite: s\nsuite: t\n", "line 2: key `suite` is given twice"),
        ("suite: s\nchecks:\n  - check: a\n    params: {t: 1, t: 2}\n", "line 4: key `t` is given twice"),
        ("suite: s\nchecks: " + "[" * 3000 + "]" * 3000 + "\n", "nested too deeply"),
    ],
)
def test_text_that_is_not_plain_yaml_is_refused_with_its_line(text, message):
    error = _error(text)
    assert error.place is None
    assert message in str(error), str(error)


def test_a_billion_laughs_is_refused_before_anything_is_built():
    lines = ["a0: &a0 {k: v}"] + [f"a{i}: &a{i} {{<<: *a{i - 1}, x{i}: *a{i - 1}}}" for i in range(1, 40)]
    assert "line 1: anchors and aliases are not allowed" in str(_error("\n".join(lines) + "\nsuite: s\n"))


def test_the_text_is_limited_to_256_kib():
    head = "suite: s\nchecks: [{check: tby.spikes}]\n"
    fits = head + "#" * (suite_yaml.MAX_BYTES - len(head))
    assert len(fits.encode()) == suite_yaml.MAX_BYTES
    assert parse(fits).name == "s"
    assert "larger than 256 KiB" in str(_error(fits + "#"))
    # Bytes count, not characters.
    assert "larger than 256 KiB" in str(_error(head + "# " + "ä" * (suite_yaml.MAX_BYTES // 2)))


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (("{t: 8}", "{treshold: 8}"), "checks[1].for_each[0].params.treshold: `tby.spikes` has no parameter"),
        (("unit: [kW, MW]", "unit: []"), "checks[1].for_each[0].where.unit: must name at least one value"),
        (("unit: [kW, MW]", "unit: [kW, 5]"), "checks[1].for_each[0].where.unit[1]: must be text (in YAML"),
        (("{kind: status}", "{kind: on}"), "checks[1].for_each[1].where.kind: must be text (in YAML, quote"),
        (("{kind: status}", "{kind: valve}"), "checks[1].for_each[1].where.kind: must be one of measurement"),
        (("{kind: status}", "{tag: x}"), "checks[1].for_each[1].where.tag: unknown key"),
        (("skip: true", "skip: false"), "checks[1].for_each[1].skip: must be `true`"),
        (("skip: true", "skip: true\n        params: {t: 9}"), "checks[1].for_each[1]: needs exactly one of"),
        (("\n        skip: true", ""), "checks[1].for_each[1]: needs exactly one of"),
        (("{t: 8}", "{t: high}"), "checks[1].for_each[0].params: "),
        (("params: {t: 6}", "params: {t: high}"), "checks[1].params: "),
        (("params: {t: 6}", "params: {tt: 6}"), "checks[1].params.tt: `tby.spikes` has no parameter `tt`"),
        (("check: tby.spikes", "check: tby.sparks"), "checks[1].check: unknown check `tby.sparks`"),
        (("check: tby.spikes", "check: plugin.a.b"), "checks[1].check: plugin check `plugin.a.b` is not"),
        (("check: tby.flatline", "check: tby.completeness"), "checks[2].check: `tby.completeness` is listed"),
        (("check: tby.spikes", "check: tby.balance_residual"), "checks[1].params.t: "),
        (("suite: Plant A, hourly", f"suite: {'x' * 257}"), "suite: must be 1 to 256 characters"),
        (("suite: Plant A, hourly", "suite: '  '"), "suite: must be 1 to 256 characters"),
        (('"5 * * * *"', '"* * * * *"'), "schedule: must not fire more often"),
        (('"5 * * * *"', "hourly"), "schedule: must be a cron expression"),
    ],
)
def test_a_suite_the_json_api_would_refuse_is_refused_with_the_place_in_the_document(change, error):
    assert change[0] in EXAMPLE
    assert _suite_error(EXAMPLE.replace(*change)).startswith(error)


def test_rules_on_a_check_across_series_and_too_many_rules():
    rule = "{where: {unit: kW}, skip: true}"
    text = f"suite: s\nchecks:\n  - check: tby.balance_residual\n    for_each: [{rule}]\n"
    assert _suite_error(text).startswith("checks[0].for_each: rules are not allowed on a check across")
    rules = "\n".join("      - {where: {unit: kW}, skip: true}" for _ in range(51))
    text = f"suite: s\nchecks:\n  - check: tby.spikes\n    for_each:\n{rules}\n"
    assert _suite_error(text) == "checks[0].for_each: must hold at most 50 rules"
    assert _suite_error("suite: s\nchecks: []\n") == "checks: a suite needs at least one check"
    text = "suite: s\nchecks:\n  - check: tby.spikes\n    for_each: 5\n"
    assert _suite_error(text) == "checks[0].for_each: must be a list of rules"
    text = "suite: s\nchecks:\n  - check: tby.spikes\n    for_each: [skip]\n"
    assert _suite_error(text) == "checks[0].for_each[0]: must be an object"


def test_places_are_those_of_the_document():
    assert yaml_place("checks[1].rules[0].where.unit") == "checks[1].for_each[0].where.unit"
    assert yaml_place("checks[12].rules") == "checks[12].for_each"
    assert yaml_place("checks[0].id") == "checks[0].check"
    assert yaml_place("checks[0].params.rules") == "checks[0].params.rules"
    assert (
        yaml_place("checks[0].rules[0].where.metadata.rules") == "checks[0].for_each[0].where.metadata.rules"
    )
    assert (yaml_place("name"), yaml_place("dataset_id"), yaml_place("schedule")) == (
        "suite",
        "dataset",
        "schedule",
    )


def test_the_export_has_the_examples_shape_and_leaves_defaults_out():
    assert _export(parse(EXAMPLE)) == EXPORTED
    # No schedule, a deleted dataset, a disabled suite, one unit written as a scalar.
    checks = [
        {
            "id": "tby.spikes",
            "enabled": True,
            "params": {},
            "rules": [{"where": {"unit": ["kW"], "kind": ["status", "counter"]}, "skip": True}],
        }
    ]
    text = export(name="s", dataset=None, schedule=None, enabled=False, checks=checks)
    assert text == (
        "suite: s\nenabled: false\nchecks:\n- check: tby.spikes\n  for_each:\n"
        "  - where:\n      unit: kW\n      kind:\n      - status\n      - counter\n    skip: true\n"
    )


def test_parameters_are_written_in_one_order_whatever_the_stored_one():
    """The database returns the keys of a JSON object in its own order."""
    one = [{"id": "tby.spikes", "enabled": True, "params": {"window": 11, "t": 6, "max_width": 2}}]
    other = [{"id": "tby.spikes", "enabled": True, "params": {"t": 6, "max_width": 2, "window": 11}}]
    texts = [export(name="s", dataset="d", schedule=None, enabled=True, checks=c) for c in (one, other)]
    assert texts[0] == texts[1]
    assert texts[0].index("max_width") < texts[0].index("t: 6") < texts[0].index("window")


def test_saving_an_export_changes_nothing():
    """`export(import(text))`: the export of the example exports to itself."""
    first = _export(parse(EXAMPLE))
    again = _export(parse(first))
    assert again == first == EXPORTED
    assert parse(first) == parse(again)
    assert _stored(parse(first)) == _stored(parse(EXAMPLE))


TRICKY_TEXT = [
    "yes", "no", "on", "off", "true", "False", "null", "~", "1e3", "1E3", "12", "0x1F", "0o17", "1_000",
    "1.5", ".5", "-3", "+7", ".inf", "-.INF", ".nan", "2026-01-01", "2026-01-01T00:00:00Z", "12:30", "*",
    "*-north", "&anchor", "!tag", "<<", "a: b", "a #b", "- a", "? a", "[a]", "{a}", "'", '"', "\\", "%",
    "@x", "`x`", "|", ">", " lead", "trail ", "two\nlines", "tab\there", "ä°µΩ", "数据", "🙂", " ", "=",
    "a,b", "#",
]  # fmt: skip


@pytest.mark.parametrize("text", TRICKY_TEXT)
def test_text_yaml_could_misread_comes_back_as_text(text):
    """`import(export(suite))`: a suite, a dataset, a unit, a glob and a metadata value named
    like a boolean, a number, a date or YAML syntax are written so that they are read back
    as the same text, and the export passes the guard."""
    rules = [
        {
            "where": {"name": text, "unit": [text, "kW"], "metadata": {text: text}},
            "params": {"cluster_gap": text},
        },
        {"where": {"unit": [text]}, "skip": True},
    ]
    checks = [{"id": "tby.spikes", "enabled": True, "params": {"cluster_gap": text}, "rules": rules}]
    name = text.strip() or "x"
    exported = export(name=name, dataset=text, schedule=None, enabled=True, checks=checks)
    plain_yaml(exported)
    doc = parse(exported)
    assert (doc.name, doc.dataset, doc.schedule, doc.enabled) == (name, text, None, True)
    again = doc.checks[0]
    assert again["params"] == {"cluster_gap": text}
    assert again["rules"][0] == {
        "where": {"name": text, "unit": [text, "kW"], "metadata": {text: text}},
        "params": {"cluster_gap": text},
    }
    assert again["rules"][1] == {"where": {"unit": text}, "skip": True}
    # A reader of YAML 1.2 (where `1e3` is a number and `yes` is text) gets text as well: what
    # either version could take for something else is quoted.
    if suite_yaml._AMBIGUOUS.match(text):
        assert f'suite: "{text}"' in exported


def test_values_keep_their_types_through_the_yaml():
    params = {
        "t": 6,
        "max_width": 3,
        "min_scale": 0.1,
        "big": 1e16,
        "small": 1.5e-9,
        "negative": -2.5,
        "flag": True,
        "nothing": None,
        "text": "auto",
        "list": ["1d", "7d", 3, 1.5, False],
        "nested": {"b": [1, {"c": "x"}], "a": 1},
    }
    rule = {"where": {"metadata": {"line": 3, "gain": 1.5, "spare": False, "site": "3"}}, "params": params}
    checks = [{"id": "tby.spikes", "enabled": False, "params": params, "rules": [rule]}]
    doc = parse(export(name="s", dataset="d", schedule="5 * * * *", enabled=False, checks=checks))
    assert (doc.schedule, doc.enabled) == ("5 * * * *", False)
    assert doc.checks == [{"id": "tby.spikes", "enabled": False, "params": params, "rules": [rule]}]
    for key, value in params.items():
        assert type(doc.checks[0]["params"][key]) is type(value), key


def test_a_json_suite_with_rules_exports_and_imports_to_the_same_checks():
    stored = suites.validate_checks(
        [
            {"id": "tby.completeness"},
            {
                "id": "tby.spikes",
                "params": {"t": 6, "window": 11},
                "rules": [
                    {
                        "where": {"name": "*", "unit": "1e3", "kind": ["status", "counter"]},
                        "params": {"t": 8.5},
                    },
                    {"where": {"metadata": {"site": "yes", "line": 3, "spare": True}}, "skip": True},
                    {"where": {"unit": ["kW", "MW"]}, "params": {"cluster_gap": "2h", "max_width": 2}},
                ],
            },
            {"id": "tby.flatline", "enabled": False, "params": {"min_duration": "1h"}},
            {"id": "tby.balance_residual", "params": {"k": 4}},
        ]
    )
    text = export(name="yes", dataset="1e3", schedule=None, enabled=True, checks=stored)
    doc = parse(text)
    assert (doc.name, doc.dataset) == ("yes", "1e3")
    assert _stored(doc) == stored
    assert (
        export(name=doc.name, dataset=doc.dataset, schedule=None, enabled=True, checks=_stored(doc)) == text
    )


def test_the_export_never_writes_anchors():
    """PyYAML writes an anchor and an alias for an object it meets twice."""
    shared = {"t": 8, "window": 11}
    where = {"unit": ["kW"]}
    checks = [
        {
            "id": "tby.spikes",
            "enabled": True,
            "params": shared,
            "rules": [{"where": where, "params": shared}, {"where": where, "params": shared}],
        }
    ]
    text = export(name="s", dataset="d", schedule=None, enabled=True, checks=checks)
    assert "&" not in text and "*" not in text
    plain_yaml(text)
    assert parse(text).checks[0]["rules"][1]["params"] == shared
    # The plain dumper would have: this is what the guard is spared.
    assert "&id001" in yaml.safe_dump({"a": shared, "b": shared})
