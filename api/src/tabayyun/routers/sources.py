"""Sources API (specs 004, 021, 022, 026): the workspace's sources; connector sources are created,
changed, given credentials and series, checked, searched, fetched and their metadata imported
here, and file-drop sources scanned, with the files they read.

Roles: viewers read, editors register series and request fetches, checks, searches and
metadata imports, workspace admins create and change sources and their credentials.
Credentials are write-only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun import connectors
from tabayyun.auth.deps import client_ip
from tabayyun.authz import (
    ManageScope,
    PersonWriteScope,
    Principal,
    ReadScope,
    WriteScope,
    get_principal,
    get_session,
)
from tabayyun.authz.scope import Scope
from tabayyun.db import for_org
from tabayyun.db.models import SERIES_KINDS, Source, SourceFetch
from tabayyun.licence import enforce as licence_enforce
from tabayyun.limits import limit
from tabayyun.services import fetches, ingest
from tabayyun.services import series as series_service
from tabayyun.services import sources as sources_service
from tabayyun.services.admin import audit

router = APIRouter(prefix="/api/sources", tags=["sources"])

SOURCE_WRITE_LIMIT = Depends(limit("source.write", "user"))
SOURCE_FETCH_LIMIT = Depends(limit("source.fetch", "user"))
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class SourceOut(BaseModel):
    """One source, how many series it holds, and its last fetch (spec 024)."""

    id: str
    type: str
    name: str
    n_series: int
    created_at: datetime
    enabled: bool
    connector: bool
    health_status: str
    last_fetch: dict[str, Any] | None = None


class SourceList(BaseModel):
    """All sources of the workspace, by name."""

    items: list[SourceOut]


class CredentialsState(BaseModel):
    """Whether credentials are stored, never what they are."""

    set: bool
    updated_at: datetime | None


class SourceDetail(BaseModel):
    """A source with its config, health and credentials state."""

    id: str
    type: str
    name: str
    enabled: bool
    connector: bool
    config: dict[str, Any]
    health: dict[str, Any]
    credentials: CredentialsState
    n_series: int
    polled_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SourceIn(BaseModel):
    """A new connector source."""

    type: str = Field(max_length=40)
    name: str = Field(min_length=1, max_length=200)
    config: dict[str, Any] = Field(default_factory=dict)


class SourcePatch(BaseModel):
    """Changes to a connector source; `config` replaces the whole config."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    config: dict[str, Any] | None = None
    enabled: bool | None = None


class PointIn(BaseModel):
    """A point of the source's system to make a series of."""

    external_id: str = Field(min_length=1, max_length=500)
    name: str = Field(min_length=1, max_length=200)
    unit: str | None = Field(default=None, max_length=50)
    kind: str = Field(default="measurement", pattern="^(" + "|".join(SERIES_KINDS) + ")$")


class SeriesRegistered(BaseModel):
    """How many points became series, and how many already were."""

    created: int
    existing: int


class FetchIn(BaseModel):
    """A window to fetch; all of the source's series unless `series_ids` names some."""

    start: datetime
    end: datetime
    series_ids: list[uuid.UUID] | None = Field(default=None, max_length=1000)
    force: bool = False


class FetchCreated(BaseModel):
    """The queued fetch."""

    id: str


class FetchOut(BaseModel):
    """One fetch of the history."""

    id: str
    trigger: str
    status: str
    window_start: datetime
    window_end: datetime
    series_ids: list[str] | None
    force: bool
    calls: int
    rows: int
    error: str | None
    requested_by: str | None
    run_id: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class FetchDetail(FetchOut):
    """One job with what it was asked and what it found (spec 022)."""

    params: dict[str, Any] | None
    result: dict[str, Any] | None


class SearchIn(BaseModel):
    """A point search: a name, with `*` and `?` wildcards or without (then it is `*query*`)."""

    query: str = Field(min_length=1, max_length=200, pattern=r"\S")
    limit: int = Field(default=100, ge=1, le=1000)


class MetadataIn(BaseModel):
    """A metadata import for all of the source's series, or the named ones."""

    series_ids: list[uuid.UUID] | None = Field(default=None, max_length=1000)
    overwrite: bool = False


class FetchList(BaseModel):
    """The latest fetches, newest first."""

    items: list[FetchOut]


class FileOut(BaseModel):
    """One file of a file-drop source and what reading it last gave (spec 026)."""

    id: str
    path: str
    size: int
    mtime: datetime
    status: str
    rows: int
    n_series: int
    n_new_series: int
    start_at: datetime | None
    end_at: datetime | None
    error: str | None
    versions: int
    fetch_id: str | None
    updated_at: datetime


class FileList(BaseModel):
    """A page of the source's files, last read first."""

    items: list[FileOut]
    next_cursor: str | None


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


ActorDep = Annotated[Principal, Depends(get_principal)]


def _aware(value: datetime) -> datetime:
    """Naive datetimes are UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _detail(session: AsyncSession, source: Source) -> SourceDetail:
    v = await sources_service.view(session, source)
    return SourceDetail(
        id=str(source.id),
        type=source.type,
        name=source.name,
        enabled=source.enabled,
        connector=connectors.is_connector(source.type),
        config=source.config or {},
        health=source.health or {"status": "unknown"},
        credentials=CredentialsState(
            set=v.credentials_updated_at is not None, updated_at=v.credentials_updated_at
        ),
        n_series=v.n_series,
        polled_at=source.polled_at,
        created_at=source.created_at,
        updated_at=source.updated_at,
    )


def _fetch_out(f: SourceFetch) -> FetchOut:
    return FetchOut(**_fetch_fields(f))


def _fetch_fields(f: SourceFetch) -> dict[str, Any]:
    return dict(
        id=str(f.id),
        trigger=f.trigger,
        status=f.status,
        window_start=f.window_start,
        window_end=f.window_end,
        series_ids=None if f.series_ids is None else [str(s) for s in f.series_ids],
        force=f.force,
        calls=f.calls,
        rows=f.rows,
        error=f.error,
        requested_by=None if f.requested_by is None else str(f.requested_by),
        run_id=None if f.run_id is None else str(f.run_id),
        created_at=f.created_at,
        started_at=f.started_at,
        finished_at=f.finished_at,
    )


async def _start(
    request: Request, background: BackgroundTasks, session: AsyncSession, scope: Scope, fetch: SourceFetch
) -> None:
    """Defer the fetch's job in this transaction, or run it after the response (inline jobs)."""
    state = request.app.state
    if not state.settings.inline_jobs:
        await fetches.enqueue(session, fetch)
        return
    await session.commit()
    deps = fetches.FetchDeps(
        cache=state.run_cache,
        net=state.net_policy,
        keyring=state.keyring,
        files_root=state.files_root,
        licence=state.licence,
    )
    if fetch.trigger in fetches.TASK_TRIGGERS:
        run = fetches.execute_task
    elif fetch.trigger == "ingest":
        run = ingest.execute_ingest
    else:
        run = fetches.execute_fetch
    background.add_task(run, for_org(state.session_factory, scope.org_id), deps, fetch.id)


@router.get("", response_model=SourceList)
async def list_sources(session: SessionDep, scope: ReadScope) -> SourceList:
    """The workspace's sources with their series counts."""
    rows = await series_service.list_sources(session, scope)
    return SourceList(
        items=[
            SourceOut(
                id=str(s.id),
                type=s.type,
                name=s.name,
                n_series=n,
                created_at=s.created_at,
                enabled=s.enabled,
                connector=connectors.is_connector(s.type),
                health_status=(s.health or {}).get("status", "unknown"),
                last_fetch=(s.health or {}).get("last_fetch"),
            )
            for s, n in rows
        ]
    )


@router.post("", status_code=201, response_model=SourceDetail, dependencies=[SOURCE_WRITE_LIMIT])
async def create_source(
    request: Request, session: SessionDep, scope: ManageScope, principal: ActorDep, body: SourceIn
) -> SourceDetail:
    """A new connector source (workspace admins)."""
    source = await sources_service.create(
        session, scope, _actor(request, principal), source_type=body.type, name=body.name, config=body.config
    )
    return await _detail(session, source)


@router.get("/{source_id}", response_model=SourceDetail)
async def get_source(source_id: uuid.UUID, session: SessionDep, scope: ReadScope) -> SourceDetail:
    """One source: config, health, whether credentials are set, series count."""
    return await _detail(session, await sources_service.get_source(session, scope, source_id))


@router.patch("/{source_id}", response_model=SourceDetail, dependencies=[SOURCE_WRITE_LIMIT])
async def patch_source(
    source_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    scope: ManageScope,
    principal: ActorDep,
    body: SourcePatch,
) -> SourceDetail:
    """Rename, reconfigure, enable or disable a connector source."""
    source = await sources_service.update(
        session,
        scope,
        _actor(request, principal),
        source_id,
        name=body.name,
        config=body.config,
        enabled=body.enabled,
    )
    return await _detail(session, source)


@router.put("/{source_id}/credentials", status_code=204, dependencies=[SOURCE_WRITE_LIMIT])
async def put_credentials(
    source_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    scope: ManageScope,
    principal: ActorDep,
    body: Annotated[dict[str, Any], Body()],
) -> Response:
    """Store the source's credentials, encrypted; they are never returned."""
    await sources_service.set_credentials(
        session, scope, _actor(request, principal), source_id, body, request.app.state.keyring
    )
    return Response(status_code=204)


@router.delete("/{source_id}/credentials", status_code=204, dependencies=[SOURCE_WRITE_LIMIT])
async def delete_credentials(
    source_id: uuid.UUID, request: Request, session: SessionDep, scope: ManageScope, principal: ActorDep
) -> Response:
    """Forget the source's credentials."""
    await sources_service.clear_credentials(session, scope, _actor(request, principal), source_id)
    return Response(status_code=204)


class ClientCertificate(BaseModel):
    """A source's client certificate for the server's trust list (spec 023); never the key."""

    certificate_pem: str
    sha1: str
    sha256: str
    application_uri: str | None
    not_after: datetime


@router.get("/{source_id}/client-certificate", response_model=ClientCertificate)
async def get_client_certificate(
    source_id: uuid.UUID, request: Request, session: SessionDep, scope: ReadScope
) -> ClientCertificate:
    """The certificate the source presents to its server, to trust it there."""
    info = await sources_service.client_certificate(session, scope, source_id, request.app.state.keyring)
    return ClientCertificate(**info)


@router.post("/{source_id}/series", response_model=SeriesRegistered, dependencies=[SOURCE_WRITE_LIMIT])
async def register_series(
    source_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    scope: PersonWriteScope,
    principal: ActorDep,
    body: Annotated[list[PointIn], Body(max_length=sources_service.MAX_SERIES_PER_CALL)],
) -> SeriesRegistered:
    """Make points of the source's system series of the source (editors)."""
    created, existing = await sources_service.register_series(
        session,
        scope,
        _actor(request, principal),
        source_id,
        [p.model_dump() for p in body],
        licence=licence_enforce.status_of(request),
    )
    return SeriesRegistered(created=created, existing=existing)


@router.post(
    "/{source_id}/check", status_code=202, response_model=FetchCreated, dependencies=[SOURCE_FETCH_LIMIT]
)
async def check_source(
    source_id: uuid.UUID,
    request: Request,
    background: BackgroundTasks,
    session: SessionDep,
    scope: PersonWriteScope,
    principal: ActorDep,
) -> FetchCreated:
    """Reach the source's system in the worker; the outcome lands in its health."""
    now = datetime.now(UTC)
    fetch = await sources_service.request_fetch(
        session, scope, _actor(request, principal), source_id, trigger="check", start=now, end=now
    )
    await _start(request, background, session, scope, fetch)
    return FetchCreated(id=str(fetch.id))


@router.post(
    "/{source_id}/fetches", status_code=202, response_model=FetchCreated, dependencies=[SOURCE_FETCH_LIMIT]
)
async def request_fetch(
    source_id: uuid.UUID,
    request: Request,
    background: BackgroundTasks,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    body: FetchIn,
) -> FetchCreated:
    """Fetch a window of the source's series into the cache (what the cache lacks, or all with `force`)."""
    fetch = await sources_service.request_fetch(
        session,
        scope,
        _actor(request, principal),
        source_id,
        trigger="manual",
        start=_aware(body.start),
        end=_aware(body.end),
        series_ids=body.series_ids,
        force=body.force,
    )
    await _start(request, background, session, scope, fetch)
    return FetchCreated(id=str(fetch.id))


@router.post(
    "/{source_id}/search", status_code=202, response_model=FetchCreated, dependencies=[SOURCE_FETCH_LIMIT]
)
async def search_points(
    source_id: uuid.UUID,
    request: Request,
    background: BackgroundTasks,
    session: SessionDep,
    scope: PersonWriteScope,
    principal: ActorDep,
    body: SearchIn,
) -> FetchCreated:
    """Search the source's system for points in the worker; the matches land in the job's result."""
    now = datetime.now(UTC)
    fetch = await sources_service.request_fetch(
        session,
        scope,
        _actor(request, principal),
        source_id,
        trigger="search",
        start=now,
        end=now,
        params={"query": body.query.strip(), "limit": body.limit},
    )
    await _start(request, background, session, scope, fetch)
    return FetchCreated(id=str(fetch.id))


@router.post(
    "/{source_id}/metadata", status_code=202, response_model=FetchCreated, dependencies=[SOURCE_FETCH_LIMIT]
)
async def import_metadata(
    source_id: uuid.UUID,
    request: Request,
    background: BackgroundTasks,
    session: SessionDep,
    scope: PersonWriteScope,
    principal: ActorDep,
    body: MetadataIn,
) -> FetchCreated:
    """Import unit, limits and the system's settings of the source's series in the worker."""
    now = datetime.now(UTC)
    fetch = await sources_service.request_fetch(
        session,
        scope,
        _actor(request, principal),
        source_id,
        trigger="metadata",
        start=now,
        end=now,
        series_ids=body.series_ids,
        params={"overwrite": body.overwrite},
    )
    await _start(request, background, session, scope, fetch)
    return FetchCreated(id=str(fetch.id))


@router.get("/{source_id}/fetches/{fetch_id}", response_model=FetchDetail)
async def get_fetch(
    source_id: uuid.UUID, fetch_id: uuid.UUID, session: SessionDep, scope: ReadScope
) -> FetchDetail:
    """One job of the source, with its parameters and result."""
    fetch = await sources_service.get_fetch(session, scope, source_id, fetch_id)
    return FetchDetail(**_fetch_fields(fetch), params=fetch.params, result=fetch.result)


@router.get("/{source_id}/fetches", response_model=FetchList)
async def list_fetches(
    source_id: uuid.UUID,
    session: SessionDep,
    scope: ReadScope,
    limit_: Annotated[int, Query(alias="limit", ge=1, le=100)] = 20,
) -> FetchList:
    """The source's latest fetches, newest first."""
    rows = await sources_service.list_fetches(session, scope, source_id, limit_)
    return FetchList(items=[_fetch_out(f) for f in rows])


@router.post(
    "/{source_id}/ingest", status_code=202, response_model=FetchCreated, dependencies=[SOURCE_FETCH_LIMIT]
)
async def ingest_files(
    source_id: uuid.UUID,
    request: Request,
    background: BackgroundTasks,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
) -> FetchCreated:
    """Scan a file-drop source's folder now (spec 026); what it read lands in its files."""
    now = datetime.now(UTC)
    fetch = await sources_service.request_fetch(
        session, scope, _actor(request, principal), source_id, trigger="ingest", start=now, end=now
    )
    await _start(request, background, session, scope, fetch)
    return FetchCreated(id=str(fetch.id))


@router.get("/{source_id}/files", response_model=FileList)
async def list_files(
    source_id: uuid.UUID,
    session: SessionDep,
    scope: ReadScope,
    status: Literal["ingested", "failed"] | None = None,
    limit_: Annotated[int, Query(alias="limit", ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> FileList:
    """The files a file-drop source has read, last read first."""
    rows, next_cursor = await sources_service.list_files(
        session, scope, source_id, status=status, limit=limit_, cursor=cursor
    )
    return FileList(
        items=[
            FileOut(
                id=str(f.id),
                path=f.path,
                size=f.size,
                mtime=f.mtime,
                status=f.status,
                rows=f.rows,
                n_series=f.n_series,
                n_new_series=f.n_new_series,
                start_at=f.start_at,
                end_at=f.end_at,
                error=f.error,
                versions=f.versions,
                fetch_id=None if f.fetch_id is None else str(f.fetch_id),
                updated_at=f.updated_at,
            )
            for f in rows
        ],
        next_cursor=next_cursor,
    )
