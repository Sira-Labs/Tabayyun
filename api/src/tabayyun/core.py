"""Adapter between the API and the Rust core (``tabayyun_core`` wheel).

Keeps all knowledge of the core's JSON shapes in one place so routers work with typed models.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import tabayyun_core as tc
from pydantic import BaseModel, Field

SeriesKind = Literal["measurement", "counter", "setpoint", "status"]
TsUnit = Literal["auto", "s", "ms", "us", "ns"]
IrradianceComponent = Literal["ghi", "dni", "dhi", "poa"]

# Epoch integer timestamps (ADR-0014): the unit is declared or inferred from the magnitude of
# the median value with the same thresholds as `tabayyun_core::time::infer_epoch_unit`, then
# checked against a plausible date range. `core/tabayyun-core/tests/data/epoch_cases.json` pins
# both sides (spec 017).
NS_PER_UNIT = {"s": 1_000_000_000, "ms": 1_000_000, "us": 1_000, "ns": 1}
UNIT_NAMES = {"s": "seconds", "ms": "milliseconds", "us": "microseconds", "ns": "nanoseconds"}
EPOCH_INT_MIN_NS = int(datetime(1971, 1, 1, tzinfo=UTC).timestamp()) * 1_000_000_000
EPOCH_INT_MAX_NS = int(datetime(2200, 1, 1, tzinfo=UTC).timestamp()) * 1_000_000_000
TEXT_TIMESTAMPS = "text"


class TimestampUnitError(ValueError):
    """Epoch integers that do not convert to plausible dates with the declared or inferred unit."""


@dataclass(frozen=True)
class ParsedCsv:
    """An uploaded CSV as an Arrow table plus the unit its timestamp column was read in."""

    table: pa.Table
    ts_unit: str  # s, ms, us, ns for epoch integers; `text` for RFC 3339 / naive text


def infer_epoch_unit(magnitude: int) -> str:
    """Unit of an epoch integer from its magnitude (same thresholds as the Rust core)."""
    if magnitude < 100_000_000_000:
        return "s"
    if magnitude < 100_000_000_000_000:
        return "ms"
    if magnitude < 100_000_000_000_000_000:
        return "us"
    return "ns"


def _fmt_ns(ns: int) -> str:
    """Date of an ns timestamp for error messages."""
    return datetime.fromtimestamp(ns / 1e9, tz=UTC).strftime("%Y-%m-%d")


def epoch_to_ns(column: pa.ChunkedArray | pa.Array, name: str, unit: TsUnit) -> tuple[pa.ChunkedArray, str]:
    """Convert an integer epoch column to ns since the epoch; returns the column and its unit.

    Raises TimestampUnitError when the result overflows or falls outside 1971–2199: a date in
    1970 or far in the future means the unit is wrong, and pre-1971 data must use RFC 3339 text.
    """
    ints = pc.cast(column, pa.int64())
    present = pc.drop_null(ints)
    if len(present) == 0:
        return pa.chunked_array([ints]) if isinstance(
            ints, pa.Array
        ) else ints, "ns" if unit == "auto" else unit
    resolved: str = unit
    if unit == "auto":
        median = pc.approximate_median(pc.abs(present)).as_py()
        resolved = infer_epoch_unit(int(median or 0))
    hint = "set ts_unit to s, ms, us or ns, or use RFC 3339 text"
    try:
        ns = pc.multiply_checked(ints, NS_PER_UNIT[resolved])
    except pa.ArrowInvalid as exc:
        raise TimestampUnitError(
            f"column {name!r}: epoch integers read as {UNIT_NAMES[resolved]} overflow; {hint}"
        ) from exc
    bounds = pc.min_max(ns)
    low, high = bounds["min"].as_py(), bounds["max"].as_py()
    if low < EPOCH_INT_MIN_NS or high >= EPOCH_INT_MAX_NS:
        raise TimestampUnitError(
            f"column {name!r}: epoch integers read as {UNIT_NAMES[resolved]} give dates from "
            f"{_fmt_ns(low)} to {_fmt_ns(high)}, outside 1971–2199; {hint}"
        )
    return (pa.chunked_array([ns]) if isinstance(ns, pa.Array) else ns), resolved


class CompressionIn(BaseModel):
    """How the historian compressed a series; mirrors ``Compression`` in the core (ADR-0031).

    The deviations are in the series' unit: the interface's dead band and the archive's
    swinging-door deviation. ``comp_max_ns`` is the longest time without an archived point.
    """

    exc_dev: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    comp_dev: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    comp_max_ns: int | None = Field(default=None, gt=0, le=2**63 - 1)


class IdleModeIn(BaseModel):
    """When a series' asset is idle; mirrors ``IdleSpec`` in the core (spec 090): at or below
    ``below`` or at or above ``above`` (one of them) for at least ``min_duration_ns``."""

    below: float | None = Field(default=None, allow_inf_nan=False)
    above: float | None = Field(default=None, allow_inf_nan=False)
    min_duration_ns: int = Field(gt=0, le=2**63 - 1)


class MaintenanceWindowIn(BaseModel):
    """One maintenance window ``[from_ns, to_ns)``; mirrors ``MaintenanceWindow`` in the core."""

    from_ns: int = Field(ge=-(2**63), le=2**63 - 1)
    to_ns: int = Field(ge=-(2**63), le=2**63 - 1)


class OperatingModesIn(BaseModel):
    """A series' operating modes; mirrors ``ModeSpec`` in the core (ADR-0037)."""

    idle: IdleModeIn | None = None
    maintenance: list[MaintenanceWindowIn] = Field(default_factory=list)


class SeriesMetaIn(BaseModel):
    """Series metadata accepted from clients; mirrors ``SeriesMeta`` in the core."""

    id: str = Field(min_length=1, max_length=256)
    name: str | None = None
    unit: str | None = Field(default=None, max_length=32)
    kind: SeriesKind = "measurement"
    expected_interval_ns: int | None = Field(default=None, gt=0)
    physical_min: float | None = None
    physical_max: float | None = None
    resolution: float | None = Field(default=None, gt=0)
    non_negative: bool | None = None
    # Site location in degrees, north and east positive; both or neither (ADR-0022).
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    # Which irradiance a W/m² series measures (spec 043); None: not said.
    irradiance_component: IrradianceComponent | None = None
    # AC capacity of the PV plant a power series belongs to, in the series' unit (ADR-0023).
    ac_capacity: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    # How the historian compressed the series (ADR-0031); None: not said.
    compression: CompressionIn | None = None
    # When the asset is idle or in maintenance (ADR-0037); None: no modes.
    operating_modes: OperatingModesIn | None = None


class CheckConfigIn(BaseModel):
    """One check's configuration override passed to the core."""

    id: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class Finding(BaseModel):
    """One finding as the core reports it; `window` bounds are ns since the epoch."""

    check_id: str
    series_id: str
    dimension: str
    severity: str
    window: dict[str, int]
    score_impact: float
    summary: str
    evidence: dict[str, Any]


class Score(BaseModel):
    """The core's quality score of one series over the evaluated window."""

    series_id: str
    method_version: str
    overall: float
    dimensions: dict[str, float]
    n_findings: int


class CheckReport(BaseModel):
    """The core's report for one series: findings, metrics, score, skipped checks."""

    series_id: str
    n_samples: int
    window: dict[str, int]
    now_ns: int
    score: Score
    findings: list[Finding]
    metrics: list[dict[str, Any]]
    skipped: list[dict[str, str]]
    profile: dict[str, Any] | None = None


def builtin_checks() -> list[str]:
    """Ids of the checks the core ships."""
    return list(tc.builtin_checks())


def run_checks(
    table: pa.Table | pa.RecordBatch,
    meta: SeriesMetaIn,
    configs: list[CheckConfigIn] | None = None,
    *,
    now_ns: int | None = None,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = None,
    ingest_col: str | None = None,
) -> CheckReport:
    """Run the core checks on one series held in an Arrow table."""
    raw = tc.run_checks(
        table,
        meta.model_dump(exclude_none=True),
        None if configs is None else [c.model_dump() for c in configs],
        now_ns=now_ns,
        ts_col=ts_col,
        value_col=value_col,
        quality_col=quality_col,
        ingest_col=ingest_col,
    )
    return CheckReport.model_validate(raw)


class GroupSkip(BaseModel):
    """A series group the core did not run, and why."""

    group_id: str
    reason: str
    missing: list[str]


class MultiReport(BaseModel):
    """The core's multi-series result: one report per series and the skipped groups."""

    reports: dict[str, CheckReport]
    groups_skipped: list[GroupSkip]


def run_checks_multi(
    tables: Mapping[str, pa.Table | pa.RecordBatch],
    metas: Mapping[str, SeriesMetaIn],
    groups: list[dict[str, Any]],
    *,
    window: tuple[int, int],
    now_ns: int,
    configs: list[dict[str, Any]] | None = None,
    quality_col: str | None = None,
    ingest_col: str | None = None,
    profiles: Mapping[str, dict[str, Any]] | None = None,
    extra_findings: Mapping[str, list[dict[str, Any]]] | None = None,
    series_configs: Mapping[str, list[dict[str, Any]]] | None = None,
) -> MultiReport:
    """Run single-series checks on every table and cross-series checks on `groups` (spec 008).

    Keys of `tables` and `metas` are the series ids the reports and groups use; `window` is
    the half-open `[start_ns, end_ns)` completeness and scores are measured against.
    `configs` (`[{id, params}]`) replaces the default set: only those checks run (spec 027).
    `profiles` holds stored baselines by series id; a series without one is judged against the
    profile of its own data in the window (spec 028).
    `extra_findings` holds the findings of plugin checks by series id (spec 046), each
    `{check_id, dimension, severity, window, affected_fraction, summary, evidence}`: the core
    gives them their score impact and scores them with its own findings. It raises ValueError
    for a `check_id` outside `plugin.` and for a series that has no table.
    `series_configs` holds, by series id, the single-series checks (`[{id, params}]`) that
    series runs instead of those in `configs` (spec 047: a suite's rules per series); checks
    across series always come from `configs`. It raises ValueError for a series that has no
    table and for an entry that names a check across series.
    """
    raw = tc.run_checks_multi(
        dict(tables),
        {sid: m.model_dump(exclude_none=True) for sid, m in metas.items()},
        groups,
        configs=configs,
        now_ns=now_ns,
        window=window,
        quality_col=quality_col,
        ingest_col=ingest_col,
        profiles=dict(profiles) if profiles else None,
        extra_findings=dict(extra_findings) if extra_findings else None,
        series_configs=dict(series_configs) if series_configs else None,
    )
    return MultiReport.model_validate(raw)


def read_csv(
    data: bytes,
    ts_col: str,
    value_col: str,
    quality_col: str | None,
    ingest_col: str | None = None,
    ts_unit: TsUnit = "auto",
) -> ParsedCsv:
    """Parse an uploaded CSV into an Arrow table with a UTC timestamp column.

    Timestamps may be ISO 8601 strings (with or without offset) or epoch integers in the
    declared `ts_unit` (inferred from their magnitude with `auto`); values are parsed as
    float64 with empty cells as null; the quality column is read as text. The ingest column
    follows the same rules, its unit inferred on its own under `auto`.
    """
    columns = (
        [ts_col, value_col] + ([quality_col] if quality_col else []) + ([ingest_col] if ingest_col else [])
    )
    column_types: dict[str, pa.DataType] = {value_col: pa.float64()}
    if quality_col:
        column_types[quality_col] = pa.string()
    table = pacsv.read_csv(
        pa.BufferReader(data),
        convert_options=pacsv.ConvertOptions(
            include_columns=columns,
            column_types=column_types,
            null_values=["", "NA", "NaN", "nan", "null"],
            strings_can_be_null=True,
            timestamp_parsers=[pacsv.ISO8601, "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"],
        ),
    )
    table, resolved = _normalise_ts(table, ts_col, ts_unit)
    if ingest_col:
        table, _ = _normalise_ts(table, ingest_col, ts_unit)
    return ParsedCsv(table=table, ts_unit=resolved)


def normalise_ts(table: pa.Table, name: str, unit: TsUnit) -> tuple[pa.Table, str]:
    """The upload timestamp rules for any table (spec 026 reads files with them); see `read_csv`.

    Raises:
        ValueError: the column is neither timestamps, text nor integers, text does not parse,
            or epoch integers give implausible dates (`TimestampUnitError`).
    """
    return _normalise_ts(table, name, unit)


def _normalise_ts(table: pa.Table, name: str, unit: TsUnit) -> tuple[pa.Table, str]:
    """Timestamp text to UTC ns timestamps, epoch integers to int64 ns; returns the unit read."""
    ts = table.column(name)
    if pa.types.is_timestamp(ts.type):
        ts = (
            ts.cast(pa.timestamp("ns", tz="UTC"))
            if ts.type.tz
            else ts.cast(pa.timestamp("ns")).cast(pa.timestamp("ns", tz="UTC"))
        )
        resolved = TEXT_TIMESTAMPS
    elif pa.types.is_integer(ts.type):
        ts, resolved = epoch_to_ns(ts, name, unit)
    elif pa.types.is_string(ts.type) or pa.types.is_large_string(ts.type):
        ts = _lenient_text_ts(ts, name)
        resolved = TEXT_TIMESTAMPS
    else:
        raise ValueError(f"column {name!r} is not a timestamp or integer column ({ts.type})")
    return table.set_column(table.schema.get_field_index(name), name, ts), resolved


# Text the CSV reader's ISO 8601 parser rejects but the CLI reads (chrono): unpadded dates such
# as `2007-1-1T00:00:00+01:00` (UCI exports). Offsets become UTC; naive text is taken as UTC.
_LENIENT_TS_FORMATS = ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S")


def _lenient_text_ts(ts: pa.ChunkedArray, name: str) -> pa.ChunkedArray:
    """Parse each text timestamp with the first format that fits it, keeping row order.

    A column may mix the formats (offset and naive cells); a non-null cell no format fits
    fails the column, naming the first such cell.
    """
    utc = pa.timestamp("ns", tz="UTC")
    candidates = []
    for fmt in _LENIENT_TS_FORMATS:
        parsed = pc.strptime(ts, format=fmt, unit="ns", error_is_null=True)
        candidates.append(parsed.cast(utc) if parsed.type.tz else parsed.cast(pa.timestamp("ns")).cast(utc))
    combined = pc.coalesce(*candidates)
    unparsed = pc.and_(pc.is_valid(ts), pc.is_null(combined))
    if pc.any(unparsed).as_py():
        first = ts.filter(unparsed)[0].as_py()
        raise ValueError(f"column {name!r} is not a timestamp or integer column (cannot parse {first!r})")
    return combined


def modes(
    table: pa.Table | pa.RecordBatch,
    meta: SeriesMetaIn,
    *,
    window: tuple[int, int],
    limit: int,
    quality_col: str | None = None,
) -> dict[str, Any]:
    """The operating modes of one series over `window` (spec 090): `{"defined", "shares",
    "windows": [{"mode", "from_ns", "to_ns"}], "truncated"}`, the idle and maintenance windows
    cut to `window`, the newest first and at most `limit`."""
    found: dict[str, Any] = tc.modes(
        table, meta.model_dump(exclude_none=True), window=window, limit=limit, quality_col=quality_col
    )
    return found


def check_catalogue() -> list[dict[str, Any]]:
    """Every built-in check with its scope, default parameters and run-time parameters."""
    return list(tc.check_catalogue())


def validate_configs(configs: list[dict[str, Any]]) -> None:
    """Raise ValueError when a configured check does not exist or refuses its parameters."""
    tc.validate_configs(configs)
