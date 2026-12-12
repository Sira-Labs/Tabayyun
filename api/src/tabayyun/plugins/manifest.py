"""A plugin's manifest (`plugin.yaml`, spec 046): read, validate, and validate parameters.

Reading a manifest never imports or runs the plugin's code; it only checks that the files
its entries name exist.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from tabayyun.plugins import PLUGIN_PREFIX

MANIFEST_NAME = "plugin.yaml"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_CHECKS = 100
MAX_NAME = 128
MAX_VERSION = 64
MAX_SUMMARY = 500
MAX_TEXT_PARAM = 256
ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# `module:function`; the module is a file of the plugin's directory, so no dots.
ENTRY_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):([A-Za-z_][A-Za-z0-9_]*)$")
PARAM_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
DIMENSIONS = (
    "completeness",
    "timeliness",
    "validity",
    "accuracy",
    "consistency",
    "plausibility",
    "integrity",
)
SEVERITIES = ("low", "medium", "high", "critical")
SEVERITY_PARAM = "severity"
PLUGIN_KEYS = frozenset({"id", "name", "version", "checks"})
CHECK_KEYS = frozenset({"id", "entry", "dimension", "summary", "defaults"})

Scalar = bool | int | float | str


class ManifestError(ValueError):
    """A manifest that is not loaded; the message says which rule it breaks."""


class ParamError(ValueError):
    """Parameters a plugin check does not take (a 422 on a suite, a skip in a run)."""


@dataclass(frozen=True)
class PluginCheck:
    """One check of a plugin as its manifest declares it."""

    id: str
    full_id: str
    module: str
    function: str
    dimension: str
    summary: str
    defaults: dict[str, Scalar]

    @property
    def entry(self) -> str:
        """`module:function`, as the manifest wrote it."""
        return f"{self.module}:{self.function}"


@dataclass(frozen=True)
class Plugin:
    """A loaded plugin: its manifest and the directory its code lives in."""

    id: str
    name: str
    version: str
    path: Path
    checks: tuple[PluginCheck, ...]

    def check(self, check_id: str) -> PluginCheck | None:
        """The check with this short id, or None."""
        return next((c for c in self.checks if c.id == check_id), None)


def _kind(value: object) -> str | None:
    """The JSON type of a parameter value: `boolean`, `number` or `text`; None for the rest.
    A boolean is not a number, although Python says it is an int."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        # Beyond a signed 64-bit integer no JSON reader on the way agrees on the value.
        return "number" if abs(value) < 2**63 else None
    if isinstance(value, float):
        return "number" if math.isfinite(value) else None
    if isinstance(value, str):
        return "text"
    return None


_KIND_WORDS = {"number": "a finite number", "boolean": "a boolean", "text": "text"}


def _keys(raw: object, allowed: frozenset[str], where: str) -> dict[str, Any]:
    """`raw` as a mapping with exactly the allowed keys."""
    if not isinstance(raw, dict):
        raise ManifestError(f"{where} must be a mapping")
    unknown = sorted(str(k) for k in raw if k not in allowed)
    if unknown:
        raise ManifestError(f"{where} has an unknown key `{unknown[0]}`")
    missing = sorted(allowed - set(raw))
    if missing:
        raise ManifestError(f"{where} lacks `{missing[0]}`")
    return raw


def _text(value: object, where: str, limit: int) -> str:
    """A non-empty string of at most `limit` characters. YAML reads an unquoted `1.0` as a
    number, so the message says to quote."""
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{where} must be text (quote it if it looks like a number)")
    if len(value) > limit:
        raise ManifestError(f"{where} must be at most {limit} characters")
    return value.strip()


def _identifier(value: object, where: str) -> str:
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise ManifestError(f"{where} must match {ID_PATTERN.pattern}")
    return value


def _defaults(raw: object, where: str) -> dict[str, Scalar]:
    """The parameters and their defaults: names that are identifiers, scalar values."""
    if not isinstance(raw, dict):
        raise ManifestError(f"{where} must be a mapping (use `{{}}` for no parameters)")
    out: dict[str, Scalar] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not PARAM_PATTERN.fullmatch(name):
            raise ManifestError(f"{where} has a parameter name that is not an identifier: {name!r}")
        kind = _kind(value)
        if kind is None:
            raise ManifestError(f"{where}.{name} must be a number, a boolean or text")
        if kind == "text" and len(value) > MAX_TEXT_PARAM:
            raise ManifestError(f"{where}.{name} must be at most {MAX_TEXT_PARAM} characters")
        out[name] = value
    severity = out.get(SEVERITY_PARAM)
    if SEVERITY_PARAM in out and severity not in SEVERITIES:
        raise ManifestError(f"{where}.{SEVERITY_PARAM} must be one of {', '.join(SEVERITIES)}")
    return out


def _check(raw: object, plugin_id: str, directory: Path, index: int) -> PluginCheck:
    where = f"checks[{index}]"
    data = _keys(raw, CHECK_KEYS, where)
    check_id = _identifier(data["id"], f"{where}.id")
    entry = data["entry"]
    match = ENTRY_PATTERN.fullmatch(entry) if isinstance(entry, str) else None
    if match is None:
        raise ManifestError(f"{where}.entry must be `module:function`")
    module, function = match.group(1), match.group(2)
    source = directory / f"{module}.py"
    # A link out of the directory would name code the sandbox does not let the child read.
    if not source.is_file() or source.resolve().parent != directory.resolve():
        raise ManifestError(f"{where}.entry names `{module}.py`, which is not a file of the plugin")
    if data["dimension"] not in DIMENSIONS:
        raise ManifestError(f"{where}.dimension must be one of {', '.join(DIMENSIONS)}")
    return PluginCheck(
        id=check_id,
        full_id=f"{PLUGIN_PREFIX}{plugin_id}.{check_id}",
        module=module,
        function=function,
        dimension=data["dimension"],
        summary=_text(data["summary"], f"{where}.summary", MAX_SUMMARY),
        defaults=_defaults(data["defaults"], f"{where}.defaults"),
    )


def _plain_yaml(text: bytes) -> None:
    """Refuse what a manifest never needs before anything is built from it: anchors and
    aliases (a few lines of nested merges of aliases grow to gigabytes when the loader
    expands them, and the size limit of the file does not bound that), merge keys,
    explicit tags, and a key given twice in one mapping.

    Raises:
        ManifestError: the construct that is not allowed, with its line.
        yaml.YAMLError: the text is not YAML.
    """
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        line = event.start_mark.line + 1 if event.start_mark is not None else 0
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise ManifestError(f"{MANIFEST_NAME} line {line}: anchors and aliases are not allowed")
        if getattr(event, "tag", None) is not None:
            raise ManifestError(f"{MANIFEST_NAME} line {line}: tags are not allowed")
        if isinstance(event, yaml.ScalarEvent) and event.value == "<<" and event.implicit[0]:
            raise ManifestError(f"{MANIFEST_NAME} line {line}: merge keys are not allowed")
    _unique_keys(yaml.compose(text, Loader=yaml.SafeLoader))


def _unique_keys(node: yaml.Node | None) -> None:
    """Refuse a mapping that names a key twice, at any depth: the loader would keep the last
    value without a word. Called after aliases are refused, so the tree is finite."""
    stack = [node] if node is not None else []
    while stack:
        current = stack.pop()
        if isinstance(current, yaml.MappingNode):
            seen: set[str] = set()
            for key, value in current.value:
                if isinstance(key, yaml.ScalarNode):
                    if key.value in seen:
                        line = key.start_mark.line + 1
                        raise ManifestError(f"{MANIFEST_NAME} line {line}: key `{key.value}` is given twice")
                    seen.add(key.value)
                stack.extend((key, value))
        elif isinstance(current, yaml.SequenceNode):
            stack.extend(current.value)


def parse_manifest(text: bytes, directory: Path) -> Plugin:
    """Validate a manifest's bytes against the rules of spec 046; `directory` is where the
    files its entries name must be.

    Raises:
        ManifestError: the first rule the manifest breaks.
    """
    if len(text) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"{MANIFEST_NAME} is larger than {MAX_MANIFEST_BYTES // 1024} KiB")
    try:
        _plain_yaml(text)
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        line = str(exc).strip().splitlines()
        raise ManifestError(f"{MANIFEST_NAME} is not YAML: {line[0] if line else 'parse error'}") from exc
    except RecursionError as exc:
        raise ManifestError(f"{MANIFEST_NAME} is nested too deeply") from exc
    except ValueError as exc:
        # A plain scalar that looks like a date but names none (`2026-02-30`): the loader
        # builds dates itself and lets `datetime`'s error through.
        raise ManifestError(f"{MANIFEST_NAME} holds a value YAML cannot read: {exc}") from exc
    data = _keys(raw, PLUGIN_KEYS, MANIFEST_NAME)
    plugin_id = _identifier(data["id"], "id")
    checks_raw = data["checks"]
    if not isinstance(checks_raw, list) or not checks_raw:
        raise ManifestError("checks must be a list with at least one check")
    if len(checks_raw) > MAX_CHECKS:
        raise ManifestError(f"checks must hold at most {MAX_CHECKS} checks")
    checks: list[PluginCheck] = []
    for index, item in enumerate(checks_raw):
        check = _check(item, plugin_id, directory, index)
        if any(c.id == check.id for c in checks):
            raise ManifestError(f"checks[{index}].id `{check.id}` is listed twice")
        checks.append(check)
    return Plugin(
        id=plugin_id,
        name=_text(data["name"], "name", MAX_NAME),
        version=_text(data["version"], "version", MAX_VERSION),
        path=directory.resolve(),
        checks=tuple(checks),
    )


def load_manifest(directory: Path) -> Plugin:
    """Read and validate `<directory>/plugin.yaml`; at most 64 KiB are read.

    Raises:
        ManifestError: no readable manifest, or one that breaks a rule.
    """
    path = directory / MANIFEST_NAME
    try:
        with path.open("rb") as handle:
            text = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise ManifestError(f"cannot read {MANIFEST_NAME}: {exc.strerror or type(exc).__name__}") from exc
    return parse_manifest(text, directory)


def validate_params(check: PluginCheck, params: object) -> dict[str, Scalar]:
    """The overrides a suite gives a plugin check: keys of the manifest's `defaults`, each
    with the JSON type of its default; `severity` one of the four.

    Raises:
        ParamError: what is wrong, naming the parameter.
    """
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ParamError("parameters must be an object")
    out: dict[str, Scalar] = {}
    for name, value in params.items():
        if name not in check.defaults:
            raise ParamError(f"`{check.full_id}` has no parameter `{name}`")
        wanted = _kind(check.defaults[name])
        if _kind(value) != wanted:
            raise ParamError(f"`{check.full_id}`: `{name}` must be {_KIND_WORDS[wanted or 'text']}")
        if wanted == "text" and len(value) > MAX_TEXT_PARAM:
            raise ParamError(f"`{check.full_id}`: `{name}` must be at most {MAX_TEXT_PARAM} characters")
        if name == SEVERITY_PARAM and value not in SEVERITIES:
            raise ParamError(f"`{check.full_id}`: `{name}` must be one of {', '.join(SEVERITIES)}")
        out[name] = value
    return out


def merged_params(check: PluginCheck, overrides: object) -> dict[str, Scalar]:
    """What the check function receives: the defaults overlaid with the valid overrides.

    Raises:
        ParamError: as `validate_params`.
    """
    return {**check.defaults, **validate_params(check, overrides)}
