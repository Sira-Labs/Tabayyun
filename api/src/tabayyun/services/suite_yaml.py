"""The YAML form of a suite (spec 047): a second notation for the suite the JSON API stores.

`parse` reads a document into the JSON form (`checks` as `[{id, enabled, params, rules}]`),
checking only what YAML makes loose: the guard, the keys, and that every value is of a type
JSON has. From there the suite takes the path of the JSON API (`suites.validate_checks` and
the other validators), so there is one validation and one storage form. `export` writes a
stored suite; what it writes, `parse` reads back to the same suite.

Places in error messages are those of the YAML document: `checks[1].for_each[0].where.unit`.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from tabayyun.yamlguard import YamlGuardError, plain_yaml

MAX_BYTES = 256 * 1024
# What a suite's name, dataset, schedule and switch can take of a document, escapes included:
# the checks get the rest (`checks_fit`), so every suite the API stores can be read back.
HEAD_BYTES = 8 * 1024
MAX_TEXT = 10_000
MAX_CHECK_ID = 128
TOP_KEYS = ("suite", "dataset", "schedule", "enabled", "checks")
CHECK_KEYS = ("check", "enabled", "params", "for_each")
I64 = 2**63
QUOTE_HINT = "quote it if YAML reads it as a number, a date or yes/no"
# Plain scalars PyYAML (YAML 1.1) writes unquoted but a YAML 1.2 reader takes for a number,
# a boolean or null. They are written quoted, so that the file means the same everywhere.
_AMBIGUOUS = re.compile(
    r"""^(?:
        [-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?   # 1e3, 12, 1.5, .5
      | 0[xX][0-9a-fA-F]+ | 0o[0-7]+                                # other bases
      | [-+]?\.(?:inf|Inf|INF) | \.(?:nan|NaN|NAN)
      | ~ | null | Null | NULL | true | True | TRUE | false | False | FALSE
    )$""",
    re.VERBOSE,
)
_CHECK_PLACE = re.compile(r"^(checks\[\d+\])\.(rules|id)\b")


class SuiteYamlError(ValueError):
    """A document that is not a suite. `place` is where in the document (None for text that
    is not YAML or breaks the guard, whose message carries a line)."""

    def __init__(self, place: str | None, message: str) -> None:
        place = place or None
        super().__init__(message if place is None else f"{place}: {message}")
        self.place = place
        self.message = message


@dataclass(frozen=True)
class SuiteDocument:
    """A parsed document in the JSON API's terms. `dataset` is the dataset's name, None when
    the document has no `dataset` key."""

    name: str
    dataset: str | None
    schedule: str | None
    enabled: bool
    checks: list[dict[str, Any]]


def yaml_place(place: str) -> str:
    """A place of the JSON form in the YAML document's words: `checks[1].rules[0]` is
    `checks[1].for_each[0]`, a check's `id` its `check`, `name` is `suite` and `dataset_id`
    is `dataset`."""
    if place == "name":
        return "suite"
    if place == "dataset_id":
        return "dataset"
    return _CHECK_PLACE.sub(
        lambda m: f"{m.group(1)}.{'for_each' if m.group(2) == 'rules' else 'check'}", place
    )


def _unstorable(text: str) -> str | None:
    """What keeps a text out of the database, if anything: a NUL character, or half a
    surrogate pair (a quoted `"\\uD800"` gives one), which is not Unicode text."""
    if "\x00" in text:
        return "a NUL character"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "half a surrogate pair"
    return None


def _plain(value: object, place: str) -> None:
    """Refuse a value JSON has no type for, anywhere under `value`: a date (YAML builds one
    from an unquoted `2026-01-01`), a number that is not finite or beyond 64 bits, a key that
    is not text, text the database cannot store (`_unstorable`)."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        problem = _unstorable(value)
        if problem is not None:
            raise SuiteYamlError(place, f"must not contain {problem}")
        if len(value) > MAX_TEXT:
            raise SuiteYamlError(place, f"must be at most {MAX_TEXT} characters")
        return
    if isinstance(value, int):
        if abs(value) >= I64:
            raise SuiteYamlError(place, "must be a number within 64 bits")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SuiteYamlError(place, "must be a finite number")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _plain(item, f"{place}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise SuiteYamlError(place, f"has a key that is not text: `{str(key)[:40]}` ({QUOTE_HINT})")
            if _unstorable(key) is not None:
                raise SuiteYamlError(place, f"has a key with {_unstorable(key)}")
            _plain(item, f"{place}.{key[:64]}" if place else key[:64])
        return
    raise SuiteYamlError(place, f"must be text, a number, a boolean, a list or a mapping ({QUOTE_HINT})")


def _keys(raw: object, allowed: Sequence[str], place: str) -> dict[str, Any]:
    """`raw` as a mapping whose keys are all among `allowed`."""
    if not isinstance(raw, dict):
        raise SuiteYamlError(
            place or None, "must be a mapping" if place else "the document must be a mapping"
        )
    for key in raw:
        if key not in allowed:
            where = f"{place}.{str(key)[:64]}" if place else str(key)[:64]
            raise SuiteYamlError(where, f"unknown key (allowed: {', '.join(allowed)})")
    return raw


def _text(value: object, place: str) -> str:
    if not isinstance(value, str):
        raise SuiteYamlError(place, f"must be text ({QUOTE_HINT})")
    return value


def _flag(value: object, place: str) -> bool:
    if not isinstance(value, bool):
        raise SuiteYamlError(place, "must be true or false")
    return value


def _check(raw: object, index: int) -> dict[str, Any]:
    place = f"checks[{index}]"
    data = _keys(raw, CHECK_KEYS, place)
    if "check" not in data:
        raise SuiteYamlError(place, "needs `check`, the check's id")
    check_id = _text(data["check"], f"{place}.check")
    if not 1 <= len(check_id) <= MAX_CHECK_ID:
        raise SuiteYamlError(f"{place}.check", f"must be 1 to {MAX_CHECK_ID} characters")
    params = data.get("params")
    if params is not None and not isinstance(params, dict):
        raise SuiteYamlError(f"{place}.params", "must be a mapping of the check's parameters")
    out: dict[str, Any] = {
        "id": check_id,
        "enabled": True if data.get("enabled") is None else _flag(data["enabled"], f"{place}.enabled"),
        "params": dict(params or {}),
    }
    if data.get("for_each") is not None:
        # The rules' own shape is checked with the JSON API's rules (`suite_rules.normalise`).
        out["rules"] = data["for_each"]
    return out


def parse(text: str) -> SuiteDocument:
    """Read a suite document: the guard, then `safe_load`, then the mapping to the JSON form.

    Raises:
        SuiteYamlError: text over 256 KiB, text that is not YAML or breaks the guard (with
            the line), or a document that is not a suite (with the place).
    """
    raw_bytes = text.encode("utf-8", errors="surrogatepass")
    if len(raw_bytes) > MAX_BYTES:
        raise SuiteYamlError(None, f"the YAML is larger than {MAX_BYTES // 1024} KiB")
    try:
        plain_yaml(text)
        raw = yaml.safe_load(text)
        _plain(raw, "")
    except SuiteYamlError:
        raise
    except YamlGuardError as exc:
        raise SuiteYamlError(None, str(exc)) from exc
    except yaml.YAMLError as exc:
        raise SuiteYamlError(None, f"not YAML: {_yaml_problem(exc)}") from exc
    except RecursionError as exc:
        raise SuiteYamlError(None, "the YAML is nested too deeply") from exc
    except ValueError as exc:
        # A plain scalar that looks like a date but names none (`2026-02-30`): the loader
        # builds dates itself and lets `datetime`'s error through.
        raise SuiteYamlError(None, f"holds a value YAML cannot read: {exc}") from exc
    data = _keys(raw, TOP_KEYS, "")
    for key in ("suite", "checks"):
        if data.get(key) is None:
            raise SuiteYamlError(key, "is required")
    checks = data["checks"]
    if not isinstance(checks, list):
        raise SuiteYamlError("checks", "must be a list of checks")
    return SuiteDocument(
        name=_text(data["suite"], "suite"),
        dataset=None if data.get("dataset") is None else _text(data["dataset"], "dataset"),
        schedule=None if data.get("schedule") is None else _text(data["schedule"], "schedule"),
        enabled=True if data.get("enabled") is None else _flag(data["enabled"], "enabled"),
        checks=[_check(item, index) for index, item in enumerate(checks)],
    )


def _yaml_problem(exc: yaml.YAMLError) -> str:
    """One line for a YAML error: what is wrong and the line, without the excerpt of the text."""
    problem = getattr(exc, "problem", None) or "parse error"
    mark = getattr(exc, "problem_mark", None)
    return f"line {mark.line + 1}: {problem}" if mark is not None else str(problem)


class _Dumper(yaml.SafeDumper):
    """`SafeDumper` that never writes anchors and aliases (the guard refuses them on the way
    back in) and quotes text a YAML 1.2 reader would take for a number, a boolean or null."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = '"' if _AMBIGUOUS.match(data) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _represent_str)


def _sorted(value: Any) -> Any:
    """Mappings with their keys in alphabetical order, at any depth: the database does not
    keep the order parameters were given in, so the export fixes one."""
    if isinstance(value, Mapping):
        return {key: _sorted(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_sorted(item) for item in value]
    return value


def _one_or_list(values: Any) -> Any:
    return values[0] if isinstance(values, list) and len(values) == 1 else values


def _rule(rule: Mapping[str, Any]) -> dict[str, Any]:
    stored = rule.get("where") or {}
    where: dict[str, Any] = {}
    if "name" in stored:
        where["name"] = stored["name"]
    for key in ("unit", "kind", "asset_type"):
        if key in stored:
            where[key] = _one_or_list(stored[key])
    if "metadata" in stored:
        where["metadata"] = _sorted(stored["metadata"])
    if rule.get("skip"):
        return {"where": where, "skip": True}
    return {"where": where, "params": _sorted(rule.get("params") or {})}


def document(
    *,
    name: str,
    dataset: str | None,
    schedule: str | None,
    enabled: bool,
    checks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """A stored suite as the mapping `export` writes: keys in the order of the spec's example,
    checks in stored order, defaults left out (`enabled: true`, empty `params`, no
    `for_each`, no `schedule`), no `dataset` key for a suite whose dataset was deleted."""
    out: dict[str, Any] = {"suite": name}
    if dataset is not None:
        out["dataset"] = dataset
    if schedule is not None:
        out["schedule"] = schedule
    if not enabled:
        out["enabled"] = False
    listed = []
    for check in checks:
        item: dict[str, Any] = {"check": check["id"]}
        if not check.get("enabled", True):
            item["enabled"] = False
        if check.get("params"):
            item["params"] = _sorted(check["params"])
        if check.get("rules"):
            item["for_each"] = [_rule(rule) for rule in check["rules"]]
        listed.append(item)
    out["checks"] = listed
    return out


def export(
    *,
    name: str,
    dataset: str | None,
    schedule: str | None,
    enabled: bool,
    checks: Sequence[Mapping[str, Any]],
) -> str:
    """The suite as YAML text (see `document`). The text passes the guard and `parse` reads it
    back to the same name, dataset, schedule, switch and checks."""
    doc = document(name=name, dataset=dataset, schedule=schedule, enabled=enabled, checks=checks)
    text: str = yaml.dump(
        doc,
        Dumper=_Dumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=10_000,
    )
    return text


def checks_fit(checks: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the checks leave room for the rest of the suite in a document of `MAX_BYTES`.

    The JSON API asks this before it stores a suite, so the YAML form of a stored suite is
    never one `parse` refuses for its size.
    """
    text = export(name="s", dataset=None, schedule=None, enabled=True, checks=checks)
    return len(text.encode("utf-8", errors="surrogatepass")) <= MAX_BYTES - HEAD_BYTES
