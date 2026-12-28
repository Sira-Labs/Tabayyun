"""Series and sources: the Uploads source, upload series, metadata precedence, reads, PATCH.

Spec 004. Metadata precedence for a run: a value passed with the upload overrides the stored
one for that run and is saved (the user stated a fact); a value not passed comes from the
stored series; a value in neither is derived by the core. Only the fields the core accepts
reach it; the operational band is stored for later checks and not sent yet.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

import structlog
from sqlalchemy import func, select, text, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun import core
from tabayyun.authz.scope import Scope
from tabayyun.db.models import AssetType, Finding, Score, Series, Source
from tabayyun.services.suggestion_values import parse_duration
from tabayyun.services.timeconv import CORE_NS_MAX, CORE_NS_MIN, EPOCH

log = structlog.get_logger()

UPLOADS_SOURCE_NAME = "Uploads"
UNRESOLVED_STATUSES = ("open", "acked")
MAX_METADATA_BYTES = 8 * 1024
# Keys of a series' `metadata` object that hold the site's location in degrees, with their
# ranges (north and east positive; ADR-0022). Both or neither; the core gets them for every run.
LOCATION_KEYS = {"latitude": 90.0, "longitude": 180.0}
# Key of a series' `metadata` object that says which irradiance a W/m² series measures: global
# horizontal, direct normal, diffuse horizontal or in the plane of the array (spec 043).
COMPONENT_KEY = "irradiance_component"
IRRADIANCE_COMPONENTS = ("ghi", "dni", "dhi", "poa")
# Key of a series' `metadata` object that holds the AC capacity of the PV plant a power series
# belongs to, in the series' unit, above 0 (ADR-0023): the clipping check runs on series with it.
CAPACITY_KEY = "ac_capacity"
# Key of a series' `metadata` object that says how the historian compressed the series, in the
# series' unit and in seconds (ADR-0031): `{"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_s": 28800}`.
COMPRESSION_KEY = "compression"
# Key under which the PI Web API connector's metadata import keeps a point's attributes; the
# compression is derived from them when the series has no `compression` key of its own.
PI_KEY = "pi_web_api"
# Key of a series' `metadata` object that says when its asset is idle or in maintenance
# (spec 090, ADR-0037): `{"idle": {"below": 0.5, "min_duration": "10m"}, "maintenance":
# [{"from": "2026-12-01T06:00:00Z", "to": "2026-12-03T18:00:00Z", "note": "seal change"}]}`.
OPERATING_MODES_KEY = "operating_modes"
MAX_MAINTENANCE_WINDOWS = 200
MAX_MAINTENANCE_NOTE = 200
IDLE_MIN_DURATION_DEFAULT = "10m"
# The shortest and the longest `min_duration` of an idle rule: 30 seconds and 30 days.
IDLE_MIN_DURATION_NS = (30 * 10**9, 30 * 86_400 * 10**9)
# An RFC 3339 instant: a date, `T`, a time, an optional fraction and an offset or `Z`.
_INSTANT = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})")
I64_MAX = 2**63 - 1
# Upload form fields that are series facts: saved on the series when a run succeeds.
UPLOAD_METADATA_FIELDS = ("unit", "physical_min", "physical_max")
# Series columns a PATCH may set.
EDITABLE_FIELDS = (
    "name",
    "unit",
    "kind",
    "expected_interval_ns",
    "physical_min",
    "physical_max",
    "operational_min",
    "operational_max",
    "resolution",
    "non_negative",
    "asset_path",
    "metadata",
)
NOT_NULLABLE = frozenset({"name", "kind", "metadata"})
# A PATCH may also set the asset type the series is of (spec 089). Not among the fields
# above: those are what a run hands to the core.
ASSET_TYPE_FIELD = "asset_type_id"


class MetadataError(ValueError):
    """Invalid series metadata; `field` names the offending field for a 422 response."""

    def __init__(self, field: str, message: str) -> None:
        """Keep the field name and the message for the 422 response."""
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


@dataclass(frozen=True)
class SeriesStats:
    """Aggregates shown next to a series: latest score, unresolved findings, runs, and the
    newest score of its corrected layer beside the raw layer scored the same way (spec 036)."""

    latest_score: dict[str, Any] | None
    open_findings: int
    n_runs: int
    last_run_at: datetime | None
    corrected_score: dict[str, Any] | None = None


# Validation


def validate_limits(values: Mapping[str, Any], changed: Sequence[str] = ()) -> None:
    """Check the physical and operational bands of a merged metadata set.

    Raises MetadataError naming a field that was changed when one is involved, so the caller
    sees the field it just sent rather than the stored one.
    """

    def blame(*fields: str) -> str:
        """The first of `fields` the request changed, else the last one."""
        for field in fields:
            if field in changed:
                return field
        return fields[-1]

    pmin, pmax = values.get("physical_min"), values.get("physical_max")
    omin, omax = values.get("operational_min"), values.get("operational_max")
    if pmin is not None and pmax is not None and pmin >= pmax:
        raise MetadataError(blame("physical_max", "physical_min"), "physical_min must be below physical_max")
    if omin is not None and omax is not None and omin >= omax:
        raise MetadataError(
            blame("operational_max", "operational_min"), "operational_min must be below operational_max"
        )
    if omin is not None and pmin is not None and omin < pmin:
        raise MetadataError(blame("operational_min", "physical_min"), "operational band below physical_min")
    if omax is not None and pmax is not None and omax > pmax:
        raise MetadataError(blame("operational_max", "physical_max"), "operational band above physical_max")
    if omin is not None and pmax is not None and omin > pmax:
        raise MetadataError(blame("operational_min", "physical_max"), "operational band above physical_max")
    if omax is not None and pmin is not None and omax < pmin:
        raise MetadataError(blame("operational_max", "physical_min"), "operational band below physical_min")


def validate_metadata_blob(metadata: Any) -> None:
    """`metadata` is a JSON object of at most 8 KiB."""
    if not isinstance(metadata, dict):
        raise MetadataError("metadata", "must be a JSON object")
    if len(json.dumps(metadata, separators=(",", ":")).encode()) > MAX_METADATA_BYTES:
        raise MetadataError("metadata", f"larger than {MAX_METADATA_BYTES} bytes")


def validate_location(metadata: Mapping[str, Any]) -> None:
    """`latitude` and `longitude` of a metadata object: both or neither, numbers, in range.

    Raises MetadataError naming the key (`metadata.latitude` or `metadata.longitude`).
    """
    present = [key for key in LOCATION_KEYS if key in metadata]
    if not present:
        return
    for key, limit in LOCATION_KEYS.items():
        field = f"metadata.{key}"
        if key not in metadata:
            raise MetadataError(field, f"missing: {present[0]} is set, and a location needs both")
        value = metadata[key]
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise MetadataError(field, "must be a number of degrees")
        # Only a float can be infinite or NaN; an integer may be too large to ask (JSON
        # allows 10**400, and `math.isfinite` would raise on it): the range decides.
        if isinstance(value, float) and not math.isfinite(value):
            raise MetadataError(field, "must be a number of degrees")
        if abs(value) > limit:
            raise MetadataError(field, f"must be within -{limit:g}..{limit:g} degrees")


def validate_irradiance_component(metadata: Mapping[str, Any]) -> None:
    """`irradiance_component` of a metadata object, when present: one of the four words.

    Raises MetadataError naming the key (`metadata.irradiance_component`).
    """
    if COMPONENT_KEY in metadata and metadata[COMPONENT_KEY] not in IRRADIANCE_COMPONENTS:
        raise MetadataError(f"metadata.{COMPONENT_KEY}", f"must be one of {', '.join(IRRADIANCE_COMPONENTS)}")


def validate_capacity(metadata: Mapping[str, Any]) -> None:
    """`ac_capacity` of a metadata object, when present: a finite number above 0.

    Raises MetadataError naming the key (`metadata.ac_capacity`).
    """
    if CAPACITY_KEY not in metadata:
        return
    field, value = f"metadata.{CAPACITY_KEY}", metadata[CAPACITY_KEY]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise MetadataError(field, "must be a number above 0")
    try:
        # An integer may be too large for a float (JSON allows 10**400): the core takes floats.
        number = float(value)
    except OverflowError:
        raise MetadataError(field, "must be a number above 0, and not too large for a float") from None
    if not math.isfinite(number) or number <= 0:
        raise MetadataError(field, "must be a number above 0")


def _instant_ns(value: Any) -> int | None:
    """An RFC 3339 instant with an offset as ns since the epoch, exact to the nanosecond; None
    for anything else, and for an instant outside what 64-bit nanoseconds hold."""
    match = _INSTANT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    seconds, fraction, offset = match.groups()
    try:
        parsed = datetime.fromisoformat(seconds + ("+00:00" if offset == "Z" else offset))
        whole = (parsed - EPOCH) // timedelta(seconds=1)
    except (ValueError, OverflowError):  # no such date, or outside the years 1 to 9999
        return None
    # The fraction is read as digits: `fromisoformat` keeps six of them at most.
    ns = whole * 10**9 + int((fraction or "").ljust(9, "0"))
    return ns if CORE_NS_MIN <= ns <= CORE_NS_MAX else None


def _idle_mode(value: Any, field: str) -> core.IdleModeIn:
    """The idle rule of an `operating_modes` object; MetadataError naming the key."""
    if not isinstance(value, dict):
        raise MetadataError(field, "must be an object with below or above, and min_duration")
    for key in value:
        if key not in ("below", "above", "min_duration"):
            raise MetadataError(f"{field}.{key}", "unknown key (below, above and min_duration are known)")
    given = [key for key in ("below", "above") if value.get(key) is not None]
    if len(given) != 1:
        raise MetadataError(field, "needs exactly one of below and above")
    key = given[0]
    threshold = _number(value[key])
    if threshold is None or not math.isfinite(threshold):
        raise MetadataError(f"{field}.{key}", "must be a finite number")
    text_ = value.get("min_duration", IDLE_MIN_DURATION_DEFAULT)
    duration = parse_duration(text_) if isinstance(text_, str) else None
    shortest, longest = IDLE_MIN_DURATION_NS
    if duration is None or not shortest <= duration <= longest:
        raise MetadataError(f"{field}.min_duration", "must be a duration from 30s to 30d, such as 10m")
    return core.IdleModeIn(**{key: threshold}, min_duration_ns=duration)


def _maintenance_window(value: Any, field: str) -> core.MaintenanceWindowIn:
    """One maintenance window of an `operating_modes` object; MetadataError naming the key."""
    if not isinstance(value, dict):
        raise MetadataError(field, "must be an object with from and to")
    for key in value:
        if key not in ("from", "to", "note"):
            raise MetadataError(f"{field}.{key}", "unknown key (from, to and note are known)")
    bounds = []
    for key in ("from", "to"):
        ns = _instant_ns(value.get(key))
        if ns is None:
            raise MetadataError(
                f"{field}.{key}", "must be an RFC 3339 instant with an offset, such as 2026-12-01T06:00:00Z"
            )
        bounds.append(ns)
    if bounds[0] >= bounds[1]:
        raise MetadataError(f"{field}.to", "must be later than from")
    note = value.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > MAX_MAINTENANCE_NOTE):
        raise MetadataError(f"{field}.note", f"must be text of at most {MAX_MAINTENANCE_NOTE} characters")
    return core.MaintenanceWindowIn(from_ns=bounds[0], to_ns=bounds[1])


def _operating_modes(value: Any) -> core.OperatingModesIn | None:
    """The core's form of an `operating_modes` object, None for one that defines nothing;
    MetadataError naming the key that is wrong."""
    field = f"metadata.{OPERATING_MODES_KEY}"
    if not isinstance(value, dict):
        raise MetadataError(field, "must be an object with idle and maintenance")
    for key in value:
        if key not in ("idle", "maintenance"):
            raise MetadataError(f"{field}.{key}", "unknown key (idle and maintenance are known)")
    idle = None if value.get("idle") is None else _idle_mode(value["idle"], f"{field}.idle")
    windows = value.get("maintenance")
    if windows is None:
        windows = []
    if not isinstance(windows, list):
        raise MetadataError(f"{field}.maintenance", "must be a list of windows")
    if len(windows) > MAX_MAINTENANCE_WINDOWS:
        raise MetadataError(f"{field}.maintenance", f"holds at most {MAX_MAINTENANCE_WINDOWS} windows")
    maintenance = [_maintenance_window(w, f"{field}.maintenance[{i}]") for i, w in enumerate(windows)]
    if idle is None and not maintenance:
        return None
    return core.OperatingModesIn(idle=idle, maintenance=maintenance)


def validate_operating_modes(metadata: Mapping[str, Any]) -> None:
    """`operating_modes` of a metadata object, when present (spec 090): an object with the
    keys `idle` and `maintenance` only. `idle` has exactly one of `below` and `above` (a
    finite number) and a `min_duration` from 30s to 30d (default 10m); `maintenance` is a
    list of at most 200 windows `{from, to, note?}` with RFC 3339 instants, `from` before
    `to`, and a note of at most 200 characters.

    Raises MetadataError naming the key (`metadata.operating_modes.idle.below`,
    `metadata.operating_modes.maintenance[3].to`, …).
    """
    if OPERATING_MODES_KEY in metadata:
        _operating_modes(metadata[OPERATING_MODES_KEY])


def operating_modes_of(metadata: Any) -> core.OperatingModesIn | None:
    """The operating modes of a stored metadata object in the core's form, or None when it
    defines none or holds no valid definition (as `location_of`: a stored value that would be
    refused on write is absent, and the series is checked as one without modes)."""
    if not isinstance(metadata, dict) or OPERATING_MODES_KEY not in metadata:
        return None
    try:
        return _operating_modes(metadata[OPERATING_MODES_KEY])
    except MetadataError:
        return None


def capacity_of(metadata: Any) -> float | None:
    """The AC capacity of a stored metadata object, or None when it holds no valid one (as
    `location_of`: a stored value that would be refused on write is absent, and the clipping
    check is skipped as missing metadata rather than the run failed)."""
    if not isinstance(metadata, dict) or CAPACITY_KEY not in metadata:
        return None
    try:
        validate_capacity(metadata)
    except MetadataError:
        return None
    return float(metadata[CAPACITY_KEY])


def _number(value: Any) -> float | None:
    """`value` as a float when it is a JSON number (not a boolean) a float can hold; NaN and
    infinity pass, for the caller to refuse."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value)
    except OverflowError:  # an integer too large for a float (JSON allows 10**400)
        return math.inf


def compression_of(metadata: Any, *, series_id: str | None = None) -> core.CompressionIn | None:
    """How the historian compressed a series, from its stored metadata object (spec 075).

    The key `compression` wins when it is an object: `exc_dev` and `comp_dev` in the series'
    unit, `comp_max_s` in seconds; a key that is no number is ignored. Without it the PI Web
    API connector's point attributes are read (`metadata.pi_web_api`): `excdev`, `compdev`,
    `compmax` in seconds; `compressing` 0 or false means the archive does not compress, and
    only the interface's dead band remains. The percent attributes are not used (they refer
    to the point's span).

    A value the core would refuse (not finite, a negative deviation, a `comp_max` that is not
    above 0 or too long for nanoseconds in 64 bits) is dropped on its own and logged as
    `series.compression_ignored`: a run never fails on this metadata. None when nothing is left.
    """
    if not isinstance(metadata, dict):
        return None
    own, pi = metadata.get(COMPRESSION_KEY), metadata.get(PI_KEY)
    if isinstance(own, dict):
        source = COMPRESSION_KEY
        exc_dev, comp_dev, comp_max_s = own.get("exc_dev"), own.get("comp_dev"), own.get("comp_max_s")
    elif isinstance(pi, dict):
        source = PI_KEY
        compressing = pi.get("compressing")
        # PI gives 0 or 1; anything else (a missing attribute too) leaves the archive compressing.
        off = isinstance(compressing, bool | int | float) and compressing == 0
        exc_dev = pi.get("excdev")
        comp_dev, comp_max_s = (None, None) if off else (pi.get("compdev"), pi.get("compmax"))
    else:
        return None

    def ignored(key: str, value: float, reason: str) -> None:
        log.warning(
            "series.compression_ignored",
            series_id=series_id,
            source=source,
            key=key,
            value=value,
            reason=reason,
        )

    def deviation(key: str, value: Any) -> float | None:
        number = _number(value)
        if number is None:
            return None
        if not math.isfinite(number) or number < 0:
            ignored(key, number, "must be a finite number of 0 or above")
            return None
        return number

    def comp_max_ns(value: Any) -> int | None:
        seconds = _number(value)
        if seconds is None:
            return None
        scaled = seconds * 1e9
        if not math.isfinite(scaled) or not 0 < round(scaled) <= I64_MAX:
            ignored("comp_max", seconds, "must be above 0 seconds and fit in 64-bit nanoseconds")
            return None
        return round(scaled)

    found = core.CompressionIn(
        exc_dev=deviation("exc_dev", exc_dev),
        comp_dev=deviation("comp_dev", comp_dev),
        comp_max_ns=comp_max_ns(comp_max_s),
    )
    if found.exc_dev is None and found.comp_dev is None and found.comp_max_ns is None:
        return None
    return found


def irradiance_component_of(metadata: Any) -> core.IrradianceComponent | None:
    """The irradiance component of a stored metadata object, or None when it names no valid one
    (as `location_of`: stored objects are not trusted to be valid)."""
    value = metadata.get(COMPONENT_KEY) if isinstance(metadata, dict) else None
    if isinstance(value, str) and value in IRRADIANCE_COMPONENTS:
        return cast("core.IrradianceComponent", value)
    return None


def location_of(metadata: Any) -> tuple[float, float] | None:
    """`(latitude, longitude)` of a stored metadata object, or None when it holds no valid one.

    Stored objects are not trusted to be valid (rows older than the validation exist): a
    location that would be refused on write is no location, and the checks that need one are
    skipped rather than the run failed.
    """
    if not isinstance(metadata, dict) or not any(key in metadata for key in LOCATION_KEYS):
        return None
    try:
        validate_location(metadata)
    except MetadataError:
        return None
    return float(metadata["latitude"]), float(metadata["longitude"])


def _values(series: Series | None) -> dict[str, Any]:
    """Editable fields of a stored series as a dict (empty when there is none)."""
    if series is None:
        return {}
    return {f: getattr(series, "metadata_" if f == "metadata" else f) for f in EDITABLE_FIELDS}


# Upload series (worker and request paths)


async def uploads_source_id(session: AsyncSession, scope: Scope) -> uuid.UUID | None:
    """Id of the workspace's Uploads source, or None before the first upload."""
    stmt = select(Source.id).where(
        Source.workspace_id == scope.workspace_id, Source.name == UPLOADS_SOURCE_NAME
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def find_upload_series(session: AsyncSession, scope: Scope, external_id: str) -> Series | None:
    """The stored upload series with this external id, without creating anything."""
    source_id = await uploads_source_id(session, scope)
    if source_id is None:
        return None
    stmt = select(Series).where(Series.source_id == source_id, Series.external_id == external_id)
    return (await session.execute(stmt)).scalar_one_or_none()


def upload_overrides(
    unit: str | None, physical_min: float | None, physical_max: float | None
) -> dict[str, Any]:
    """The metadata an upload states: only the fields it actually passed."""
    passed = {"unit": unit, "physical_min": physical_min, "physical_max": physical_max}
    return {k: v for k, v in passed.items() if v is not None}


def merged_for_run(stored: Series | None, overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Stored metadata with the upload's values on top; raises MetadataError when invalid."""
    values = {**_values(stored), **overrides}
    validate_limits(values, changed=list(overrides))
    return values


def meta_for_core(external_id: str, values: Mapping[str, Any]) -> core.SeriesMetaIn:
    """The core's series metadata from merged values; absent fields are derived by the core.

    The site's location comes from the keys `latitude` and `longitude` of the series'
    `metadata` object (ADR-0022), the irradiance component from its key `irradiance_component`,
    the plant's AC capacity from its key `ac_capacity` (ADR-0023), the historian's compression
    from its key `compression` or the PI connector's point attributes (ADR-0031), the
    operating modes from its key `operating_modes` (ADR-0037).
    """
    latitude, longitude = location_of(values.get("metadata")) or (None, None)
    return core.SeriesMetaIn(
        id=external_id,
        name=values.get("name") or external_id,
        unit=values.get("unit"),
        kind=values.get("kind") or "measurement",
        expected_interval_ns=values.get("expected_interval_ns"),
        physical_min=values.get("physical_min"),
        physical_max=values.get("physical_max"),
        resolution=values.get("resolution"),
        non_negative=values.get("non_negative"),
        latitude=latitude,
        longitude=longitude,
        irradiance_component=irradiance_component_of(values.get("metadata")),
        ac_capacity=capacity_of(values.get("metadata")),
        compression=compression_of(values.get("metadata"), series_id=external_id),
        operating_modes=operating_modes_of(values.get("metadata")),
    )


async def lock_source_for_new_series(session: AsyncSession, source_id: uuid.UUID) -> None:
    """Take the source's row lock that a new series of the source needs, until the caller's
    transaction ends. Every path that inserts a series calls this first, and only when it is
    about to insert one.

    A publication into a historian (spec 085) holds the source's row `FOR SHARE` from its
    check that the tag it writes is no series' external id until the write is over. This
    lock (`FOR NO KEY UPDATE`) waits for that one, so a series cannot be registered on a tag
    while it is being written; the next publication to that tag then finds the series and
    is refused. It is the weakest lock that conflicts with `FOR SHARE`: it does not block the
    `FOR KEY SHARE` that foreign keys to the source take, so rows that reference the source
    (fetches, files, other series' checks) are inserted as before.
    """
    await session.execute(select(Source.id).where(Source.id == source_id).with_for_update(key_share=True))


# Held shared by a publication into a historian, exclusively by the creation of a source.
_SOURCES_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
_SOURCES_SHARED = text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key, 0))")


def _sources_key(workspace_id: uuid.UUID, source_type: str) -> dict[str, str]:
    return {"key": f"sources:{workspace_id}:{source_type}"}


async def lock_for_new_source(session: AsyncSession, workspace_id: uuid.UUID, source_type: str) -> None:
    """Called before a source of a type that can be written is inserted: waits for the
    publications that are checking or writing against the workspace's sources of that type
    (spec 085), which could not lock a row that did not exist yet."""
    await session.execute(_SOURCES_LOCK, _sources_key(workspace_id, source_type))


async def lock_sources_for_publication(
    session: AsyncSession, org_id: uuid.UUID, workspace_id: uuid.UUID, source_type: str
) -> list[uuid.UUID]:
    """Hold the workspace's sources of the type as they are until the caller's transaction
    ends: no new one (the shared side of `lock_for_new_source`), and every row `FOR SHARE`,
    taken in the order of their ids, so that no series is registered on any of them
    (`lock_source_for_new_series`) and none is changed. The ids, in that order."""
    await session.execute(_SOURCES_SHARED, _sources_key(workspace_id, source_type))
    stmt = (
        select(Source.id)
        .where(Source.org_id == org_id, Source.workspace_id == workspace_id, Source.type == source_type)
        .order_by(Source.id)
        .with_for_update(read=True)
    )
    return list((await session.execute(stmt)).scalars())


async def upsert_upload_series(
    session: AsyncSession, scope: Scope, external_id: str, overrides: Mapping[str, Any], *, now: datetime
) -> Series:
    """Create the Uploads source and the series on first use, then save the upload's metadata.

    Both inserts use ON CONFLICT DO NOTHING so concurrent runs of a new series cannot fail on
    the unique constraints. Raises MetadataError when the upload's limits no longer fit the
    stored series (it was patched while the core ran); the caller fails the run.
    """
    await session.execute(
        pg_insert(Source)
        .values(
            id=uuid.uuid4(),
            org_id=scope.org_id,
            workspace_id=scope.workspace_id,
            type="upload",
            name=UPLOADS_SOURCE_NAME,
            config={},
            health={},
        )
        .on_conflict_do_nothing(index_elements=["workspace_id", "name"])
    )
    source_id = await uploads_source_id(session, scope)
    known = select(Series.id).where(Series.source_id == source_id, Series.external_id == external_id)
    if source_id is not None and (await session.execute(known)).first() is None:
        await lock_source_for_new_series(session, source_id)
    await session.execute(
        pg_insert(Series)
        .values(
            id=uuid.uuid4(),
            org_id=scope.org_id,
            workspace_id=scope.workspace_id,
            source_id=source_id,
            external_id=external_id,
            name=external_id,
            metadata_={},
        )
        .on_conflict_do_nothing(index_elements=["source_id", "external_id"])
    )
    stmt = (
        select(Series)
        .where(Series.source_id == source_id, Series.external_id == external_id)
        .with_for_update()
    )
    series = (await session.execute(stmt)).scalar_one()
    # The series may have been patched while the core ran: check the result on the locked row.
    validate_limits({**_values(series), **overrides}, changed=list(overrides))
    changed = {k: v for k, v in overrides.items() if getattr(series, k) != v}
    if changed:
        for key, value in changed.items():
            setattr(series, key, value)
        series.updated_at = now
        await session.flush()
        log.info("series.metadata_saved", series_id=str(series.id), fields=sorted(changed))
    return series


# Reads


async def list_sources(session: AsyncSession, scope: Scope) -> list[tuple[Source, int]]:
    """Sources of the workspace with their series counts, by name."""
    n_series = select(func.count()).select_from(Series).where(Series.source_id == Source.id).scalar_subquery()
    stmt = (
        select(Source, n_series)
        .where(Source.workspace_id == scope.workspace_id)
        .order_by(Source.name, Source.id)
    )
    return [(source, int(count)) for source, count in (await session.execute(stmt)).all()]


async def get_series(session: AsyncSession, scope: Scope, series_id: uuid.UUID) -> Series | None:
    """The series in the scope's workspace, or None."""
    stmt = select(Series).where(Series.id == series_id, Series.workspace_id == scope.workspace_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def series_stats(
    session: AsyncSession, series_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, SeriesStats]:
    """Latest raw-layer score, unresolved findings, run count and last run per series."""
    if not series_ids:
        return {}
    latest = (
        select(Score.series_id, Score.overall, Score.computed_at)
        .where(Score.series_id.in_(series_ids), Score.layer == "raw")
        .ext(distinct_on(Score.series_id))
        .order_by(Score.series_id, Score.computed_at.desc())
    )
    runs = (
        select(Score.series_id, func.count(func.distinct(Score.run_id)), func.max(Score.computed_at))
        # A corrected layer's score names its run too and is newer than it: runs are raw rows.
        .where(Score.series_id.in_(series_ids), Score.layer == "raw")
        .group_by(Score.series_id)
    )
    corrected = (
        select(Score.series_id, Score.overall, Score.computed_at, Score.baseline)
        .where(Score.series_id.in_(series_ids), Score.layer == "corrected")
        .ext(distinct_on(Score.series_id))
        .order_by(Score.series_id, Score.computed_at.desc())
    )
    findings = (
        select(Finding.series_id, func.count())
        .where(Finding.series_id.in_(series_ids), Finding.status.in_(UNRESOLVED_STATUSES))
        .group_by(Finding.series_id)
    )
    scores = {
        sid: {"overall": overall, "computed_at": at} for sid, overall, at in await session.execute(latest)
    }
    run_rows = {sid: (int(n), last) for sid, n, last in await session.execute(runs)}
    open_counts = {sid: int(n) for sid, n in await session.execute(findings)}
    pairs = {
        sid: corrected_score(overall, at, baseline)
        for sid, overall, at, baseline in await session.execute(corrected)
    }
    return {
        sid: SeriesStats(
            latest_score=scores.get(sid),
            open_findings=open_counts.get(sid, 0),
            n_runs=run_rows.get(sid, (0, None))[0],
            last_run_at=run_rows.get(sid, (0, None))[1],
            corrected_score=pairs.get(sid),
        )
        for sid in series_ids
    }


def corrected_score(
    overall: float, computed_at: datetime, baseline: Mapping[str, Any] | None
) -> dict[str, Any]:
    """A corrected layer's score as the series shows it: its number and version, and the raw
    layer's number scored the same way."""
    base = baseline or {}
    return {
        "overall": overall,
        "computed_at": computed_at,
        "version": base.get("version"),
        "raw": {"overall": base.get("overall")},
    }


def encode_name_cursor(series: Series) -> str:
    """Opaque keyset cursor over `(name, id)`."""
    return base64.urlsafe_b64encode(json.dumps([series.name, str(series.id)]).encode()).decode()


def decode_name_cursor(cursor: str) -> tuple[str, uuid.UUID]:
    """Inverse of `encode_name_cursor`; raises ValueError("invalid cursor")."""
    try:
        name, series_id = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        if not isinstance(name, str):
            raise ValueError("name is not a string")
        return name, uuid.UUID(series_id)
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValueError("invalid cursor") from exc


def _like_pattern(q: str) -> str:
    """ILIKE pattern matching `q` anywhere, with `%`, `_` and `\\` taken literally."""
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def list_series(
    session: AsyncSession,
    scope: Scope,
    *,
    q: str | None,
    source_id: uuid.UUID | None,
    kind: str | None,
    limit: int,
    cursor: str | None,
    unit: str | None = None,
    score_max: float | None = None,
    asset_type_id: uuid.UUID | None = None,
) -> tuple[list[Series], str | None]:
    """Series by name, keyset-paginated on `(name, id)`; `q` matches name or external id, `unit`
    the unit ignoring case, `score_max` the latest raw overall score (spec 024),
    `asset_type_id` the asset type the series is of (spec 089)."""
    stmt = select(Series).where(Series.workspace_id == scope.workspace_id)
    if asset_type_id is not None:
        stmt = stmt.where(Series.asset_type_id == asset_type_id)
    if unit is not None:
        stmt = stmt.where(func.lower(Series.unit) == unit.strip().lower())
    if score_max is not None:
        latest = (
            select(Score.series_id, Score.overall)
            .where(Score.layer == "raw")
            .ext(distinct_on(Score.series_id))
            .order_by(Score.series_id, Score.computed_at.desc())
            .subquery()
        )
        stmt = stmt.join(latest, latest.c.series_id == Series.id).where(latest.c.overall <= score_max)
    if q:
        pattern = _like_pattern(q)
        stmt = stmt.where(
            Series.name.ilike(pattern, escape="\\") | Series.external_id.ilike(pattern, escape="\\")
        )
    if source_id is not None:
        stmt = stmt.where(Series.source_id == source_id)
    if kind is not None:
        stmt = stmt.where(Series.kind == kind)
    if cursor:
        name, series_id = decode_name_cursor(cursor)
        stmt = stmt.where(tuple_(Series.name, Series.id) > (name, series_id))
    stmt = stmt.order_by(Series.name, Series.id).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    next_cursor = encode_name_cursor(rows[limit - 1]) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def list_units(session: AsyncSession, scope: Scope) -> list[tuple[str, int]]:
    """The workspace's distinct non-empty units with their series counts, most used first.

    Units are grouped ignoring case, as the `unit` filter matches them; each group is named by
    one of its spellings."""
    key = func.lower(Series.unit)
    count = func.count()
    stmt = (
        select(func.min(Series.unit), count)
        .where(Series.workspace_id == scope.workspace_id, Series.unit.is_not(None), Series.unit != "")
        .group_by(key)
        .order_by(count.desc(), key)
    )
    return [(str(unit), int(n)) for unit, n in (await session.execute(stmt))]


# Updates


async def patch_series(
    session: AsyncSession, scope: Scope, series_id: uuid.UUID, changes: Mapping[str, Any], *, now: datetime
) -> tuple[Series, uuid.UUID | None] | None:
    """Apply a partial update after validating the merged result; None when not found.
    Returns the series and the asset type it was of before, read under the row's lock.
    `asset_type_id` (spec 089) names an asset type of the workspace, or null for none; an id
    that is no asset type of the workspace is a MetadataError.

    A change of the series' operating modes (spec 090) makes its baseline due: the scheduler's
    next tick claims the series first, and the new baseline holds the profiles of the modes as
    they are defined now."""
    if changes.get(ASSET_TYPE_FIELD) is not None:
        # Before the series' row, as every change of an asset type takes its locks: the type
        # must stay while the series takes it.
        known = await session.scalar(
            select(AssetType.id)
            .where(AssetType.id == changes[ASSET_TYPE_FIELD], AssetType.workspace_id == scope.workspace_id)
            .with_for_update(read=True, key_share=True)
        )
        if known is None:
            raise MetadataError(ASSET_TYPE_FIELD, "no such asset type in this workspace")
    stmt = (
        select(Series)
        .where(Series.id == series_id, Series.workspace_id == scope.workspace_id)
        .with_for_update()
        # The row as it is under the lock, whatever the session loaded before.
        .execution_options(populate_existing=True)
    )
    series = (await session.execute(stmt)).scalar_one_or_none()
    if series is None:
        return None
    before = series.asset_type_id
    for field in changes:
        if field not in EDITABLE_FIELDS and field != ASSET_TYPE_FIELD:
            raise MetadataError(field, "not an editable field")
        if field in NOT_NULLABLE and changes[field] is None:
            raise MetadataError(field, "cannot be null")
    if "metadata" in changes:
        validate_metadata_blob(changes["metadata"])
        validate_location(changes["metadata"])
        validate_irradiance_component(changes["metadata"])
        validate_capacity(changes["metadata"])
        validate_operating_modes(changes["metadata"])
    limits = {f: v for f, v in changes.items() if f != ASSET_TYPE_FIELD}
    validate_limits({**_values(series), **limits}, changed=list(limits))
    modes_before = operating_modes_of(series.metadata_)
    modes_after = operating_modes_of(changes["metadata"]) if "metadata" in changes else modes_before
    interval_after = changes.get("expected_interval_ns", series.expected_interval_ns)
    # The interval decides where a gap ends an idle stretch, so it is part of the modes.
    if modes_after != modes_before or (
        modes_after is not None and interval_after != series.expected_interval_ns
    ):
        series.baseline_checked_at = None
    for field, value in changes.items():
        setattr(series, "metadata_" if field == "metadata" else field, value)
    series.updated_at = now
    await session.flush()
    log.info("series.patched", series_id=str(series_id), fields=sorted(changes))
    return series, before
