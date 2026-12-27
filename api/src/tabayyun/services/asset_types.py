"""Asset types (spec 089, ADR-0036): kinds of series of a workspace with thresholds.

An asset type ("Centrifugal pump, discharge pressure") carries values for parameters of
single-series checks, `{"<check id>": {"<param>": value}}`. A series is of at most one asset
type. A suite run lays the type's values under the suite's own for every series of the type
(`suite_rules.decide`): a rule of the suite that matches the series, then the suite's check,
then the asset type, then the core.

A run takes a snapshot: `snapshot` writes the thresholds of the asset types of the dataset's
series into the run's checks as `templates`, and the run and every re-scoring of it resolve
from there. `live` does the same for a suite as it is now, for the answer to "which value
applies to this series" and for threshold suggestions.

The first half of this module is pure (validation, the templates of a list of checks); the
second runs in the caller's transaction. This module must not import `suites`: the dataset
runs that `suites` starts take their snapshot here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun import core
from tabayyun.authz.scope import Scope
from tabayyun.db.models import (
    ASSET_TYPE_DESCRIPTION_MAX,
    ASSET_TYPE_NAME_MAX,
    AssetType,
    DatasetSeries,
    Series,
    Workspace,
)
from tabayyun.plugins.manifest import validate_params
from tabayyun.plugins.registry import Registry
from tabayyun.services import suite_rules
from tabayyun.services.admin.errors import ConflictError, InvalidError, NotFoundError

log = structlog.get_logger()

MAX_ASSET_TYPES = 200
MAX_CHECKS = 60
MAX_SERIES_PER_REQUEST = 1000
SERIES_SCOPE = "series"
NAME_INDEX = "uq_asset_types_workspace_id_lower_name"
NO_PLUGINS = Registry()


class ThresholdsError(InvalidError):
    """Thresholds the request must change (422 `invalid_thresholds`). `place` is where in the
    asset type's JSON (`thresholds[tby.spikes].t`), `message` what is wrong there."""

    def __init__(self, place: str, message: str) -> None:
        super().__init__("invalid_thresholds")
        self.place = place
        self.message = message


# Validation (pure)


def clean_name(name: object) -> str:
    """The trimmed name, 1 to 100 characters, without a NUL character;
    InvalidError("invalid_name") otherwise."""
    if not isinstance(name, str) or "\x00" in name:
        raise InvalidError("invalid_name")
    cleaned = name.strip()
    if not 1 <= len(cleaned) <= ASSET_TYPE_NAME_MAX:
        raise InvalidError("invalid_name")
    return cleaned


def clean_description(description: object) -> str | None:
    """The trimmed description, at most 500 characters; an empty one is none.
    InvalidError("invalid_description") otherwise."""
    if description is None:
        return None
    if not isinstance(description, str) or "\x00" in description:
        raise InvalidError("invalid_description")
    cleaned = description.strip()
    if len(cleaned) > ASSET_TYPE_DESCRIPTION_MAX:
        raise InvalidError("invalid_description")
    return cleaned or None


def catalogue(plugins: Registry = NO_PLUGINS) -> dict[str, dict[str, Any]]:
    """The checks by id: the core's, then those of the installed plugins."""
    known = {c["id"]: c for c in core.check_catalogue()}
    known.update({c["id"]: c for c in plugins.catalogue()})
    return known


def validate_thresholds(raw: object, plugins: Registry = NO_PLUGINS) -> dict[str, dict[str, Any]]:
    """An asset type's thresholds as they are stored: at most 60 checks, each a single-series
    check of the catalogue with parameters it has and accepts (validated like the `params` of
    a suite rule, spec 047, over the check's defaults). A check without parameters is left
    out.

    Raises:
        ThresholdsError: the first thing that is wrong, with its place.
    """
    if not isinstance(raw, dict):
        raise ThresholdsError("thresholds", "must be an object of checks by id")
    if len(raw) > MAX_CHECKS:
        raise ThresholdsError("thresholds", f"must name at most {MAX_CHECKS} checks")
    known = catalogue(plugins)
    stored: dict[str, dict[str, Any]] = {}
    for check_id, params in raw.items():
        shown = str(check_id)[:128]
        place = f"thresholds[{shown}]"
        info = known.get(check_id) if isinstance(check_id, str) else None
        if info is None:
            raise ThresholdsError(place, f"unknown check `{shown}`")
        if info.get("scope") != SERIES_SCOPE:
            raise ThresholdsError(place, "a check across the series of a group takes no asset type")
        try:
            params = suite_rules.storable_params(params, place)
        except suite_rules.RuleError as exc:
            raise ThresholdsError(exc.place, exc.message) from exc
        if not params:
            continue
        unknown = sorted(set(params) - set(info["defaults"]))
        if unknown:
            name = unknown[0][:64]
            raise ThresholdsError(f"{place}.{name}", f"`{shown}` has no parameter `{name}`")
        found = plugins.find(check_id)
        try:
            if found is not None:
                validate_params(found[1], params)
            else:
                core.validate_configs([{"id": check_id, "params": params}])
        except ValueError as exc:  # the core's refusal, or a ParamError of the manifest
            raise ThresholdsError(place, str(exc)) from exc
        stored[check_id] = params
    return stored


def with_templates(checks: Sequence[Mapping[str, Any]], types: Iterable[AssetType]) -> list[dict[str, Any]]:
    """The checks, each with the thresholds the given asset types have for it as `templates`:
    `{"<asset type id>": {"name", "version", "params"}}`. A check no type has thresholds for
    is returned without the key, and what a check carried under it before is dropped: the
    templates are the server's. Of a built-in check only the parameters it has today are
    taken, so a threshold stored for a parameter a later core dropped cannot fail a run."""
    builtin = {c["id"]: c["defaults"] for c in core.check_catalogue()}
    listed = sorted(types, key=lambda t: str(t.id))
    out: list[dict[str, Any]] = []
    for check in checks:
        item = {key: value for key, value in check.items() if key != "templates"}
        templates: dict[str, dict[str, Any]] = {}
        for asset_type in listed:
            params = (asset_type.thresholds or {}).get(check["id"]) or {}
            if check["id"] in builtin:
                params = {k: v for k, v in params.items() if k in builtin[check["id"]]}
            if params:
                templates[str(asset_type.id)] = {
                    "name": asset_type.name,
                    "version": asset_type.version,
                    "params": dict(params),
                }
        if templates:
            item["templates"] = templates
        out.append(item)
    return out


def to_dict(asset_type: AssetType, series: int) -> dict[str, Any]:
    """An asset type as the API returns it; `series` is the number of series of the type."""
    return {
        "id": str(asset_type.id),
        "name": asset_type.name,
        "description": asset_type.description,
        "thresholds": asset_type.thresholds,
        "version": asset_type.version,
        "series": series,
        "created_at": asset_type.created_at,
        "updated_at": asset_type.updated_at,
    }


# Reads


async def list_types(session: AsyncSession, scope: Scope) -> list[tuple[AssetType, int]]:
    """The workspace's asset types by name, each with the number of its series."""
    counted = (
        select(Series.asset_type_id, func.count().label("n"))
        .where(Series.workspace_id == scope.workspace_id, Series.asset_type_id.isnot(None))
        .group_by(Series.asset_type_id)
        .subquery()
    )
    rows = await session.execute(
        select(AssetType, func.coalesce(counted.c.n, 0))
        .outerjoin(counted, counted.c.asset_type_id == AssetType.id)
        .where(AssetType.org_id == scope.org_id, AssetType.workspace_id == scope.workspace_id)
        .order_by(func.lower(AssetType.name), AssetType.id)
    )
    return [(asset_type, int(n)) for asset_type, n in rows]


async def get_type(
    session: AsyncSession, scope: Scope, type_id: uuid.UUID, *, lock: bool = False
) -> AssetType:
    """The asset type of this workspace; NotFoundError for any other id. With `lock` its row
    is held for a change until the transaction ends (two changes made at once then follow
    each other), without keeping a series from naming it meanwhile."""
    stmt = select(AssetType).where(
        AssetType.id == type_id,
        AssetType.org_id == scope.org_id,
        AssetType.workspace_id == scope.workspace_id,
    )
    if lock:
        # FOR NO KEY UPDATE: a series row that takes this type only needs the key to stay.
        stmt = stmt.with_for_update(key_share=True).execution_options(populate_existing=True)
    asset_type: AssetType | None = await session.scalar(stmt)
    if asset_type is None:
        raise NotFoundError
    return asset_type


async def series_count(session: AsyncSession, asset_type: AssetType) -> int:
    """How many series are of the type."""
    n = await session.scalar(
        select(func.count())
        .select_from(Series)
        .where(Series.asset_type_id == asset_type.id, Series.workspace_id == asset_type.workspace_id)
    )
    return int(n or 0)


async def names(session: AsyncSession, type_ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    """The names of the asset types, by id."""
    wanted = {type_id for type_id in type_ids if type_id is not None}
    if not wanted:
        return {}
    rows = await session.execute(select(AssetType.id, AssetType.name).where(AssetType.id.in_(wanted)))
    return {type_id: name for type_id, name in rows}


async def snapshot(
    session: AsyncSession, scope: Scope, dataset_id: uuid.UUID, checks: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """A suite's checks as a run of the dataset stores them (spec 089, behaviour 2): each
    with the thresholds of the asset types that at least one series of the dataset is of."""
    of_dataset = (
        select(Series.asset_type_id)
        .join(DatasetSeries, DatasetSeries.series_id == Series.id)
        .where(DatasetSeries.dataset_id == dataset_id, Series.asset_type_id.isnot(None))
    )
    types = await session.scalars(
        select(AssetType).where(AssetType.workspace_id == scope.workspace_id, AssetType.id.in_(of_dataset))
    )
    return with_templates(checks, list(types))


async def live(
    session: AsyncSession, scope: Scope, checks: Sequence[Mapping[str, Any]], series: Series
) -> list[dict[str, Any]]:
    """A suite's checks with the thresholds of the series' asset type as it is now: what the
    suite's next run resolves for that series."""
    if series.asset_type_id is None:
        return with_templates(checks, [])
    asset_type = await session.scalar(
        select(AssetType).where(
            AssetType.id == series.asset_type_id, AssetType.workspace_id == scope.workspace_id
        )
    )
    return with_templates(checks, [] if asset_type is None else [asset_type])


# Changes


async def _lock_workspace(session: AsyncSession, scope: Scope) -> None:
    """Hold the workspace's row until the transaction ends, so that two asset types made at
    once see each other (the limit)."""
    found = await session.scalar(
        select(Workspace.id)
        .where(Workspace.id == scope.workspace_id, Workspace.org_id == scope.org_id)
        .with_for_update()
    )
    if found is None:
        raise NotFoundError


async def _name_free(session: AsyncSession, scope: Scope, name: str, *, besides: uuid.UUID | None) -> None:
    """InvalidError("name_taken") when another asset type of the workspace has the name,
    whatever the case."""
    stmt = select(AssetType.id).where(
        AssetType.workspace_id == scope.workspace_id, func.lower(AssetType.name) == func.lower(name)
    )
    if besides is not None:
        stmt = stmt.where(AssetType.id != besides)
    if await session.scalar(stmt) is not None:
        raise InvalidError("name_taken")


async def _flush(session: AsyncSession) -> None:
    """Flush; the unique index on the name (a change made at the same time) is `name_taken`."""
    try:
        await session.flush()
    except IntegrityError as exc:
        if NAME_INDEX in str(exc.orig):
            raise InvalidError("name_taken") from exc
        raise


async def create_type(
    session: AsyncSession,
    scope: Scope,
    *,
    name: str,
    description: str | None,
    thresholds: object,
    user_id: uuid.UUID | None,
    now: datetime,
    plugins: Registry = NO_PLUGINS,
) -> AssetType:
    """Validate and store a new asset type in the caller's transaction.

    Raises:
        InvalidError: `invalid_name`, `invalid_description`, `name_taken`, `too_many`, or a
            ThresholdsError (`invalid_thresholds`).
    """
    name = clean_name(name)
    description = clean_description(description)
    stored = validate_thresholds({} if thresholds is None else thresholds, plugins)
    await _lock_workspace(session, scope)
    count = await session.scalar(
        select(func.count()).select_from(AssetType).where(AssetType.workspace_id == scope.workspace_id)
    )
    if int(count or 0) >= MAX_ASSET_TYPES:
        raise InvalidError("too_many")
    await _name_free(session, scope, name, besides=None)
    asset_type = AssetType(
        id=uuid.uuid4(),
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        name=name,
        description=description,
        thresholds=stored,
        version=1,
        created_at=now,
        updated_at=now,
        updated_by=user_id,
    )
    session.add(asset_type)
    await _flush(session)
    log.info("asset_type.created", asset_type_id=str(asset_type.id), n_checks=len(stored))
    return asset_type


async def patch_type(
    session: AsyncSession,
    scope: Scope,
    type_id: uuid.UUID,
    changes: Mapping[str, Any],
    *,
    user_id: uuid.UUID | None,
    now: datetime,
    plugins: Registry = NO_PLUGINS,
) -> tuple[AssetType, dict[str, Any]]:
    """Apply the fields the request sent (`changes` holds only those), the row locked for
    the change. `thresholds` replaces the stored object as a whole; `version` goes up by one
    when they differ from the stored ones. Returns the asset type and what changed, for the
    audit log.

    `changes["version"]`, when sent with `thresholds`, is the version the caller's copy of
    them had: the whole object is replaced, so a copy another change has overtaken is refused
    instead of undoing that change.

    Raises:
        NotFoundError: no such asset type in the workspace.
        InvalidError: as `create_type`.
        ConflictError: `version_conflict`, the thresholds changed since the caller read them.
    """
    # Everything is validated before anything is changed: a refusal leaves the row as it was.
    name = clean_name(changes["name"]) if "name" in changes else None
    description = clean_description(changes["description"]) if "description" in changes else None
    stored = validate_thresholds(changes["thresholds"], plugins) if "thresholds" in changes else None
    asset_type = await get_type(session, scope, type_id, lock=True)
    expected = changes.get("version")
    if stored is not None and expected is not None and expected != asset_type.version:
        raise ConflictError("version_conflict")
    changed: dict[str, Any] = {}
    if name is not None and name != asset_type.name:
        await _name_free(session, scope, name, besides=asset_type.id)
        changed["name"] = [asset_type.name, name]
        asset_type.name = name
    if "description" in changes and description != asset_type.description:
        changed["description"] = "changed"
        asset_type.description = description
    if stored is not None and stored != asset_type.thresholds:
        changed["thresholds"] = sorted(set(stored) | set(asset_type.thresholds or {}))
        changed["version"] = [asset_type.version, asset_type.version + 1]
        asset_type.thresholds = stored
        asset_type.version += 1
    if changed:
        asset_type.updated_at = now
        asset_type.updated_by = user_id
        await _flush(session)
        log.info("asset_type.updated", asset_type_id=str(asset_type.id), fields=sorted(changed))
    return asset_type, changed


async def delete_type(session: AsyncSession, scope: Scope, type_id: uuid.UUID) -> tuple[AssetType, int]:
    """Delete the asset type; its series have none afterwards (`ON DELETE SET NULL`). Returns
    the deleted row and how many series were of the type.

    Raises:
        NotFoundError: no such asset type in the workspace.
    """
    asset_type = await get_type(session, scope, type_id, lock=True)
    n = await series_count(session, asset_type)
    await session.delete(asset_type)
    await session.flush()
    log.info("asset_type.deleted", asset_type_id=str(type_id), series=n)
    return asset_type, n


async def _locked_series(
    session: AsyncSession, scope: Scope, series_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """The asset type of each of the workspace's series among `series_ids`, their rows locked
    in id order (so that two requests naming the same series never wait for each other).

    Raises:
        NotFoundError: `series_not_found`, an id is not a series of the workspace.
    """
    wanted = set(series_ids)
    rows = await session.execute(
        select(Series.id, Series.asset_type_id)
        .where(Series.id.in_(wanted), Series.workspace_id == scope.workspace_id)
        .order_by(Series.id)
        .with_for_update(of=Series)
    )
    found = {series_id: type_id for series_id, type_id in rows}
    if len(found) != len(wanted):
        raise NotFoundError("series_not_found")
    return found


async def assign(
    session: AsyncSession, scope: Scope, type_id: uuid.UUID, series_ids: Sequence[uuid.UUID], *, now: datetime
) -> tuple[AssetType, int, int]:
    """Make the series be of this asset type, whatever they were before; all or none.
    Returns the asset type, how many series it was given (those already of it included) and
    how many of them were not of it before.

    Raises:
        NotFoundError: no such asset type, or `series_not_found` for an id that is not a
            series of the workspace (nothing is assigned then).
    """
    asset_type = await get_type(session, scope, type_id, lock=True)
    found = await _locked_series(session, scope, series_ids)
    await session.execute(
        update(Series)
        .where(Series.id.in_(list(found)), Series.workspace_id == scope.workspace_id)
        .values(asset_type_id=asset_type.id, updated_at=now)
    )
    new = sum(1 for of in found.values() if of != asset_type.id)
    log.info("asset_type.assigned", asset_type_id=str(type_id), series=len(found), new=new)
    return asset_type, len(found), new


async def unassign(
    session: AsyncSession, scope: Scope, type_id: uuid.UUID, series_ids: Sequence[uuid.UUID], *, now: datetime
) -> tuple[AssetType, int]:
    """Take the asset type from those of the series that are of it; the others are left as
    they are. Returns the asset type and how many series lost it.

    Raises:
        NotFoundError: as `assign`.
    """
    asset_type = await get_type(session, scope, type_id, lock=True)
    found = await _locked_series(session, scope, series_ids)
    mine = [series_id for series_id, of in found.items() if of == asset_type.id]
    if mine:
        await session.execute(
            update(Series)
            .where(Series.id.in_(mine), Series.workspace_id == scope.workspace_id)
            .values(asset_type_id=None, updated_at=now)
        )
    log.info("asset_type.unassigned", asset_type_id=str(type_id), series=len(mine))
    return asset_type, len(mine)
