"""Asset type endpoints (spec 089): the workspace's asset types, their thresholds and their
series. Reads need `read`, changes `write`, like suites; every change is audited
(`asset_type.created`, `.updated`, `.deleted`, `.assigned`, `.unassigned`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip
from tabayyun.authz import Principal, ReadScope, WriteScope, get_principal, get_session
from tabayyun.plugins.registry import Registry
from tabayyun.services import asset_types as service
from tabayyun.services.admin import audit
from tabayyun.services.admin.errors import InvalidError, NotFoundError

router = APIRouter(prefix="/api/asset-types", tags=["asset-types"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]
TARGET = "asset_type"


def _plugins(request: Request) -> Registry:
    """The plugins this API process loaded at start (spec 046)."""
    registry: Registry = request.app.state.plugins
    return registry


PluginsDep = Annotated[Registry, Depends(_plugins)]


class AssetTypeCreate(BaseModel):
    """Body of `POST /api/asset-types`."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    # `{"<check id>": {"<param>": value}}`; validated with the checks, like a suite's rules.
    thresholds: dict[str, Any] | None = None


class AssetTypePatch(BaseModel):
    """Body of `PATCH /api/asset-types/{id}`: any of the fields. `thresholds` replaces the
    stored object as a whole; `description: null` removes it. `version`, with `thresholds`,
    is the version the caller read them at: 409 `version_conflict` when they changed since."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    thresholds: dict[str, Any] | None = None
    version: int | None = Field(default=None, ge=1)


class SeriesIds(BaseModel):
    """Body of the two routes that give series an asset type or take it away."""

    model_config = ConfigDict(extra="forbid")

    series_ids: list[uuid.UUID] = Field(min_length=1, max_length=service.MAX_SERIES_PER_REQUEST)


class AssetTypeOut(BaseModel):
    """An asset type as the API returns it."""

    id: str
    name: str
    description: str | None
    thresholds: dict[str, dict[str, Any]] = Field(
        description="values for parameters of single-series checks, by check id"
    )
    version: int = Field(description="1 on creation, one more with every change of the thresholds")
    series: int = Field(description="the number of series of the type")
    created_at: datetime
    updated_at: datetime


class AssetTypeList(BaseModel):
    """The workspace's asset types, by name."""

    items: list[AssetTypeOut]


class Assigned(BaseModel):
    """How many series were given the asset type."""

    assigned: int


class Removed(BaseModel):
    """How many series lost the asset type."""

    removed: int


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _parse_id(type_id: str) -> uuid.UUID:
    """A malformed id is simply not found (404)."""
    try:
        return uuid.UUID(type_id)
    except ValueError as exc:
        raise NotFoundError from exc


def _refused(exc: service.ThresholdsError) -> JSONResponse:
    """422 `invalid_thresholds`, with where the trouble is and what it is."""
    return JSONResponse(
        status_code=422, content={"detail": exc.code, "place": exc.place, "message": exc.message}
    )


@router.get("", response_model=AssetTypeList)
async def list_asset_types(session: SessionDep, scope: ReadScope) -> AssetTypeList:
    """The workspace's asset types by name, each with the number of its series."""
    rows = await service.list_types(session, scope)
    return AssetTypeList(items=[AssetTypeOut(**service.to_dict(row, n)) for row, n in rows])


@router.post("", response_model=AssetTypeOut, status_code=201)
async def create_asset_type(
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    plugins: PluginsDep,
    body: AssetTypeCreate,
) -> AssetTypeOut | JSONResponse:
    """Create an asset type. 422 `invalid_name`, `name_taken`, `invalid_description`,
    `invalid_thresholds` (with `place` and `message`) or `too_many`."""
    try:
        row = await service.create_type(
            session,
            scope,
            name=body.name,
            description=body.description,
            thresholds=body.thresholds,
            user_id=principal.user_id,
            now=datetime.now(UTC),
            plugins=plugins,
        )
    except service.ThresholdsError as exc:
        return _refused(exc)
    await audit.record(
        session,
        _actor(request, principal),
        "asset_type.created",
        TARGET,
        row.id,
        workspace_id=scope.workspace_id,
        details={"name": row.name, "checks": sorted(row.thresholds)},
    )
    return AssetTypeOut(**service.to_dict(row, 0))


@router.get("/{type_id}", response_model=AssetTypeOut)
async def get_asset_type(type_id: str, session: SessionDep, scope: ReadScope) -> AssetTypeOut:
    """One asset type with its thresholds."""
    row = await service.get_type(session, scope, _parse_id(type_id))
    return AssetTypeOut(**service.to_dict(row, await service.series_count(session, row)))


@router.patch("/{type_id}", response_model=AssetTypeOut)
async def patch_asset_type(
    type_id: str,
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    plugins: PluginsDep,
    body: AssetTypePatch,
) -> AssetTypeOut | JSONResponse:
    """Change any of name, description and thresholds. A change of the thresholds reaches
    the next run of every suite on the type's series; runs that exist keep theirs."""
    changes = body.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is None:
        raise InvalidError("invalid_name")
    if "thresholds" in changes and changes["thresholds"] is None:
        return _refused(service.ThresholdsError("thresholds", "must not be null"))
    try:
        row, changed = await service.patch_type(
            session,
            scope,
            _parse_id(type_id),
            changes,
            user_id=principal.user_id,
            now=datetime.now(UTC),
            plugins=plugins,
        )
    except service.ThresholdsError as exc:
        return _refused(exc)
    if changed:
        await audit.record(
            session,
            _actor(request, principal),
            "asset_type.updated",
            TARGET,
            row.id,
            workspace_id=scope.workspace_id,
            details=changed,
        )
    return AssetTypeOut(**service.to_dict(row, await service.series_count(session, row)))


@router.delete("/{type_id}", status_code=204)
async def delete_asset_type(
    type_id: str, request: Request, session: SessionDep, scope: WriteScope, principal: ActorDep
) -> Response:
    """Delete an asset type; its series have none afterwards. Runs keep their snapshot."""
    row, n = await service.delete_type(session, scope, _parse_id(type_id))
    await audit.record(
        session,
        _actor(request, principal),
        "asset_type.deleted",
        TARGET,
        row.id,
        workspace_id=scope.workspace_id,
        details={"name": row.name, "series": n},
    )
    return Response(status_code=204)


@router.put("/{type_id}/series", response_model=Assigned)
async def assign_series(
    type_id: str,
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    body: SeriesIds,
) -> Assigned:
    """Make the series be of this asset type, whatever they were before. 404
    `series_not_found` when an id is not a series of the workspace; nothing is assigned then."""
    row, n, new = await service.assign(
        session, scope, _parse_id(type_id), body.series_ids, now=datetime.now(UTC)
    )
    if new:
        await audit.record(
            session,
            _actor(request, principal),
            "asset_type.assigned",
            TARGET,
            row.id,
            workspace_id=scope.workspace_id,
            details={"name": row.name, "assigned": new},
        )
    return Assigned(assigned=n)


@router.delete("/{type_id}/series", response_model=Removed)
async def remove_series(
    type_id: str,
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    body: SeriesIds,
) -> Removed:
    """Take the asset type from those of the series that are of it. 404 `series_not_found`
    when an id is not a series of the workspace; nothing changes then."""
    row, n = await service.unassign(
        session, scope, _parse_id(type_id), body.series_ids, now=datetime.now(UTC)
    )
    if n:
        await audit.record(
            session,
            _actor(request, principal),
            "asset_type.unassigned",
            TARGET,
            row.id,
            workspace_id=scope.workspace_id,
            details={"name": row.name, "removed": n},
        )
    return Removed(removed=n)
