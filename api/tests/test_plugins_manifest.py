"""Plugin manifests (spec 046): one test per rule, the registry, and parameter validation."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tabayyun import plugins
from tabayyun.jobs import names
from tabayyun.plugins.manifest import (
    MAX_MANIFEST_BYTES,
    ManifestError,
    ParamError,
    load_manifest,
    merged_params,
    parse_manifest,
    validate_params,
)
from tabayyun.plugins.registry import Registry
from tabayyun.services import dataset_runs, rescoring, suggestions
from tabayyun.services import runs as runs_service
from tabayyun.services import suites as suites_service
from tabayyun.settings import QUEUES

EXAMPLE = Path(__file__).resolve().parents[2] / "deploy" / "examples" / "plugins"

VALID = """\
id: demo
name: Demo checks
version: 1.2.0
checks:
  - id: first
    entry: checks:first
    dimension: plausibility
    summary: The first check.
    defaults:
      step: 1.0
      count: 3
      strict: false
      label: abc
      severity: medium
"""


def _plugin(tmp_path: Path, manifest: str = VALID, *, name: str = "demo", source: bool = True) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    (folder / "plugin.yaml").write_text(manifest)
    if source:
        (folder / "checks.py").write_text("def first(table, params, context):\n    return []\n")
    return folder


def _error(tmp_path: Path, manifest: str, **kwargs) -> str:
    with pytest.raises(ManifestError) as caught:
        load_manifest(_plugin(tmp_path, manifest, **kwargs))
    return str(caught.value)


def test_valid_manifest_loads(tmp_path):
    plugin = load_manifest(_plugin(tmp_path))
    assert (plugin.id, plugin.name, plugin.version) == ("demo", "Demo checks", "1.2.0")
    assert plugin.path == (tmp_path / "demo").resolve()
    (check,) = plugin.checks
    assert (check.id, check.full_id, check.entry) == ("first", "plugin.demo.first", "checks:first")
    assert (check.dimension, check.summary) == ("plausibility", "The first check.")
    assert check.defaults == {"step": 1.0, "count": 3, "strict": False, "label": "abc", "severity": "medium"}
    assert plugin.check("first") is check and plugin.check("second") is None


def test_the_example_plugin_is_valid():
    plugin = load_manifest(EXAMPLE / "example")
    assert [c.full_id for c in plugin.checks] == ["plugin.example.round_numbers"]
    assert plugin.checks[0].defaults == {"step": 1.0, "max_share": 0.8, "severity": "medium"}


def test_unknown_key(tmp_path):
    assert "unknown key `author`" in _error(tmp_path, VALID + "author: me\n")


def test_unknown_key_in_a_check(tmp_path):
    assert "checks[0] has an unknown key `scope`" in _error(tmp_path, VALID + "    scope: group\n")


@pytest.mark.parametrize("key", ["id", "name", "version", "checks"])
def test_missing_key(tmp_path, key):
    lines = VALID.split("checks:")[0].splitlines()
    kept = [line for line in lines if not line.startswith(f"{key}:")]
    manifest = "\n".join(kept) + "\n" + ("" if key == "checks" else "checks:" + VALID.split("checks:")[1])
    assert f"lacks `{key}`" in _error(tmp_path, manifest)


@pytest.mark.parametrize("key", ["id", "entry", "dimension", "summary", "defaults"])
def test_missing_key_in_a_check(tmp_path, key):
    head, body = VALID.split("checks:\n")
    lines = body.splitlines()
    if key == "defaults":
        lines = lines[:4]
    else:
        lines = [line for line in lines if not line.strip().removeprefix("- ").startswith(f"{key}:")]
        if key == "id":
            lines[0] = "  - " + lines[0].strip()
    assert f"checks[0] lacks `{key}`" in _error(tmp_path, head + "checks:\n" + "\n".join(lines) + "\n")


@pytest.mark.parametrize("bad", ["Demo", "1demo", "de-mo", "d" * 33, "plugin.demo", "''", "7"])
def test_plugin_id_that_does_not_match(tmp_path, bad):
    assert "id must match" in _error(tmp_path, VALID.replace("id: demo", f"id: {bad}"))


@pytest.mark.parametrize("bad", ["First", "a.b", "x" * 33, "true"])
def test_check_id_that_does_not_match(tmp_path, bad):
    assert "checks[0].id must match" in _error(tmp_path, VALID.replace("id: first", f"id: {bad}"))


def test_duplicate_check_id(tmp_path):
    second = VALID.split("checks:\n")[1]
    assert "`first` is listed twice" in _error(tmp_path, VALID + second)


@pytest.mark.parametrize("entry", ["checks", "checks:", ":first", "pkg.checks:first", "checks:first:x", "3"])
def test_entry_that_is_not_module_function(tmp_path, entry):
    manifest = VALID.replace("entry: checks:first", f"entry: '{entry}'")
    assert "entry must be `module:function`" in _error(tmp_path, manifest)


def test_entry_whose_module_file_does_not_exist(tmp_path):
    assert "names `checks.py`, which is not a file of the plugin" in _error(tmp_path, VALID, source=False)


def test_entry_whose_module_is_a_link_out_of_the_folder(tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("def first(table, params, context):\n    return []\n")
    folder = _plugin(tmp_path, source=False)
    (folder / "checks.py").symlink_to(outside)
    with pytest.raises(ManifestError, match="not a file of the plugin"):
        load_manifest(folder)


def test_unknown_dimension(tmp_path):
    manifest = VALID.replace("dimension: plausibility", "dimension: beauty")
    assert "dimension must be one of completeness" in _error(tmp_path, manifest)


@pytest.mark.parametrize(
    "value", ["[1, 2]", "{a: 1}", "null", ".nan", ".inf", "2026-01-01", "123456789012345678901234567890"]
)
def test_default_that_is_not_a_scalar(tmp_path, value):
    manifest = VALID.replace("step: 1.0", f"step: {value}")
    assert "defaults.step must be a number, a boolean or text" in _error(tmp_path, manifest)


def test_default_severity_must_be_a_severity(tmp_path):
    manifest = VALID.replace("severity: medium", "severity: urgent")
    assert "defaults.severity must be one of low, medium, high, critical" in _error(tmp_path, manifest)


def test_defaults_must_be_a_mapping_and_names_identifiers(tmp_path):
    head = VALID.split("    defaults:")[0]
    assert "defaults must be a mapping" in _error(tmp_path, head + "    defaults: [1]\n")
    assert "not an identifier" in _error(tmp_path, head + "    defaults:\n      'a b': 1\n", name="other")


def test_version_and_name_must_be_text(tmp_path):
    assert "version must be text" in _error(tmp_path, VALID.replace("version: 1.2.0", "version: 1.2"))
    assert "name must be text" in _error(tmp_path, VALID.replace("name: Demo checks", "name: ''"), name="b")
    long = VALID.replace("summary: The first check.", "summary: " + "x" * 501)
    assert "summary must be at most 500 characters" in _error(tmp_path, long, name="c")


def test_checks_must_be_a_non_empty_list(tmp_path):
    head = VALID.split("checks:")[0]
    assert "checks must be a list with at least one check" in _error(tmp_path, head + "checks: []\n")
    assert "checks[0] must be a mapping" in _error(tmp_path, head + "checks: [first]\n", name="other")


def test_not_yaml_not_a_mapping_and_no_file(tmp_path):
    assert "is not YAML" in _error(tmp_path, "id: [unclosed\n")
    assert "plugin.yaml must be a mapping" in _error(tmp_path, "- a\n- b\n", name="list")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ManifestError, match="cannot read plugin.yaml"):
        load_manifest(empty)


def test_yaml_is_loaded_safely(tmp_path):
    """A tag that would build a Python object is refused, not executed."""
    manifest = VALID.replace("name: Demo checks", "name: !!python/object/apply:os.getcwd []")
    assert "tags are not allowed" in _error(tmp_path, manifest)


def test_yaml_aliases_merges_and_tags_are_refused_before_anything_is_built(tmp_path):
    """Thirty lines of nested merges of aliases would grow to a billion entries when the
    loader expands them, in the API and the worker themselves. A manifest needs none."""
    levels = ["a0: &a0 {x: 0}"] + [f"a{n}: &a{n} {{<<: [*a{n - 1}, *a{n - 1}]}}" for n in range(1, 40)]
    bomb = "\n".join(levels) + "\n" + VALID
    assert len(bomb) < 4096
    started = time.monotonic()
    assert "line 1: anchors and aliases are not allowed" in _error(tmp_path, bomb)
    assert time.monotonic() - started < 2
    # The same through the registry: listed as an error, the other plugin loads.
    _plugin(tmp_path, name="good", manifest=VALID.replace("id: demo", "id: good"))
    registry = Registry.load(tmp_path)
    assert list(registry.plugins) == ["good"]
    assert [e.dir for e in registry.errors] == ["demo"]
    for extra, message in [
        ("x: &one 1\n", "anchors and aliases are not allowed"),
        ("base: {a: 1}\nmore:\n  <<: {b: 2}\n", "line 17: merge keys are not allowed"),
        ("x: !!str 5\n", "tags are not allowed"),
        ("x: !custom {a: 1}\n", "tags are not allowed"),
        ("x: !!timestamp 2026-02-30\n", "tags are not allowed"),
    ]:
        with pytest.raises(ManifestError) as caught:
            parse_manifest((VALID + extra).encode(), tmp_path / "demo")
        assert message in str(caught.value), extra
    # A quoted "<<" is a key like any other (and then an unknown one).
    with pytest.raises(ManifestError, match="unknown key `<<`"):
        parse_manifest((VALID + '"<<": 1\n').encode(), tmp_path / "demo")


@pytest.mark.parametrize("value", ["2026-02-30", "2026-13-01 00:00:00", "2026-01-01T25:00:00Z"])
def test_a_date_that_does_not_exist_is_a_manifest_error_not_a_crash(tmp_path, value):
    """YAML reads such a plain value as a date and `datetime` refuses it with a ValueError,
    which used to escape the loader and stop the API from starting."""
    manifest = VALID.replace("version: 1.2.0", f"version: {value}")
    assert "holds a value YAML cannot read" in _error(tmp_path, manifest)
    registry = Registry.load(tmp_path)
    assert registry.plugins == {} and "cannot read" in registry.errors[0].error


def test_manifest_larger_than_64_kib(tmp_path):
    padding = "# " + "x" * 100 + "\n"
    manifest = VALID + padding * (MAX_MANIFEST_BYTES // len(padding) + 1)
    assert "larger than 64 KiB" in _error(tmp_path, manifest)


def test_registry_lists_failures_and_loads_the_rest(tmp_path):
    _plugin(tmp_path, name="a_good")
    _plugin(tmp_path, VALID + "author: me\n", name="b_bad")
    _plugin(tmp_path, name="c_same_id")
    _plugin(tmp_path, VALID.replace("id: demo", "id: other"), name="d_other")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "a_file.txt").write_text("not a plugin")
    registry = Registry.load(tmp_path)
    assert list(registry.plugins) == ["demo", "other"]
    assert registry.plugins["demo"].path.name == "a_good"
    assert [(e.dir, e.error) for e in registry.errors] == [
        ("b_bad", "plugin.yaml has an unknown key `author`"),
        ("c_same_id", "id `demo` is already taken by the plugin in `a_good`"),
    ]
    plugin, check = registry.find("plugin.other.first")
    assert (plugin.id, check.id) == ("other", "first")
    for missing in ("plugin.other.second", "plugin.gone.first", "plugin.other", "tby.spikes", "plugin."):
        assert registry.find(missing) is None
    assert registry.catalogue()[0] == {
        "id": "plugin.demo.first",
        "scope": "series",
        "defaults": {"step": 1.0, "count": 3, "strict": False, "label": "abc", "severity": "medium"},
        "auto": {},
        "origin": "plugin",
        "dimension": "plausibility",
        "summary": "The first check.",
        "plugin": {"id": "demo", "name": "Demo checks", "version": "1.2.0"},
    }


def test_registry_without_a_directory_and_with_a_missing_one(tmp_path):
    empty = Registry.load(None)
    assert (empty.directory, empty.plugins, empty.errors, empty.catalogue()) == (None, {}, (), [])
    missing = Registry.load(tmp_path / "nowhere")
    assert missing.plugins == {} and missing.errors[0].dir == "."
    assert "cannot read the plugin directory" in missing.errors[0].error


def test_params_must_be_keys_of_the_defaults_with_their_type(tmp_path):
    (check,) = load_manifest(_plugin(tmp_path)).checks
    good = {"step": 2, "count": 4.5, "strict": True, "label": "x", "severity": "critical"}
    assert validate_params(check, good) == good
    assert validate_params(check, None) == {} and validate_params(check, {}) == {}
    assert merged_params(check, {"step": 0.5}) == check.defaults | {"step": 0.5}
    for params, message in [
        ({"other": 1}, "has no parameter `other`"),
        ({"step": "1"}, "`step` must be a finite number"),
        ({"step": True}, "`step` must be a finite number"),  # a boolean is not a number
        ({"step": None}, "`step` must be a finite number"),
        ({"step": float("nan")}, "`step` must be a finite number"),
        ({"step": float("inf")}, "`step` must be a finite number"),
        ({"step": [1]}, "`step` must be a finite number"),
        ({"count": 2**70}, "`count` must be a finite number"),
        ({"strict": 1}, "`strict` must be a boolean"),
        ({"strict": "yes"}, "`strict` must be a boolean"),
        ({"label": 3}, "`label` must be text"),
        ({"label": "x" * 257}, "`label` must be at most 256 characters"),
        ({"severity": "urgent"}, "`severity` must be one of low, medium, high, critical"),
        ({"severity": 2}, "`severity` must be text"),
        ([("step", 1)], "parameters must be an object"),
    ]:
        with pytest.raises(ParamError) as caught:
            validate_params(check, params)
        assert message in str(caught.value), params


def test_plugin_ids_are_told_from_built_in_ones():
    checks = [
        {"id": "tby.spikes", "enabled": True, "params": {}},
        {"id": "plugin.demo.first", "enabled": True, "params": {"step": 2}},
        {"id": "plugin.demo.second", "enabled": False, "params": {}},
    ]
    assert plugins.is_plugin_id("plugin.demo.first") and not plugins.is_plugin_id("tby.spikes")
    assert not plugins.is_plugin_id(None)
    assert plugins.builtin_only(checks) == [checks[0]]
    assert plugins.builtin_only(None) is None
    assert plugins.enabled_plugin_checks(checks) == [checks[1]]
    assert plugins.enabled_plugin_checks(None) == []


def test_queue_names_of_the_settings_match_the_jobs():
    """`settings.QUEUES` repeats `jobs.names.QUEUES` to avoid an import cycle."""
    assert QUEUES == names.QUEUES


SUITE_CHECKS = [
    {"id": "tby.spikes", "enabled": True, "params": {"threshold": 6}},
    {"id": "tby.flatline", "enabled": False, "params": {}},
    {"id": "tby.redundant_disagreement", "enabled": True, "params": {}},
    {"id": "plugin.demo.first", "enabled": True, "params": {"step": 2}},
    {"id": "plugin.demo.off", "enabled": False, "params": {}},
]


def test_the_core_gets_built_in_configs_and_the_host_the_plugin_ones():
    assert dataset_runs.run_configs(SUITE_CHECKS) == [
        {"id": "tby.spikes", "params": {"threshold": 6}},
        {"id": "tby.redundant_disagreement", "params": None},
    ]
    assert dataset_runs.plugin_configs(SUITE_CHECKS) == [{"id": "plugin.demo.first", "params": {"step": 2}}]
    assert dataset_runs.run_configs(None) is None and dataset_runs.plugin_configs(None) == []
    # A suite of plugin checks only runs no built-in check, not the default set.
    assert dataset_runs.run_configs(SUITE_CHECKS[3:]) == []


def test_queue_is_plugins_only_for_an_enabled_plugin_check():
    assert runs_service.queue_for(SUITE_CHECKS) == names.PLUGINS_QUEUE == "plugins"
    assert runs_service.queue_for(SUITE_CHECKS[:3]) == names.RUNS_QUEUE
    assert runs_service.queue_for([SUITE_CHECKS[0], SUITE_CHECKS[4]]) == names.RUNS_QUEUE  # switched off
    assert runs_service.queue_for(None) == names.RUNS_QUEUE


def test_rescoring_leaves_plugin_checks_out():
    configs, left_out = rescoring.single_series_configs(SUITE_CHECKS, dataset_run=True)
    assert configs == [{"id": "tby.spikes", "params": {"threshold": 6}}]
    assert left_out == ["plugin.demo.first", "tby.redundant_disagreement"]


def test_threshold_suggestions_do_not_count_plugin_checks():
    series_id = uuid.uuid4()
    at = datetime(2026, 1, 1, tzinfo=UTC)
    signals = [
        suggestions.Signal(series_id, check, "false_positive", at)
        for check in ("tby.spikes", "plugin.demo.first", "plugin.demo.first", "plugin.demo.first")
    ]
    assert list(suggestions.tally(signals)) == [(series_id, "tby.spikes")]


def test_suite_validation_of_plugin_checks(tmp_path):
    _plugin(tmp_path)
    registry = Registry.load(tmp_path)
    builtin = {"id": "tby.spikes", "enabled": True, "params": {}}
    stored = suites_service.validate_checks(
        [builtin, {"id": "plugin.demo.first", "params": {"step": 2, "severity": "high"}}], registry
    )
    assert stored[1] == {
        "id": "plugin.demo.first",
        "enabled": True,
        "params": {"step": 2, "severity": "high"},
    }
    known = suites_service.catalogue(registry)
    assert known["tby.spikes"]["origin"] == "builtin" and known["plugin.demo.first"]["origin"] == "plugin"
    assert "plugin.demo.first" not in suites_service.catalogue()
    assert all(not c["id"].startswith("plugin.") for c in suites_service.default_checks())
    for check, message in [
        ({"id": "plugin.demo.first", "params": {"other": 1}}, "has no parameter `other`"),
        ({"id": "plugin.demo.first", "params": {"step": "2"}}, "`step` must be a finite number"),
        ({"id": "plugin.demo.first", "params": {"step": True}}, "`step` must be a finite number"),
        ({"id": "plugin.demo.first", "params": {"severity": "urgent"}}, "`severity` must be one of"),
        ({"id": "plugin.demo.second"}, "plugin check `plugin.demo.second` is not installed"),
        ({"id": "plugin.gone.first"}, "plugin check `plugin.gone.first` is not installed"),
    ]:
        with pytest.raises(suites_service.SuiteError) as caught:
            suites_service.validate_checks([builtin, check], registry)
        assert caught.value.field == "checks" and message in caught.value.message, check
    # Without the plugin directory the same id is not installed.
    with pytest.raises(suites_service.SuiteError, match="is not installed"):
        suites_service.validate_checks([builtin, {"id": "plugin.demo.first"}])


@pytest.mark.parametrize(
    "text",
    [
        b"id: a\nid: b\nname: n\nversion: 1\nchecks: []\n",
        b"id: a\nname: n\nversion: 1\nchecks:\n  - id: c\n    defaults: {severity: high, severity: low}\n",
    ],
)
def test_a_key_given_twice_is_refused_at_any_depth(text: bytes, tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="is given twice"):
        parse_manifest(text, tmp_path)
