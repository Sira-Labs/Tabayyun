"""Corrections (spec 035): propose a repair of a window of a series, compute it as the next
version of the corrected layer, approve or reject it.

The raw layer is only read here (ADR-0010). A correction's rows live in the cache layer
`corrected/v{version}` and hold the repaired samples inside its window; the corrected layer at
a version is raw with the windows of the approved corrections up to it laid over, in version
order (`overlay`). No `coverage` is recorded for corrected versions: the `corrections` table
says what each one holds.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

import pyarrow as pa
import pyarrow.compute as pc
import structlog
import tabayyun_core
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.authz.scope import Scope
from tabayyun.db.models import CORRECTION_STATUSES, CorrectedRange, Correction, Finding, Series, User
from tabayyun.jobs.names import APPLY_REPAIR_TASK
from tabayyun.jobs.partitions import run_queue
from tabayyun.services import estimation, series_chart, turbine_wind
from tabayyun.services import series as series_service
from tabayyun.services.cache import LAYER_COLUMNS, RAW_LAYER, CacheError, RunCache, corrected_layer
from tabayyun.services.runs import DEFER_JOB_SQL, job_lock
from tabayyun.services.timeconv import CORE_NS_MAX, CORE_NS_MIN, to_core_ns

log = structlog.get_logger()

DAY_NS = 86_400 * 10**9
# `impute.like_day`'s default `days` (spec 034).
LIKE_DAY_DEFAULT_DAYS = 4
# `impute.previous_year`'s default `years` (spec 057).
PREVIOUS_YEAR_DEFAULT_YEARS = 1
# One calendar year in days, for the read margin of `impute.previous_year`; a year is never
# longer than a leap year.
YEAR_NS = 366 * DAY_NS
PRECEDENCE = "impute.precedence"
# `impute.seasonal` and `impute.kalman` (spec 061): the default `periods`, and how many
# intervals around the window the smoother takes observations from (the core's
# `CONTEXT_STEPS`) plus the one the window's end is open by.
SEASONAL_DEFAULT_PERIODS = 4
KALMAN_CONTEXT_INTERVALS = 289
# `impute.clear_sky` and `impute.power_curve` (spec 066): the default `days`, and how far
# before and after the window the turbine's power curve is made from.
CLEAR_SKY_DEFAULT_DAYS = 4
POWER_CURVE_HISTORY_NS = 30 * DAY_NS
MAX_REASON = 2000
MAX_METHOD = 64
MAX_RANGES = 1000
WINDOW_TOO_LARGE = "window too large"
BASE_CHANGED = "the corrected layer changed while this was computed; propose it again"
# A job put back after its worker died (spec 091) cannot tell whether that worker had written
# rows to the version's layer, and a second write would not take them away.
WORKER_LOST = "the worker was lost while this was computed; propose it again"
_INT = re.compile(r"^-?\d+$")


class CorrectionError(Exception):
    """A request about a correction that is refused; `code` names why."""

    code = "invalid"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.code)


class InvalidCorrectionError(CorrectionError):
    """The proposal's operation, window or reason is refused; the message says which."""


class FindingNotFoundError(CorrectionError):
    """The proposal names a finding that is not about its series."""

    code = "finding_not_found"


class NotComputedError(CorrectionError):
    """Only a computed correction can be approved."""

    code = "not_computed"


class StaleError(CorrectionError):
    """An overlapping correction was approved after this one was computed."""

    code = "stale"


class AlreadyDecidedError(CorrectionError):
    """Only a proposed or computed correction can be rejected."""

    code = "already_decided"


class WindSpeedChangedError(CorrectionError):
    """The turbine group no longer gives the wind speed an `impute.power_curve` correction
    was computed from (spec 066); the message says whether it has another one or none."""

    code = "wind_speed_changed"


class WindowTooLargeError(CorrectionError):
    """A preview would read more rows than a correction may."""

    code = "window_too_large"


class _FailedError(Exception):
    """A computation that ends as `failed`; `str()` is the line stored on the correction."""


@dataclass(frozen=True)
class Layered:
    """The window and cache layer of one approved correction."""

    version: int
    start_ns: int
    end_ns: int


@dataclass(frozen=True)
class Proposal:
    """A validated proposal: the operation, its window and why."""

    method: str
    params: dict[str, Any]
    start_ns: int
    end_ns: int
    reason: str
    finding_id: uuid.UUID | None = None
    # The estimation preset the proposal named, if any (spec 057).
    preset: str | None = None


# Pure helpers


def parse_ns(value: object, name: str) -> int:
    """An integer or a decimal string as ns in the core's range.

    Raises:
        InvalidCorrectionError: anything else.
    """
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise InvalidCorrectionError(f"{name} must be nanoseconds as an integer or a decimal string")
    if isinstance(value, str) and not _INT.match(value.strip()):
        raise InvalidCorrectionError(f"{name} must be nanoseconds as an integer or a decimal string")
    parsed = int(value)
    if not CORE_NS_MIN <= parsed <= CORE_NS_MAX:
        raise InvalidCorrectionError(f"{name} is outside the 64-bit nanosecond range")
    return parsed


def _params_in(value: Any) -> Any:
    """`*_ns` values as integers, at any depth (steps of `impute.precedence` included)."""
    if isinstance(value, Mapping):
        return {
            k: parse_ns(v, k) if k.endswith("_ns") and v is not None else _params_in(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_params_in(v) for v in value]
    return value


def _params_out(value: Any) -> Any:
    """`*_ns` integers as strings, at any depth."""
    if isinstance(value, Mapping):
        return {
            k: str(v)
            if k.endswith("_ns") and isinstance(v, int) and not isinstance(v, bool)
            else _params_out(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_params_out(v) for v in value]
    return value


def params_in(params: Mapping[str, Any]) -> dict[str, Any]:
    """Parameters as stored and as the core takes them: `*_ns` values become integers.

    Raises:
        InvalidCorrectionError: `method` among the parameters, a `*_ns` value that is not ns,
            or `wind_speed_series_id`, which the server resolves (spec 066).
    """
    if "method" in params:
        raise InvalidCorrectionError("params must not name the method")
    if turbine_wind.names_wind_speed(params):
        raise InvalidCorrectionError(turbine_wind.KEY_NOT_ALLOWED)
    return cast("dict[str, Any]", _params_in(params))


def params_out(params: Mapping[str, Any]) -> dict[str, Any]:
    """Parameters as the API returns them: `*_ns` integers become strings."""
    return cast("dict[str, Any]", _params_out(params))


def operation(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """The core's JSON form of the operation."""
    return {"method": method, **params}


def series_meta(series: Series) -> dict[str, Any]:
    """The core's metadata of a stored series (interval, physical limits, kind), without its
    operating modes: a repair reads and fills every sample, whatever its mode (spec 090)."""
    values = series_service.merged_for_run(series, {})
    meta = series_service.meta_for_core(str(series.id), values)
    return meta.model_dump(exclude_none=True, exclude={"operating_modes"})


def context_margin_ns(method: str, params: Mapping[str, Any], interval_ns: int | None) -> int:
    """How far around its window an operation looks (spec 035, behaviour 2; spec 057).

    `impute.linear`: `max_gap_ns`, or one day without it. `impute.like_day`: `days` reference
    days (weeks with `same_weekday`) plus one interval. `impute.zero`: one day, so that a
    window without a sample of its own still has an anchor. `impute.previous_year`: `years`
    calendar years plus one interval. `impute.seasonal` and `impute.kalman` (spec 061,
    behaviour 8): one more than `periods` periods, plus one interval for seasonal and the
    smoother's context for kalman, which has no periods without `period_ns`. A series without
    a stored interval gives kalman a day of context, as `impute.linear` reads without a
    limit: with none the smoother would see no sample around a window that marks the gap.
    `impute.clear_sky` (spec 066, behaviour 13): `days` reference days, one more for the
    gap's own solar day, plus one interval. `impute.power_curve`: `POWER_CURVE_HISTORY_NS`,
    from which the curve is made; the wind speed is read over the same span.
    `impute.precedence`: the widest of its steps. The others: nothing.
    """
    if method == "impute.linear":
        max_gap = params.get("max_gap_ns")
        return int(max_gap) if max_gap is not None else DAY_NS
    if method == "impute.like_day":
        days = params.get("days")
        step = 7 * DAY_NS if params.get("same_weekday") else DAY_NS
        return int(LIKE_DAY_DEFAULT_DAYS if days is None else days) * step + (interval_ns or 0)
    if method in ("impute.seasonal", "impute.kalman"):
        periods = params.get("periods")
        period = params.get("period_ns")
        if period is None:
            period = DAY_NS if method == "impute.seasonal" else 0
        around = (int(SEASONAL_DEFAULT_PERIODS if periods is None else periods) + 1) * int(period)
        if method == "impute.seasonal":
            return around + (interval_ns or 0)
        return around + (KALMAN_CONTEXT_INTERVALS * interval_ns if interval_ns else DAY_NS)
    if method == "impute.clear_sky":
        days = params.get("days")
        return (int(CLEAR_SKY_DEFAULT_DAYS if days is None else days) + 1) * DAY_NS + (interval_ns or 0)
    if method == turbine_wind.POWER_CURVE:
        return POWER_CURVE_HISTORY_NS
    if method == "impute.zero":
        # One day, or two sampling intervals when the series is sparser (a weekly series): a
        # window inside a gap then still sees a sample to anchor its rhythm.
        return max(DAY_NS, 2 * (interval_ns or 0))
    if method == "impute.previous_year":
        years = params.get("years")
        return int(PREVIOUS_YEAR_DEFAULT_YEARS if years is None else years) * YEAR_NS + (interval_ns or 0)
    if method == PRECEDENCE:
        steps = params.get("steps")
        if not isinstance(steps, list):
            return 0
        margins = [
            context_margin_ns(str(s["method"]), {k: v for k, v in s.items() if k != "method"}, interval_ns)
            for s in steps
            if isinstance(s, Mapping) and isinstance(s.get("method"), str)
        ]
        return max(margins, default=0)
    return 0


def _plain(batch: pa.RecordBatch | None) -> pa.Table | None:
    """The batch's `ts`, `value`, `quality` as a table; None for no rows."""
    if batch is None or batch.num_rows == 0:
        return None
    return pa.Table.from_batches([batch.select(list(LAYER_COLUMNS))])


def _ts_scalar(table: pa.Table, ns: int) -> pa.Scalar:
    return pa.scalar(ns, pa.int64()).cast(table.schema.field("ts").type)


def overlay(
    base: pa.RecordBatch | None, layers: Sequence[tuple[int, int, pa.RecordBatch | None]]
) -> pa.RecordBatch | None:
    """`base` with, for each `(start_ns, end_ns, rows)` in order, its rows of `[start_ns,
    end_ns)` replaced by `rows` (spec 035, behaviour 3).

    `base` and every `rows` are sorted by time and `rows` lie inside their window, so the
    result is sorted and samples that share a timestamp keep their order. None for no rows.
    """
    current = _plain(base)
    for start_ns, end_ns, rows in layers:
        parts: list[pa.Table] = []
        if current is not None:
            ts = current.column("ts")
            parts.append(current.filter(pc.less(ts, _ts_scalar(current, start_ns))))
        replacement = _plain(rows)
        if replacement is not None:
            parts.append(replacement)
        if current is not None:
            ts = current.column("ts")
            parts.append(current.filter(pc.greater_equal(ts, _ts_scalar(current, end_ns))))
        current = pa.concat_tables(parts) if parts else None
    if current is None or current.num_rows == 0:
        return None
    batches = current.combine_chunks().to_batches()
    return batches[0]


def first_line(exc: BaseException) -> str:
    """One line of an error, for `corrections.error`."""
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else type(exc).__name__)[:500]


def encode_cursor(version: int) -> str:
    """Opaque cursor naming the last version of a page."""
    return base64.urlsafe_b64encode(f"v{version}".encode()).decode()


def decode_cursor(cursor: str) -> int:
    """Inverse of `encode_cursor`; raises ValueError("invalid cursor") on anything else."""
    try:
        text = base64.urlsafe_b64decode(cursor.encode()).decode()
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValueError("invalid cursor") from exc
    if not re.fullmatch(r"v\d{1,10}", text):
        raise ValueError("invalid cursor")
    return int(text[1:])


# Validation


def _parse_operation(
    method: str, params: Mapping[str, Any], from_: object, to: object
) -> tuple[dict[str, Any], int, int]:
    """The parameters as stored and the window in ns; raises InvalidCorrectionError."""
    if not method or len(method) > MAX_METHOD:
        raise InvalidCorrectionError("method is required")
    stored = params_in(params)
    start_ns, end_ns = parse_ns(from_, "from"), parse_ns(to, "to")
    if end_ns <= start_ns:
        raise InvalidCorrectionError("to must be later than from")
    return stored, start_ns, end_ns


def _check_operation(series: Series, method: str, stored: Mapping[str, Any]) -> None:
    """Ask the core whether it takes the operation; raises InvalidCorrectionError with its message."""
    try:
        tabayyun_core.validate_repair(series_meta(series), operation(method, stored))
    except (ValueError, TypeError) as exc:
        raise InvalidCorrectionError(first_line(exc)) from exc


def _resolve(
    method: str | None, params: Mapping[str, Any], preset: str | None
) -> tuple[str, Mapping[str, Any]]:
    """The operation a proposal names: a method with its parameters, or a preset's steps.

    Raises:
        InvalidCorrectionError: neither or both given, or an unknown preset.
    """
    if preset is not None:
        if method is not None or params:
            raise InvalidCorrectionError("give a preset or a method, not both")
        found = estimation.preset(preset)
        if found is None:
            raise InvalidCorrectionError(f"unknown preset; known presets: {estimation.known_ids()}")
        return PRECEDENCE, {"steps": estimation.operation_steps(found)}
    if method is None:
        raise InvalidCorrectionError("method is required")
    return method, params


def validate(
    series: Series,
    *,
    method: str | None,
    params: Mapping[str, Any],
    from_: object,
    to: object,
    reason: str,
    finding_id: uuid.UUID | None = None,
    preset: str | None = None,
) -> Proposal:
    """Check a proposal against the core and the spec's limits.

    Raises:
        InvalidCorrectionError: with the core's message for a refused operation, or which
            field is wrong.
    """
    method, params = _resolve(method, params, preset)
    stored, start_ns, end_ns = _parse_operation(method, params, from_, to)
    trimmed = reason.strip()
    if not 1 <= len(trimmed) <= MAX_REASON:
        raise InvalidCorrectionError(f"reason must have 1 to {MAX_REASON} characters")
    _check_operation(series, method, stored)
    return Proposal(
        method=method,
        params=stored,
        start_ns=start_ns,
        end_ns=end_ns,
        reason=trimmed,
        finding_id=finding_id,
        preset=preset,
    )


def validate_preview(
    series: Series,
    *,
    method: str | None,
    params: Mapping[str, Any],
    from_: object,
    to: object,
    preset: str | None = None,
) -> Proposal:
    """Check a preview's operation and window as `validate` does a proposal's (spec 037); a
    preview has no reason and no finding.

    Raises:
        InvalidCorrectionError: as `validate`.
    """
    method, params = _resolve(method, params, preset)
    stored, start_ns, end_ns = _parse_operation(method, params, from_, to)
    _check_operation(series, method, stored)
    return Proposal(method=method, params=stored, start_ns=start_ns, end_ns=end_ns, reason="", preset=preset)


# Reads


async def get_correction(session: AsyncSession, scope: Scope, correction_id: uuid.UUID) -> Correction | None:
    """The correction in the scope's workspace, or None."""
    stmt = select(Correction).where(
        Correction.id == correction_id, Correction.workspace_id == scope.workspace_id
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_corrections(
    session: AsyncSession,
    series_id: uuid.UUID,
    *,
    status: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> tuple[list[Correction], str | None]:
    """A series' corrections, newest version first, and the cursor of the next page.

    Raises:
        ValueError: an unknown status or a malformed cursor.
    """
    stmt = select(Correction).where(Correction.series_id == series_id)
    if status is not None:
        if status not in CORRECTION_STATUSES:
            raise ValueError("unknown status")
        stmt = stmt.where(Correction.status == status)
    if cursor:
        stmt = stmt.where(Correction.version < decode_cursor(cursor))
    rows = list((await session.execute(stmt.order_by(Correction.version.desc()).limit(limit + 1))).scalars())
    next_cursor = encode_cursor(rows[limit - 1].version) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def list_ranges(session: AsyncSession, correction_id: uuid.UUID) -> list[CorrectedRange]:
    """What a correction touched, in time order."""
    stmt = (
        select(CorrectedRange)
        .where(CorrectedRange.correction_id == correction_id)
        .order_by(CorrectedRange.range_start_ns)
    )
    return list((await session.execute(stmt)).scalars())


async def latest_approved(session: AsyncSession, series_id: uuid.UUID) -> int | None:
    """The series' highest approved version, None when it has none (its layer is then raw)."""
    stmt = select(func.max(Correction.version)).where(
        Correction.series_id == series_id, Correction.status == "approved"
    )
    found: int | None = (await session.execute(stmt)).scalar_one_or_none()
    return found


async def approved_layers(
    session: AsyncSession, series_id: uuid.UUID, version: int, start_ns: int, end_ns: int
) -> list[Layered]:
    """The approved corrections up to `version` whose window touches `[start_ns, end_ns)`, in
    ascending version order."""
    stmt = (
        select(Correction.version, Correction.window_start_ns, Correction.window_end_ns)
        .where(
            Correction.series_id == series_id,
            Correction.status == "approved",
            Correction.version <= version,
            Correction.window_start_ns < end_ns,
            Correction.window_end_ns > start_ns,
        )
        .order_by(Correction.version)
    )
    return [Layered(int(v), int(s), int(e)) for v, s, e in (await session.execute(stmt)).all()]


async def _read(
    cache: RunCache, series: Series, layer: str, start_ns: int, end_ns: int, max_rows: int | None = None
) -> pa.RecordBatch | None:
    limit = {} if max_rows is None else {"max_rows": max_rows}
    return await asyncio.to_thread(
        cache.read_layer,
        layer=layer,
        source_id=str(series.source_id),
        series_id=str(series.id),
        start_ns=start_ns,
        end_ns=end_ns,
        **limit,
    )


async def read_overlays(
    cache: RunCache,
    series: Series,
    layers: Sequence[Layered],
    start_ns: int,
    end_ns: int,
    max_rows: int | None = None,
) -> list[tuple[int, int, pa.RecordBatch | None]]:
    """What `overlay` lays over the raw rows of `[start_ns, end_ns)`: for each correction in
    order, the part of its window inside the read and its rows there. `max_rows` bounds the
    read of each correction's rows by itself (`RunCache.read_layer`).

    Raises:
        CacheError: the store cannot be opened or read.
        CacheRowLimitError: only with `max_rows`: one correction holds more rows there.
    """
    parts: list[tuple[int, int, pa.RecordBatch | None]] = []
    for layer in layers:
        lo, hi = max(start_ns, layer.start_ns), min(end_ns, layer.end_ns)
        rows = await _read(cache, series, corrected_layer(layer.version), lo, hi, max_rows)
        parts.append((lo, hi, rows))
    return parts


async def read_raw(
    cache: RunCache, series: Series, start_ns: int, end_ns: int, max_rows: int | None = None
) -> pa.RecordBatch | None:
    """Raw rows of `[start_ns, end_ns)` as the cache holds them, raw status codes included.

    Raises:
        CacheError: the store cannot be opened or read.
        CacheRowLimitError: only with `max_rows`: the window holds more stored rows.
    """
    return await _read(cache, series, RAW_LAYER, start_ns, end_ns, max_rows)


async def read_composed(
    cache: RunCache,
    series: Series,
    layers: Sequence[Layered],
    start_ns: int,
    end_ns: int,
    max_rows: int | None = None,
) -> pa.RecordBatch | None:
    """Raw rows of `[start_ns, end_ns)` with the given corrections laid over, in order.

    `max_rows` bounds each read this is made of by itself, the raw rows and every
    correction's: what is held before the composition is at most that many rows per read.

    Raises:
        CacheError: the store cannot be opened or read.
        CacheRowLimitError: only with `max_rows`: one of the reads holds more rows.
    """
    raw = await read_raw(cache, series, start_ns, end_ns, max_rows)
    parts = await read_overlays(cache, series, layers, start_ns, end_ns, max_rows)
    if not parts:
        return overlay(raw, parts)  # nothing to lay over: a selection of columns
    # The composition filters and concatenates whole tables: off the event loop, which the
    # api's requests and all streams of the Flight service share (spec 091).
    return await asyncio.to_thread(overlay, raw, parts)


async def read_layer(
    cache: RunCache, session: AsyncSession, series: Series, version: int | None, start_ns: int, end_ns: int
) -> pa.RecordBatch | None:
    """The series' corrected layer at `version` over `[start_ns, end_ns)` (`ts`, `value`,
    `quality`); `version` None is the raw layer. None when there are no rows.

    Raises:
        CacheError: the store cannot be opened or read.
    """
    layers = [] if version is None else await approved_layers(session, series.id, version, start_ns, end_ns)
    return await read_composed(cache, series, layers, start_ns, end_ns)


# Propose


def _proposed_substitution(preset: str) -> dict[str, Any]:
    """What a correction proposed with `preset` stores at first (spec 057): the preset, no
    code used yet, and the codes of its steps as they stand now. They travel with the
    correction so that editing the preset table later changes no stored correction's codes."""
    found = estimation.preset(preset)
    codes = [] if found is None else estimation.step_codes(found)
    return {"preset": preset, "codes": [], "step_codes": codes}


def substitution_out(stored: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The API's form of a stored substitution: the preset and the codes it used (spec 057).
    The step codes stored beside them are internal and not part of the answer."""
    if not isinstance(stored, Mapping):
        return None
    codes = stored.get("codes")
    return {"preset": stored.get("preset"), "codes": list(codes) if isinstance(codes, list) else []}


def _scope_of(series: Series) -> Scope:
    """The org and workspace of a series the caller read under its own scope: what the
    lookup of the turbine's wind speed is confined to."""
    return Scope(org_id=series.org_id, workspace_id=series.workspace_id)


async def _finding_exists(session: AsyncSession, series_id: uuid.UUID, finding_id: uuid.UUID) -> bool:
    stmt = select(Finding.id).where(Finding.id == finding_id, Finding.series_id == series_id).limit(1)
    return (await session.execute(stmt)).first() is not None


async def propose(
    session: AsyncSession, series: Series, proposal: Proposal, *, user_id: uuid.UUID | None, defer: bool
) -> Correction:
    """Store a proposal as the series' next version and, with `defer`, queue its computation
    in the caller's transaction.

    The series row is locked while the version is allocated, so two proposals never share one.
    For `impute.power_curve` the turbine's wind-speed series is looked up and its id stored
    with the parameters (spec 066).

    Raises:
        FindingNotFoundError: `finding_id` is not a finding about this series.
        InvalidCorrectionError: `impute.power_curve` on a series that is not the power member
            of a turbine group with a wind speed.
    """
    if proposal.finding_id is not None and not await _finding_exists(session, series.id, proposal.finding_id):
        raise FindingNotFoundError
    params = proposal.params
    if turbine_wind.needs_wind_speed(proposal.method, params):
        wind_speed = await turbine_wind.wind_speed_of(session, _scope_of(series), series.id)
        if wind_speed is None:
            raise InvalidCorrectionError(turbine_wind.NOT_A_TURBINE)
        params = turbine_wind.recorded(proposal.method, params, wind_speed.id)
    await session.execute(select(Series.id).where(Series.id == series.id).with_for_update())
    highest = await session.scalar(
        select(func.max(Correction.version)).where(Correction.series_id == series.id)
    )
    correction = Correction(
        id=uuid.uuid4(),
        org_id=series.org_id,
        workspace_id=series.workspace_id,
        series_id=series.id,
        version=int(highest or 0) + 1,
        status="proposed",
        method=proposal.method,
        params=params,
        substitution=None if proposal.preset is None else _proposed_substitution(proposal.preset),
        window_start_ns=proposal.start_ns,
        window_end_ns=proposal.end_ns,
        reason=proposal.reason,
        finding_id=proposal.finding_id,
        stats={},
        proposed_by=user_id,
    )
    session.add(correction)
    await session.flush()
    await session.refresh(correction)
    if defer:
        args = {"correction_id": str(correction.id), "org_id": str(series.org_id)}
        await session.execute(
            DEFER_JOB_SQL,
            {
                "queue": run_queue(series.workspace_id),
                "task": APPLY_REPAIR_TASK,
                "lock": job_lock("correction", correction.id),
                "args": json.dumps(args),
            },
        )
    return correction


# Compute


@dataclass(frozen=True)
class _Inputs:
    """What one computation reads, taken in one transaction."""

    series: Series
    method: str
    params: dict[str, Any]
    version: int
    start_ns: int
    end_ns: int
    read_start_ns: int
    read_end_ns: int
    base_version: int | None
    layers: list[Layered]
    # The estimation preset the correction was proposed with, if any (spec 057), and the
    # codes of its steps as they stood at proposal (stored with it; None for a correction
    # stored before they were kept, which falls back to the table).
    preset: str | None = None
    step_codes: tuple[str, ...] | None = None
    # The turbine's wind-speed series for `impute.power_curve` (spec 066), else None.
    wind_speed: Series | None = None


@dataclass(frozen=True)
class _Result:
    """What the core made of the base rows."""

    stats: dict[str, int]
    ranges: list[dict[str, int]]
    # The substitution codes of the preset's steps that wrote samples (spec 057).
    codes: list[str] = field(default_factory=list)


async def _fail(factory: async_sessionmaker[AsyncSession], correction_id: uuid.UUID, error: str) -> None:
    """`proposed` → `failed` with one line; a correction decided meanwhile is left alone."""
    async with factory() as session, session.begin():
        correction = await session.get(Correction, correction_id, with_for_update=True)
        if correction is None or correction.status != "proposed":
            return
        correction.status = "failed"
        correction.error = error[:500]
        correction.computed_at = await _db_now(session)
    log.warning("correction.failed", correction_id=str(correction_id), error=error)


async def _db_now(session: AsyncSession) -> datetime:
    """The database's clock now: one clock orders computations and approvals of a series."""
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    return now


async def _plan(
    session: AsyncSession,
    series: Series,
    *,
    method: str,
    params: Mapping[str, Any],
    version: int,
    start_ns: int,
    end_ns: int,
    max_rows: int,
    preset: str | None = None,
    step_codes: Sequence[str] | None = None,
) -> _Inputs | str:
    """What computing the operation on the series' corrected layer reads: the window with the
    operation's margin, on the highest approved version, and for `impute.power_curve` the
    turbine's wind-speed series, read over the same span. A line when that is too much for
    the series or for the wind speed, when the series has no such wind speed, or when it is
    another one than the parameters recorded at proposal."""
    wind_speed: Series | None = None
    if turbine_wind.needs_wind_speed(method, params):
        wind_speed = await turbine_wind.wind_speed_of(session, _scope_of(series), series.id)
        if wind_speed is None:
            return turbine_wind.NOT_A_TURBINE
        if turbine_wind.recorded_id(method, params) not in (None, str(wind_speed.id)):
            return turbine_wind.GROUP_CHANGED
    margin = context_margin_ns(method, params, series.expected_interval_ns)
    read_start = to_core_ns(start_ns - margin)
    read_end = to_core_ns(end_ns + margin)
    ext = await series_chart.extent(session, series.id)
    try:
        series_chart.check_size(ext, read_start, read_end, max_rows)
        if wind_speed is not None:
            # The series' own coverage says nothing about how dense the wind speed is.
            wind_ext = await series_chart.extent(session, wind_speed.id)
            series_chart.check_size(wind_ext, read_start, read_end, max_rows)
    except series_chart.WindowTooLargeError:
        return WINDOW_TOO_LARGE
    base_version = await latest_approved(session, series.id)
    layers = (
        []
        if base_version is None
        else await approved_layers(session, series.id, base_version, read_start, read_end)
    )
    return _Inputs(
        series=series,
        method=method,
        params=dict(params),
        version=version,
        start_ns=start_ns,
        end_ns=end_ns,
        read_start_ns=read_start,
        read_end_ns=read_end,
        base_version=base_version,
        layers=layers,
        preset=preset,
        step_codes=None if step_codes is None else tuple(step_codes),
        wind_speed=wind_speed,
    )


def _preset_of(correction: Correction) -> str | None:
    """The estimation preset a stored correction was proposed with, if any."""
    stored = correction.substitution
    value = stored.get("preset") if isinstance(stored, dict) else None
    return value if isinstance(value, str) else None


def _step_codes_of(correction: Correction) -> tuple[str, ...] | None:
    """The codes of the preset's steps as stored at proposal, in their order."""
    stored = correction.substitution
    value = stored.get("step_codes") if isinstance(stored, dict) else None
    if isinstance(value, list) and all(isinstance(c, str) for c in value):
        return tuple(value)
    return None


async def _inputs(session: AsyncSession, correction_id: uuid.UUID, max_rows: int) -> _Inputs | str | None:
    """The computation's inputs; None when there is nothing to compute, a line when it fails."""
    correction = await session.get(Correction, correction_id)
    if correction is None or correction.status != "proposed":
        return None
    series = await session.get(Series, correction.series_id)
    if series is None:
        return None
    planned = await _plan(
        session,
        series,
        method=correction.method,
        params=correction.params,
        version=correction.version,
        start_ns=correction.window_start_ns,
        end_ns=correction.window_end_ns,
        max_rows=max_rows,
        preset=_preset_of(correction),
        step_codes=_step_codes_of(correction),
    )
    session.expunge(series)
    if isinstance(planned, _Inputs) and planned.wind_speed is not None:
        session.expunge(planned.wind_speed)
    return planned


def _repair(inputs: _Inputs, base: pa.RecordBatch | None, wind: pa.RecordBatch | None) -> dict[str, Any]:
    """The core's `repair` on the base rows, with the wind-speed rows when the operation has
    a wind-speed series; blocking."""
    table = base if base is not None else _empty_batch()
    context: dict[str, Any] = {}
    if inputs.wind_speed is not None:
        context = {
            "wind_speed": wind if wind is not None else _empty_batch(),
            "wind_speed_meta": series_meta(inputs.wind_speed),
        }
    out: dict[str, Any] = tabayyun_core.repair(
        table,
        series_meta(inputs.series),
        inputs.start_ns,
        inputs.end_ns,
        operation(inputs.method, turbine_wind.for_core(inputs.params)),
        quality_col="quality",
        max_ranges=MAX_RANGES,
        **context,
    )
    return out


async def _read_wind(cache: RunCache, inputs: _Inputs, max_rows: int) -> pa.RecordBatch | None:
    """The rows of the turbine's wind speed over the span the computation reads, from the raw
    layer, as a dataset run reads the members of a group. None without a wind-speed series
    and without rows. `_plan` has refused a span whose coverage holds too many rows before
    anything is read; the count here is of what the read gave.

    Raises:
        CacheError: the store cannot be opened or read.
        _FailedError: more rows than a correction may read.
    """
    if inputs.wind_speed is None:
        return None
    wind = await _read(cache, inputs.wind_speed, RAW_LAYER, inputs.read_start_ns, inputs.read_end_ns)
    if wind is not None and wind.num_rows > max_rows:
        raise _FailedError(WINDOW_TOO_LARGE)
    return wind


def _empty_batch() -> pa.RecordBatch:
    """No rows, in the cache's schema."""
    schema = pa.schema(
        [("ts", pa.timestamp("ns", tz="UTC")), ("value", pa.float64()), ("quality", pa.uint8())]
    )
    return pa.RecordBatch.from_pylist([], schema=schema)


async def _repaired(
    inputs: _Inputs, base: pa.RecordBatch | None, wind: pa.RecordBatch | None, max_rows: int
) -> dict[str, Any]:
    """The core's answer for the base rows of `[read_start_ns, read_end_ns)`, with the
    wind-speed rows of the same span.

    Raises:
        _FailedError: the base holds too many rows, or the core refused.
    """
    # Coverage spreads a range's rows evenly; the limit is on what is read.
    if base is not None and base.num_rows > max_rows:
        raise _FailedError(WINDOW_TOO_LARGE)
    try:
        out: dict[str, Any] = await asyncio.to_thread(_repair, inputs, base, wind)
    # The core refuses with ValueError; any other ordinary error of it (a panic surfacing as
    # RuntimeError) must fail this correction, not the worker's job.
    except Exception as exc:  # noqa: BLE001
        raise _FailedError(first_line(exc)) from exc
    return out


def _result(
    out: Mapping[str, Any], preset: str | None = None, step_codes: Sequence[str] | None = None
) -> _Result:
    stats = {name: int(out[name]) for name in ("rows", "changed", "added", "removed", "unrepaired")}
    codes: list[str] = []
    if preset is not None:
        if step_codes is None:
            found = estimation.preset(preset)
            if found is not None:
                codes = estimation.codes_used(found, out.get("steps"))
        else:
            codes = estimation.codes_for(step_codes, out.get("steps"))
    return _Result(
        stats=stats,
        ranges=[{k: int(v) for k, v in r.items()} for r in out["ranges"]],
        codes=codes,
    )


async def _run(cache: RunCache, inputs: _Inputs, max_rows: int) -> _Result:
    """Read the base, repair it and write the window's rows to the version's layer.

    Raises:
        CacheError: the store cannot be read or written.
        _FailedError: the base holds too many rows, or the core refused.
    """
    base = await read_composed(cache, inputs.series, inputs.layers, inputs.read_start_ns, inputs.read_end_ns)
    out = await _repaired(inputs, base, await _read_wind(cache, inputs, max_rows), max_rows)
    window: pa.RecordBatch = out["window"]
    if window.num_rows > 0:
        await asyncio.to_thread(
            cache.write_layer,
            layer=corrected_layer(inputs.version),
            source_id=str(inputs.series.source_id),
            series_id=str(inputs.series.id),
            batch=window,
        )
    return _result(out, inputs.preset, inputs.step_codes)


async def _store(
    factory: async_sessionmaker[AsyncSession], correction_id: uuid.UUID, inputs: _Inputs, result: _Result
) -> bool:
    """Store the result in one transaction. False when a correction of the series was approved
    since the inputs were read: the base is then another one and the result is not stored."""
    async with factory() as session, session.begin():
        # The series row orders this store and the approvals of the series.
        await session.execute(select(Series.id).where(Series.id == inputs.series.id).with_for_update())
        correction = await session.get(Correction, correction_id, with_for_update=True)
        if correction is None or correction.status != "proposed":
            return True
        base_version = await latest_approved(session, inputs.series.id)
        layers = (
            []
            if base_version is None
            else await approved_layers(
                session, inputs.series.id, base_version, inputs.read_start_ns, inputs.read_end_ns
            )
        )
        if (base_version, layers) != (inputs.base_version, inputs.layers):
            return False
        correction.status = "computed"
        correction.stats = result.stats
        correction.base_version = inputs.base_version
        correction.error = None
        if inputs.preset is not None:
            stored = dict(correction.substitution or {})
            stored.update(preset=inputs.preset, codes=list(result.codes))
            correction.substitution = stored
        correction.computed_at = await _db_now(session)
        for r in result.ranges:
            session.add(
                CorrectedRange(
                    id=uuid.uuid4(),
                    org_id=correction.org_id,
                    workspace_id=correction.workspace_id,
                    correction_id=correction.id,
                    range_start_ns=r["start_ns"],
                    range_end_ns=r["end_ns"],
                    changed=r["changed"],
                    added=r["added"],
                    removed=r["removed"],
                )
            )
    return True


async def compute(
    factory: async_sessionmaker[AsyncSession],
    correction_id: uuid.UUID,
    cache: RunCache,
    max_rows: int,
    *,
    again: bool = False,
) -> None:
    """Compute a proposed correction on top of the series' corrected layer and store it as
    `computed`, or as `failed` with one line. `factory` is the org's.

    A correction that is not `proposed` is left alone. When another correction of the series
    is approved while this one is computed, it fails: its rows were built on the older base,
    and a second write to its layer would not take the first one's rows away. For the same
    reason a correction still `proposed` when its job runs `again` (the worker that had it
    died, spec 091) fails with `WORKER_LOST` instead of being computed a second time: the
    first execution may have written its layer, from inputs that may have changed since.
    """
    async with factory() as session, session.begin():
        inputs = await _inputs(session, correction_id, max_rows)
    if inputs is None:
        return
    if again:
        await _fail(factory, correction_id, WORKER_LOST)
        return
    if isinstance(inputs, str):
        await _fail(factory, correction_id, inputs)
        return
    try:
        result = await _run(cache, inputs, max_rows)
    except (CacheError, _FailedError) as exc:
        await _fail(factory, correction_id, str(exc))
        return
    if not await _store(factory, correction_id, inputs, result):
        await _fail(factory, correction_id, BASE_CHANGED)
        return
    log.info("correction.computed", correction_id=str(correction_id), version=inputs.version)


# Preview (spec 037)


@dataclass(frozen=True)
class Preview:
    """What an operation would do, with nothing stored: the counts, the ranges and the rows
    of `[shown_start_ns, shown_end_ns)` before and after."""

    start_ns: int
    end_ns: int
    shown_start_ns: int
    shown_end_ns: int
    base_version: int | None
    stats: dict[str, int]
    ranges: list[dict[str, int]]
    before: pa.RecordBatch | None
    after: pa.RecordBatch | None
    # `{"preset": <id>, "codes": [...]}` for a preview of a preset, else None (spec 057).
    substitution: dict[str, Any] | None = None


def _between(batch: pa.RecordBatch | None, start_ns: int, end_ns: int) -> pa.RecordBatch | None:
    """The batch's rows of `[start_ns, end_ns)`; None for no rows."""
    table = _plain(batch)
    if table is None:
        return None
    ts = table.column("ts")
    kept = table.filter(
        pc.and_(pc.greater_equal(ts, _ts_scalar(table, start_ns)), pc.less(ts, _ts_scalar(table, end_ns)))
    )
    return kept.combine_chunks().to_batches()[0] if kept.num_rows else None


async def preview(
    session: AsyncSession, cache: RunCache, series: Series, proposal: Proposal, max_rows: int
) -> Preview:
    """Run the operation as `compute` would, on the corrected layer at its highest approved
    version, and store nothing: no row, no cache layer.

    The repair gets the rows `compute` reads (the window with the operation's margin), and
    the preview is refused when the computation would fail. The curves cover the window
    widened by a quarter of its length on each side: the read is widened for them where the
    margin is narrower, unless that would pass `max_rows`; they then end where the read does.

    Raises:
        WindowTooLargeError: the computation would read more than `max_rows` rows.
        InvalidCorrectionError: the core refused the operation on these rows, or
            `impute.power_curve` on a series without a turbine's wind speed.
        CacheError: the store cannot be opened or read.
    """
    inputs = await _plan(
        session,
        series,
        method=proposal.method,
        params=proposal.params,
        version=0,  # no version is allocated: nothing is written
        start_ns=proposal.start_ns,
        end_ns=proposal.end_ns,
        max_rows=max_rows,
        preset=proposal.preset,
    )
    if isinstance(inputs, str):
        if inputs == WINDOW_TOO_LARGE:
            raise WindowTooLargeError
        raise InvalidCorrectionError(inputs)
    pad = (proposal.end_ns - proposal.start_ns) // 4
    shown_start, shown_end = to_core_ns(proposal.start_ns - pad), to_core_ns(proposal.end_ns + pad)
    narrow = (inputs.read_start_ns, inputs.read_end_ns)
    wide = (min(narrow[0], shown_start), max(narrow[1], shown_end))
    layers = inputs.layers
    if wide != narrow:
        try:
            series_chart.check_size(await series_chart.extent(session, series.id), *wide, max_rows)
        except series_chart.WindowTooLargeError:
            wide = narrow
        else:
            if inputs.base_version is not None:
                layers = await approved_layers(session, series.id, inputs.base_version, *wide)
    read = await read_composed(cache, series, layers, *wide)
    if wide != narrow and read is not None and read.num_rows > max_rows:
        wide = narrow
    shown_start, shown_end = max(shown_start, wide[0]), min(shown_end, wide[1])
    try:
        wind = await _read_wind(cache, inputs, max_rows)
        out = await _repaired(inputs, _between(read, *narrow), wind, max_rows)
    except _FailedError as exc:
        if str(exc) == WINDOW_TOO_LARGE:
            raise WindowTooLargeError from exc
        raise InvalidCorrectionError(str(exc)) from exc
    result = _result(out, proposal.preset)
    before = _between(read, shown_start, shown_end)
    substitution = None if proposal.preset is None else {"preset": proposal.preset, "codes": result.codes}
    return Preview(
        start_ns=proposal.start_ns,
        end_ns=proposal.end_ns,
        shown_start_ns=shown_start,
        shown_end_ns=shown_end,
        base_version=inputs.base_version,
        stats=result.stats,
        ranges=result.ranges,
        before=before,
        after=overlay(before, [(proposal.start_ns, proposal.end_ns, out["window"])]),
        substitution=substitution,
    )


# Decide


async def _locked(session: AsyncSession, correction: Correction) -> Correction:
    """The correction read again under the series' lock, which orders decisions and stores."""
    await session.execute(select(Series.id).where(Series.id == correction.series_id).with_for_update())
    await session.refresh(correction, with_for_update=True)
    return correction


async def _check_wind_speed(session: AsyncSession, correction: Correction) -> None:
    """Refuse the approval of a power curve whose wind speed is not the group's any more.

    The lookup is the one of the proposal, in the correction's org and workspace, which are
    the caller's: the correction was read under the caller's scope.

    Raises:
        WindSpeedChangedError: the series has no turbine's wind speed now, or another one
            than the correction recorded.
    """
    if not turbine_wind.needs_wind_speed(correction.method, correction.params):
        return
    recorded = turbine_wind.recorded_id(correction.method, correction.params)
    if recorded is None:
        # Every proposal records the series; a correction stored without one has nothing
        # to compare with and is approved as before.
        return
    scope = Scope(org_id=correction.org_id, workspace_id=correction.workspace_id)
    wind_speed = await turbine_wind.wind_speed_of(session, scope, correction.series_id)
    if wind_speed is None:
        raise WindSpeedChangedError(turbine_wind.NOT_A_TURBINE)
    if str(wind_speed.id) != recorded:
        raise WindSpeedChangedError(turbine_wind.GROUP_CHANGED)


def _note(note: str | None) -> str | None:
    trimmed = (note or "").strip()
    return trimmed[:MAX_REASON] or None


async def approve(
    session: AsyncSession, correction: Correction, *, user_id: uuid.UUID | None, note: str | None
) -> Correction:
    """`computed` → `approved`: the version becomes part of the series' corrected layer.

    Raises:
        NotComputedError: the correction is in any other status.
        StaleError: an overlapping correction of the series was approved after this one was
            computed, so its rows were built without that one; or one with a higher version
            is approved already, which the layer would lay over this one.
        WindSpeedChangedError: the rows of an `impute.power_curve` were built from a
            wind-speed series the turbine group no longer has (spec 066).
    """
    await _locked(session, correction)
    if correction.status != "computed":
        raise NotComputedError
    await _check_wind_speed(session, correction)
    newer = await session.scalar(
        select(Correction.version)
        .where(
            Correction.series_id == correction.series_id,
            Correction.id != correction.id,
            Correction.status == "approved",
            Correction.window_start_ns < correction.window_end_ns,
            Correction.window_end_ns > correction.window_start_ns,
            or_(Correction.decided_at > correction.computed_at, Correction.version > correction.version),
        )
        .limit(1)
    )
    if newer is not None:
        raise StaleError(f"version {newer} was approved; this one was built without it or lies under it")
    return await _decide(session, correction, "approved", user_id, note)


async def reject(
    session: AsyncSession, correction: Correction, *, user_id: uuid.UUID | None, note: str | None
) -> Correction:
    """`proposed` or `computed` → `rejected`: the version is never part of the layer.

    Raises:
        AlreadyDecidedError: the correction is in any other status.
    """
    await _locked(session, correction)
    if correction.status not in ("proposed", "computed"):
        raise AlreadyDecidedError
    return await _decide(session, correction, "rejected", user_id, note)


async def _decide(
    session: AsyncSession, correction: Correction, status: str, user_id: uuid.UUID | None, note: str | None
) -> Correction:
    correction.status = status
    correction.decided_by = user_id
    correction.decision_note = _note(note)
    correction.decided_at = await _db_now(session)
    await session.flush()
    return correction


# Serialisation


async def user_names(session: AsyncSession, corrections: Sequence[Correction]) -> dict[uuid.UUID, str]:
    """Display names of the people who proposed or decided the corrections."""
    ids = {u for c in corrections for u in (c.proposed_by, c.decided_by) if u is not None}
    if not ids:
        return {}
    rows = await session.execute(select(User.id, User.display_name).where(User.id.in_(ids)))
    return {user_id: name for user_id, name in rows.all()}


def _person(user_id: uuid.UUID | None, names: Mapping[uuid.UUID, str]) -> dict[str, Any] | None:
    return None if user_id is None else {"id": str(user_id), "name": names.get(user_id)}


def to_dict(
    correction: Correction, names: Mapping[uuid.UUID, str], ranges: Sequence[CorrectedRange] | None = None
) -> dict[str, Any]:
    """The API's form of a correction; with `ranges` for the single-correction answer."""
    out: dict[str, Any] = {
        "id": str(correction.id),
        "series_id": str(correction.series_id),
        "version": correction.version,
        "status": correction.status,
        "method": correction.method,
        "params": params_out(correction.params),
        "substitution": substitution_out(correction.substitution),
        "window": {"from": str(correction.window_start_ns), "to": str(correction.window_end_ns)},
        "reason": correction.reason,
        "finding_id": None if correction.finding_id is None else str(correction.finding_id),
        "base_version": correction.base_version,
        "stats": correction.stats or None,
        "error": correction.error,
        "proposed_by": _person(correction.proposed_by, names),
        "decided_by": _person(correction.decided_by, names),
        "decision_note": correction.decision_note,
        "created_at": correction.created_at,
        "computed_at": correction.computed_at,
        "decided_at": correction.decided_at,
    }
    if ranges is not None:
        out["ranges"] = [
            {
                "from": str(r.range_start_ns),
                "to": str(r.range_end_ns),
                "changed": r.changed,
                "added": r.added,
                "removed": r.removed,
            }
            for r in ranges
        ]
    return out


async def audit_details(
    session: AsyncSession, correction: Correction, series: Series, *, decision: bool = False
) -> dict[str, Any]:
    """What an audit event says about a correction: series, version, method and window, the
    finding it answers with that finding's check, and the proposer's reason; with `decision`
    also the decision's note (spec 039).

    The check is read now, when the event is written: a finding that no longer exists gives
    `check_id: null` and keeps `finding_id`.
    """
    check_id: str | None = None
    if correction.finding_id is not None:
        check_id = await session.scalar(
            select(Finding.check_id)
            .where(Finding.id == correction.finding_id, Finding.series_id == series.id)
            .limit(1)
        )
    details: dict[str, Any] = {
        "series_id": str(series.id),
        "series": series.name,
        "version": correction.version,
        "method": correction.method,
        "window": {"from": str(correction.window_start_ns), "to": str(correction.window_end_ns)},
        "finding_id": None if correction.finding_id is None else str(correction.finding_id),
        "check_id": check_id,
        "reason": correction.reason,
    }
    if decision:
        details["note"] = correction.decision_note
    return details
