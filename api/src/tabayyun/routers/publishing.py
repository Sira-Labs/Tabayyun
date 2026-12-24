"""Publish targets, publications and downloads (spec 038, ADR-0019).

A workspace's admins name its targets; its editors publish a series by hand; everybody who
can read a series sees its publications and downloads a window of it as Parquet or CSV.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip
from tabayyun.authz import (
    ManageScope,
    PersonWriteScope,
    Principal,
    ReadScope,
    Scope,
    get_principal,
    get_session,
)
from tabayyun.db import for_org
from tabayyun.db.models import PublishTarget, Series
from tabayyun.routers.windows import layer_or_422, read_layer_or_503, version_or_422, window_or_422
from tabayyun.services import publish_files, series_chart
from tabayyun.services import publishing as service
from tabayyun.services import series as series_service
from tabayyun.services.admin import audit

router = APIRouter(prefix="/api", tags=["publishing"])
log = structlog.get_logger()

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]
FORMATS = ("parquet", "csv")


class TargetCreate(BaseModel):
    """Body of `POST /api/publish-targets`."""

    model_config = ConfigDict(extra="forbid")

    name: str
    type: str
    config: dict[str, Any] = {}
    enabled: bool = True


class TargetPatch(BaseModel):
    """Body of `PATCH /api/publish-targets/{id}`: any of the three; the type stays."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    config: dict[str, Any] | None = None
    enabled: bool | None = None


class PublishRequest(BaseModel):
    """Body of `POST /api/series/{id}/publish`."""

    model_config = ConfigDict(extra="forbid")

    target_id: str


def deps_of(state: Any) -> service.Deps:
    """What a publication needs, from the app's state."""
    settings = state.settings
    return service.Deps(
        cache=state.run_cache,
        root=settings.publish_path,
        max_rows=settings.publish_max_rows,
        net=state.net_policy,
        keyring=state.keyring,
    )


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _uuid_or_404(value: str) -> uuid.UUID:
    """A malformed id is simply not found."""
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="not found") from exc


async def _target(session: AsyncSession, scope: Scope, target_id: str) -> PublishTarget:
    """The workspace's target, or 404 (also for a malformed id)."""
    target = await service.get_target(session, scope, _uuid_or_404(target_id))
    if target is None:
        raise HTTPException(status_code=404, detail="publish target not found")
    return target


async def _series(session: AsyncSession, scope: Scope, series_id: str) -> Series:
    """The workspace's series, or 404 (also for a malformed id)."""
    series = await series_service.get_series(session, scope, _uuid_or_404(series_id))
    if series is None:
        raise HTTPException(status_code=404, detail="series not found")
    return series


# Targets


@router.get("/publish-targets")
async def list_targets(session: SessionDep, scope: ReadScope) -> dict[str, Any]:
    """The workspace's publish targets by name."""
    return {"items": [service.target_to_dict(t) for t in await service.list_targets(session, scope)]}


@router.post("/publish-targets", status_code=201)
async def create_target(
    body: TargetCreate, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> dict[str, Any]:
    """Name a target. 422 with a code: `invalid_name`, `unknown_type`, `invalid_folder`,
    `invalid_config`, `name_taken`, `folder_taken`; for a `pi_web_api` or `opc_ua` target
    (spec 085) `unknown_source`, `invalid_suffix`, `invalid_tags`, `no_mapping`,
    `maps_to_source`."""
    try:
        target = await service.create_target(
            session,
            scope,
            name=body.name,
            type_=body.type,
            config=body.config,
            enabled=body.enabled,
            user_id=principal.user_id,
        )
    except service.TargetError as exc:
        raise HTTPException(status_code=422, detail=exc.code) from exc
    await audit.record(
        session,
        _actor(request, principal),
        "publish_target.create",
        "publish_target",
        target.id,
        workspace_id=scope.workspace_id,
        details=service.target_audit(target),
    )
    return service.target_to_dict(target)


@router.get("/publish-targets/{target_id}")
async def get_target(target_id: str, session: SessionDep, scope: ReadScope) -> dict[str, Any]:
    """One target of the workspace."""
    return service.target_to_dict(await _target(session, scope, target_id))


@router.patch("/publish-targets/{target_id}")
async def patch_target(
    target_id: str,
    body: TargetPatch,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> dict[str, Any]:
    """Change a target's name, config or whether it is enabled; 422 with a code as for creating."""
    target = await _target(session, scope, target_id)
    before = service.target_audit(target)
    changes = {name: getattr(body, name) for name in body.model_fields_set if getattr(body, name) is not None}
    try:
        await service.change_target(session, scope, target, changes)
    except service.TargetError as exc:
        raise HTTPException(status_code=422, detail=exc.code) from exc
    await audit.record(
        session,
        _actor(request, principal),
        "publish_target.update",
        "publish_target",
        target.id,
        workspace_id=scope.workspace_id,
        details=audit.change(before, service.target_audit(target)),
    )
    return service.target_to_dict(target)


@router.delete("/publish-targets/{target_id}", status_code=204)
async def delete_target(
    target_id: str, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> Response:
    """Delete a target with its publications and published samples; its files stay."""
    target = await _target(session, scope, target_id)
    details = service.target_audit(target)
    await service.delete_target(session, target)
    await audit.record(
        session,
        _actor(request, principal),
        "publish_target.delete",
        "publish_target",
        target.id,
        workspace_id=scope.workspace_id,
        details=details,
    )
    return Response(status_code=204)


# Publications


@router.post("/series/{series_id}/publish", status_code=202)
async def publish_series(
    series_id: str,
    body: PublishRequest,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: PersonWriteScope,
) -> dict[str, Any]:
    """Publish the series' corrected layer to a target by hand: queued, or with inline jobs
    already `published` or `failed`. 422 `not_corrected` for a series without an approved
    correction, 422 `target_disabled`; a target of another workspace is 404. To a historian
    target (spec 085) also 422 `unknown_source`, `other_source` (the series is not of the
    target's source) and `no_tag` (the mapping gives it none)."""
    series = await _series(session, scope, series_id)
    target = await _target(session, scope, body.target_id)
    state = request.app.state
    inline = bool(state.settings.inline_jobs)
    try:
        publication = await service.request(
            session, series, target, user_id=principal.user_id, defer=not inline
        )
    except service.TargetError as exc:
        raise HTTPException(status_code=422, detail=exc.code) from exc
    await audit.record(
        session,
        _actor(request, principal),
        "series.publish",
        "series",
        series.id,
        workspace_id=scope.workspace_id,
        details={
            "series": series.name,
            "publication_id": str(publication.id),
            "target_id": str(target.id),
            "target": target.name,
        },
    )
    names = await service.user_names(session, [publication])
    out = service.publication_to_dict(publication, target, names)
    if not inline:
        return out
    # The publication runs in its own transactions and must see the request.
    publication_id = publication.id
    await session.commit()
    factory = for_org(state.session_factory, scope.org_id)
    try:
        await service.publish(factory, publication_id, deps_of(state))
        async with factory() as fresh, fresh.begin():
            found = await service.get_publication(fresh, publication_id)
            return out if found is None else service.publication_to_dict(*found, names)
    except SQLAlchemyError:
        # As a failed job would be: the request stands and the publication stays queued.
        log.exception("publish.error", publication_id=str(publication_id))
        return out


@router.get("/series/{series_id}/publications")
async def list_publications(
    series_id: str,
    session: SessionDep,
    scope: ReadScope,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """The series' publications, newest first, each with its target's name and type."""
    series = await _series(session, scope, series_id)
    found = await service.list_publications(session, series.id, limit)
    names = await service.user_names(session, [p for p, _ in found])
    return {"items": [service.publication_to_dict(p, t, names) for p, t in found]}


# Download


@router.get("/series/{series_id}/export")
async def export_series(
    series_id: str,
    request: Request,
    session: SessionDep,
    scope: ReadScope,
    layer: Annotated[
        str | None, Query(description="raw (the default), corrected@latest or corrected@v{n}", max_length=64)
    ] = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    format_: Annotated[str, Query(alias="format")] = "parquet",
) -> Response:
    """A window of the series (default: its whole extent) in a layer, as a Parquet or a CSV
    file. The file names the layer that was read: `corrected@latest` of a series without an
    approved correction is its raw rows.

    422 `window_too_large` above `TABAYYUN_EXPORT_MAX_ROWS`, 404 `no_data` for an empty
    window, 503 `cache_unavailable`.
    """
    if format_ not in FORMATS:
        raise HTTPException(status_code=422, detail=[{"field": "format", "message": "parquet or csv"}])
    ref = layer_or_422(layer)
    series = await _series(session, scope, series_id)
    requested = window_or_422(from_, to)
    version, _mark = await version_or_422(session, series, ref)
    # As for the chart: the extent and the row limit are the raw layer's coverage.
    ext = await series_chart.extent(session, series.id)
    window = requested or ((ext.start_ns, ext.end_ns) if ext else None)
    if window is None:
        raise HTTPException(status_code=404, detail="no_data")
    limit = request.app.state.settings.export_max_rows
    try:
        series_chart.check_size(ext, *window, limit)
    except series_chart.WindowTooLargeError as exc:
        raise HTTPException(status_code=422, detail="window_too_large") from exc
    batch = await read_layer_or_503(request.app.state.run_cache, session, series, window, version)
    if batch is None or batch.num_rows == 0:
        raise HTTPException(status_code=404, detail="no_data")
    # Coverage sizes a window; the limit is on what is returned.
    if batch.num_rows > limit:
        raise HTTPException(status_code=422, detail="window_too_large")
    read = publish_files.layer_name(version)
    meta = publish_files.FileMeta(
        series_id=str(series.id),
        external_id=series.external_id,
        name=series.name,
        unit=series.unit,
        layer=read,
    )
    table = publish_files.to_table(batch, meta)
    if format_ == "csv":
        body = await asyncio.to_thread(publish_files.csv_bytes, table)
        media_type = publish_files.CSV_TYPE
    else:
        body = await asyncio.to_thread(publish_files.parquet_bytes, table)
        media_type = publish_files.PARQUET_TYPE
    name = publish_files.download_name(series.name, read, format_)
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store",
            "X-Tabayyun-Layer": read,
        },
    )
