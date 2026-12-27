"""Rules per series of a suite's checks (spec 047): their shape, matching and resolution.

A check of a suite may carry `rules`, a list of `{where, params}` or `{where, skip: true}`.
For each series the first rule whose `where` matches decides: its `params` are laid over the
check's, or the check does not run on that series. A series no rule matches gets the
check's `params`.

A check of a run may also carry `templates` (spec 089, ADR-0036): the thresholds of the
asset types of the run's series, by asset type id, as `{name, version, params}`. They lie
under the check's own `params`: per parameter the matching rule decides, else the check,
else the series' asset type, else the core. A `null` sets nothing on any level.

Everything here is pure: no database, no core. `suites.validate_checks` calls `normalise`
and then validates each rule's merged parameters; the dataset-run executor and the
re-scoring call `decide` and `resolve`; `explain` names the source of every parameter.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

MAX_RULES = 50
MAX_GLOB = 200
MAX_VALUES = 20
MAX_UNIT = 64
MAX_METADATA_KEYS = 20
MAX_METADATA_KEY = 128
MAX_METADATA_TEXT = 256
MAX_PARAM_DEPTH = 8
# An asset type's name (`db.models.ASSET_TYPE_NAME_MAX`); a test keeps the two equal.
MAX_ASSET_TYPE = 100
# The kinds a series can have (`db.models.SERIES_KINDS`); a test keeps the two equal.
KINDS = ("measurement", "counter", "setpoint", "status")
RULE_KEYS = ("where", "params", "skip")
WHERE_KEYS = ("name", "unit", "kind", "metadata", "asset_type")
# Where a parameter's value comes from (`explain`), from the strongest source to the weakest.
RULE, OVERRIDE, TEMPLATE, METADATA, BASELINE, DEFAULT = (
    "rule",
    "override",
    "template",
    "metadata",
    "baseline",
    "default",
)
SOURCES = (RULE, OVERRIDE, TEMPLATE, METADATA, BASELINE, DEFAULT)
I64 = 2**63

Scalar = bool | int | float | str


class RuleError(ValueError):
    """A rule the request must change. `place` is where, relative to the check
    (`rules[0].where.unit`); `message` says what is wrong there."""

    def __init__(self, place: str, message: str) -> None:
        super().__init__(f"{place}: {message}")
        self.place = place
        self.message = message


@dataclass(frozen=True)
class SeriesFacts:
    """What rules can ask about a series, as it is stored."""

    id: str
    name: str
    external_id: str
    unit: str | None = None
    kind: str = "measurement"
    metadata: Mapping[str, Any] = field(default_factory=dict)
    # The asset type the series is of (spec 089): its id and its name, None without one.
    asset_type_id: str | None = None
    asset_type: str | None = None


@dataclass(frozen=True)
class Decision:
    """How one check runs on one series: the index of the rule that decided (None: no rule
    matched), the parameters to use (None: the check does not run on the series), and the
    names of those the series' asset type decided (spec 089)."""

    rule: int | None
    params: dict[str, Any] | None
    templated: tuple[str, ...] = ()

    @property
    def skipped(self) -> bool:
        """Whether a rule keeps the check from running on the series."""
        return self.params is None


# Shape


def _text(value: object, place: str, limit: int) -> str:
    """A non-empty string without a NUL character, of at most `limit` characters. YAML reads
    unquoted `on`, `yes`, `no`, `off`, numbers and dates as something else, so the message
    for a value that is not text says to quote."""
    if not isinstance(value, str):
        raise RuleError(
            place, "must be text (in YAML, quote a value that reads as a number, a date or yes/no)"
        )
    if not value:
        raise RuleError(place, "must not be empty")
    if len(value) > limit:
        raise RuleError(place, f"must be at most {limit} characters")
    if "\x00" in value:
        raise RuleError(place, "must not contain a NUL character")
    return value


def _one_or_many(value: object, place: str, limit: int, allowed: Sequence[str] | None = None) -> list[str]:
    """`unit`, `kind` and `asset_type`: one value or a list of at most 20, stored as a list
    without repeats."""
    if isinstance(value, list):
        if not value:
            raise RuleError(place, "must name at least one value")
        if len(value) > MAX_VALUES:
            raise RuleError(place, f"must name at most {MAX_VALUES} values")
        items = [(item, f"{place}[{i}]") for i, item in enumerate(value)]
    else:
        items = [(value, place)]
    out: list[str] = []
    for item, where in items:
        text = _text(item, where, limit)
        if allowed is not None and text not in allowed:
            raise RuleError(where, f"must be one of {', '.join(allowed)}")
        if text not in out:
            out.append(text)
    return out


def _scalar(value: object, place: str) -> Scalar:
    """A metadata value to compare with: text, a boolean or a finite number."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if abs(value) >= I64:
            raise RuleError(place, "must be a number within 64 bits")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RuleError(place, "must be a finite number")
        return value
    if isinstance(value, str):
        if len(value) > MAX_METADATA_TEXT:
            raise RuleError(place, f"must be at most {MAX_METADATA_TEXT} characters")
        if "\x00" in value:
            raise RuleError(place, "must not contain a NUL character")
        return value
    raise RuleError(place, "must be text, a number or a boolean")


def _storable(value: object, place: str, depth: int = 0) -> None:
    """Refuse, anywhere in a parameter's value, what the core's JSON reader or the database
    cannot take: a number that is not finite or beyond 64 bits, text with a NUL character,
    nesting deeper than 8 levels. Whether the value suits the parameter is the check's part."""
    if isinstance(value, float) and not math.isfinite(value):
        raise RuleError(place, "must be a finite number")
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= I64:
        raise RuleError(place, "must be a number within 64 bits")
    if isinstance(value, str) and "\x00" in value:
        raise RuleError(place, "must not contain a NUL character")
    if isinstance(value, list | dict):
        if depth >= MAX_PARAM_DEPTH:
            raise RuleError(place, f"must not be nested deeper than {MAX_PARAM_DEPTH} levels")
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for key, item in items:
            if isinstance(value, dict) and (not isinstance(key, str) or "\x00" in key):
                raise RuleError(place, "has a key that is not text")
            _storable(item, place, depth + 1)


def _mapping(value: object, place: str, allowed: Sequence[str] | None = None) -> dict[str, Any]:
    """`value` as an object with text keys, all of them among `allowed` when that is given."""
    if not isinstance(value, dict):
        raise RuleError(place, "must be an object")
    for key in value:
        if not isinstance(key, str):
            raise RuleError(place, f"has a key that is not text: {str(key)[:40]!r}")
        if allowed is not None and key not in allowed:
            raise RuleError(f"{place}.{key[:64]}", f"unknown key (allowed: {', '.join(allowed)})")
    return value


def storable_params(raw: object, place: str) -> dict[str, Any]:
    """`raw` as a mapping of parameters by name with values the core's JSON reader and the
    database can take (spec 089 validates an asset type's thresholds with it). Whether the
    check has the parameters and accepts the values is the caller's part.

    Raises:
        RuleError: what is wrong, with its place.
    """
    params = _mapping(raw, place)
    for name, value in params.items():
        _storable(value, f"{place}.{name[:64]}")
    return dict(params)


def _where(raw: object, place: str) -> dict[str, Any]:
    data = _mapping(raw, place, WHERE_KEYS)
    if not data:
        raise RuleError(place, f"needs at least one of {', '.join(WHERE_KEYS)}")
    out: dict[str, Any] = {}
    if "name" in data:
        out["name"] = _text(data["name"], f"{place}.name", MAX_GLOB)
    if "unit" in data:
        out["unit"] = _one_or_many(data["unit"], f"{place}.unit", MAX_UNIT)
    if "kind" in data:
        out["kind"] = _one_or_many(data["kind"], f"{place}.kind", 32, KINDS)
    if "metadata" in data:
        conditions = _mapping(data["metadata"], f"{place}.metadata")
        if not conditions:
            raise RuleError(f"{place}.metadata", "needs at least one key")
        if len(conditions) > MAX_METADATA_KEYS:
            raise RuleError(f"{place}.metadata", f"must name at most {MAX_METADATA_KEYS} keys")
        metadata: dict[str, Scalar] = {}
        for key, value in conditions.items():
            if not key or len(key) > MAX_METADATA_KEY or "\x00" in key:
                raise RuleError(
                    f"{place}.metadata",
                    f"keys must be 1 to {MAX_METADATA_KEY} characters without a NUL character",
                )
            metadata[key] = _scalar(value, f"{place}.metadata.{key}")
        out["metadata"] = metadata
    if "asset_type" in data:
        out["asset_type"] = _one_or_many(data["asset_type"], f"{place}.asset_type", MAX_ASSET_TYPE)
    return out


def normalise(raw: object, place: str = "rules") -> list[dict[str, Any]]:
    """A check's rules as they are stored: `[{where, params}]` or `[{where, skip: true}]`,
    `unit`, `kind` and `asset_type` always as lists. Checks the shape only; whether the parameters are
    ones the check has and accepts is the caller's part.

    Raises:
        RuleError: the first rule that is wrong, with its place.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RuleError(place, "must be a list of rules")
    if len(raw) > MAX_RULES:
        raise RuleError(place, f"must hold at most {MAX_RULES} rules")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        here = f"{place}[{index}]"
        data = _mapping(item, here, RULE_KEYS)
        if "where" not in data:
            raise RuleError(here, "needs `where`")
        where = _where(data["where"], f"{here}.where")
        has_params, has_skip = data.get("params") is not None, data.get("skip") is not None
        if has_params == has_skip:
            raise RuleError(here, "needs exactly one of `params` and `skip: true`")
        if has_skip:
            if data["skip"] is not True:
                raise RuleError(f"{here}.skip", "must be `true` (leave it out otherwise)")
            out.append({"where": where, "skip": True})
            continue
        params = _mapping(data["params"], f"{here}.params")
        if not params:
            raise RuleError(f"{here}.params", "must name at least one parameter")
        for name, value in params.items():
            _storable(value, f"{here}.params.{name[:64]}")
        out.append({"where": where, "params": dict(params)})
    return out


# Matching


def glob_match(pattern: str, text: str) -> bool:
    """Whether `text` matches the glob `pattern`, case-sensitively and as a whole.

    `*` stands for any run of characters (also none), `?` for exactly one; every other
    character stands for itself, `[`, `]` and `\\` included (there are no character classes
    and no escapes, so a tag name like `FIC[101]` can be written as it is). The pattern is
    never turned into a regular expression: a pattern without `?` is matched by searching
    for its literal pieces in order, any other by `_glob_walk`, in at most
    `len(pattern) * len(text)` steps.
    """
    if "?" in pattern:
        return _glob_walk(pattern, text)
    pieces = pattern.split("*")
    if len(pieces) == 1:
        return pattern == text
    first, last = pieces[0], pieces[-1]
    if len(text) < len(first) + len(last) or not text.startswith(first) or not text.endswith(last):
        return False
    # The pieces between the first and the last `*`, each at its earliest place after the
    # one before it and before the last piece.
    at, end = len(first), len(text) - len(last)
    for piece in pieces[1:-1]:
        found = text.find(piece, at, end)
        if found < 0:
            return False
        at = found + len(piece)
    return True


def _glob_walk(pattern: str, text: str) -> bool:
    """`glob_match` for any pattern, one character at a time: on a mismatch the last `*`
    takes one character more."""
    p = t = 0
    star = -1
    resume = 0
    while t < len(text):
        if p < len(pattern) and pattern[p] == "*":
            star, resume = p, t
            p += 1
        elif p < len(pattern) and pattern[p] in ("?", text[t]):
            p += 1
            t += 1
        elif star >= 0:
            resume += 1
            p, t = star + 1, resume
        else:
            return False
    return all(c == "*" for c in pattern[p:])


def _equal(wanted: Scalar, stored: object) -> bool:
    """Equality of a metadata condition: a boolean equals a boolean only, numbers compare by
    value (1 equals 1.0), text equals the same text."""
    if isinstance(wanted, bool) or isinstance(stored, bool):
        return isinstance(wanted, bool) and isinstance(stored, bool) and wanted == stored
    if isinstance(wanted, int | float):
        return isinstance(stored, int | float) and wanted == stored
    return isinstance(stored, str) and wanted == stored


def matches(where: Mapping[str, Any], series: SeriesFacts) -> bool:
    """Whether every condition of a stored `where` holds for the series. A glob matches the
    name or the external id; a series without a unit matches no `unit`; a `metadata`
    condition on a key the series lacks does not match; `asset_type` names the series' asset
    type whatever the case, and a series without one matches none (spec 089)."""
    asset_type = where.get("asset_type")
    if asset_type is not None:
        mine = None if series.asset_type is None else series.asset_type.lower()
        if mine is None or all(mine != wanted.lower() for wanted in asset_type):
            return False
    unit = where.get("unit")
    if unit is not None and series.unit not in unit:
        return False
    kind = where.get("kind")
    if kind is not None and series.kind not in kind:
        return False
    for key, wanted in (where.get("metadata") or {}).items():
        if key not in series.metadata or not _equal(wanted, series.metadata[key]):
            return False
    name = where.get("name")
    return name is None or glob_match(name, series.name) or glob_match(name, series.external_id)


# Resolution


def has_rules(checks: Iterable[Mapping[str, Any]] | None) -> bool:
    """Whether an enabled check of a run's or suite's stored checks carries a rule, or the
    thresholds of an asset type (spec 089): whether the checks must be resolved per series.
    A disabled check's rules are kept and not applied."""
    return any((c.get("rules") or c.get("templates")) and c.get("enabled", True) for c in checks or [])


def _template(check: Mapping[str, Any], series: SeriesFacts) -> Mapping[str, Any]:
    """The thresholds the series' asset type has for the check, from the check's `templates`."""
    if series.asset_type_id is None:
        return {}
    entry = (check.get("templates") or {}).get(series.asset_type_id) or {}
    return entry.get("params") or {}


def _lay(*levels: Mapping[str, Any]) -> dict[str, Any]:
    """The levels laid over each other, the weakest first. A `null` sets nothing: it stays
    only where no level below has a value (the core then decides, as it does without it)."""
    out: dict[str, Any] = {}
    for level in levels:
        for name, value in level.items():
            if value is None and out.get(name) is not None:
                continue
            out[name] = value
    return out


def decide(check: Mapping[str, Any], series: SeriesFacts) -> Decision:
    """How a stored check runs on the series (ADR-0036). The first rule that matches decides
    whether it runs; per parameter the rule's value applies, else the check's own, else the
    one of the series' asset type. What none of them sets is left to the core."""
    own = check.get("params") or {}
    ruled: Mapping[str, Any] = {}
    index: int | None = None
    for at, rule in enumerate(check.get("rules") or []):
        if matches(rule.get("where") or {}, series):
            if rule.get("skip"):
                return Decision(rule=at, params=None)
            index, ruled = at, rule.get("params") or {}
            break
    template = _template(check, series)
    params = _lay(template, own, ruled)
    templated = tuple(
        name
        for name, value in template.items()
        if value is not None and own.get(name) is None and ruled.get(name) is None
    )
    return Decision(rule=index, params=params, templated=templated)


@dataclass(frozen=True)
class Explained:
    """One parameter of a check on one series: the value that applies and where it comes
    from (`SOURCES`). `rule` is the index of the rule for the source `rule`; `asset_type` is
    `{id, name}` for the source `template`; `note` says how the core decides a value at run
    time (`metadata`, `baseline`)."""

    param: str
    value: Any
    source: str
    note: str | None = None
    rule: int | None = None
    asset_type: dict[str, str] | None = None


def explain(
    check: Mapping[str, Any],
    series: SeriesFacts,
    defaults: Mapping[str, Any],
    auto: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[Decision, list[Explained]]:
    """The check's decision for the series and, for every parameter of `defaults` (the
    check's catalogue entry), the value that applies and its source. `auto` names the
    parameters the core decides at run time when nothing sets them, as `{param: {source,
    note}}`. A check a rule skips has no parameters to explain."""
    decision = decide(check, series)
    if decision.params is None:
        return decision, []
    own = check.get("params") or {}
    rules = check.get("rules") or []
    ruled = {} if decision.rule is None else rules[decision.rule].get("params") or {}
    entry = (check.get("templates") or {}).get(series.asset_type_id or "") or {}
    out: list[Explained] = []
    for param, default in defaults.items():
        decided = (auto or {}).get(param)
        if ruled.get(param) is not None:
            out.append(Explained(param, ruled[param], RULE, rule=decision.rule))
        elif own.get(param) is not None:
            out.append(Explained(param, own[param], OVERRIDE))
        elif param in decision.templated:
            named = {"id": str(series.asset_type_id), "name": str(entry.get("name") or series.asset_type)}
            out.append(Explained(param, decision.params[param], TEMPLATE, asset_type=named))
        elif decided is not None and default is None:
            out.append(Explained(param, None, str(decided["source"]), note=decided.get("note")))
        else:
            out.append(Explained(param, default, DEFAULT))
    return decision, out


@dataclass
class Resolution:
    """The enabled checks of a run resolved for its series.

    `per_series[series_id]` is `[(check_id, params)]`: the checks that run on the series, in
    the suite's order, with the parameters that apply. `counts` is `runs.stats.rules`,
    `templates` is `runs.stats.templates` (spec 089).
    """

    per_series: dict[str, list[tuple[str, dict[str, Any]]]] = field(default_factory=dict)
    counts: list[dict[str, Any]] = field(default_factory=list)
    templates: list[dict[str, Any]] = field(default_factory=list)

    def params_for(self, series_id: str, check_id: str) -> dict[str, Any] | None:
        """The parameters of a check on a series, or None when it does not run there."""
        return next((p for cid, p in self.per_series.get(series_id, []) if cid == check_id), None)


def resolve(checks: Iterable[Mapping[str, Any]] | None, series: Iterable[SeriesFacts]) -> Resolution:
    """Resolve every enabled check for every series.

    `counts` lists, for each rule of each enabled check that has rules, how many of the
    series it decided: `[{check, rule, series, skip}]` with `rule` the rule's index from 0,
    in the order of the checks and their rules. A rule that decided no series is listed with
    0: that is how a mistyped `where` shows.

    `templates` lists, for each asset type of each enabled check's `templates`, on how many
    of the series at least one parameter came from the asset type: `[{asset_type, name,
    version, check, series}]`, in the order of the checks, the asset types by id.
    """
    enabled = [c for c in checks or [] if c.get("enabled", True)]
    out = Resolution()
    decided: dict[tuple[str, int], int] = {}
    templated: dict[tuple[str, str], int] = {}
    for s in series:
        resolved: list[tuple[str, dict[str, Any]]] = []
        for check in enabled:
            decision = decide(check, s)
            if decision.rule is not None:
                key = (str(check["id"]), decision.rule)
                decided[key] = decided.get(key, 0) + 1
            if decision.templated and s.asset_type_id is not None:
                used = (str(check["id"]), s.asset_type_id)
                templated[used] = templated.get(used, 0) + 1
            if decision.params is not None:
                resolved.append((str(check["id"]), decision.params))
        out.per_series[s.id] = resolved
    for check in enabled:
        for index, rule in enumerate(check.get("rules") or []):
            out.counts.append(
                {
                    "check": str(check["id"]),
                    "rule": index,
                    "series": decided.get((str(check["id"]), index), 0),
                    "skip": bool(rule.get("skip")),
                }
            )
        for asset_type, entry in sorted((check.get("templates") or {}).items()):
            out.templates.append(
                {
                    "asset_type": asset_type,
                    "name": entry.get("name"),
                    "version": entry.get("version"),
                    "check": str(check["id"]),
                    "series": templated.get((str(check["id"]), asset_type), 0),
                }
            )
    return out
