"""Series group endpoints (spec 008): create, list, read, update and delete groups."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.authz import ReadScope, WriteScope, get_session
from tabayyun.db.models import SeriesGroup, Workspace
from tabayyun.routers.windows import layer_or_422, read_layer_or_503, version_or_422, window_or_422
from tabayyun.services import compare, estimated_share, series_chart
from tabayyun.services import groups as groups_service

router = APIRouter(prefix="/api/series-groups", tags=["series-groups"])

GroupKind = Literal[
    "related",
    "redundant",
    "balance",
    "metering",
    "irradiance",
    "turbine",
    "reference",
    "statistics",
    "well",
    "proving",
    "alarm",
]
MemberRole = Literal[
    "member",
    "input",
    "output",
    "interval",
    "register",
    "reactive",
    "ghi",
    "dni",
    "dhi",
    "power",
    "wind_speed",
    "temperature",
    "air_pressure",
    "wind_direction",
    "status",
    "event_log",
    "plant",
    "reference",
    "mean",
    "min",
    "max",
    "std",
    "signal",
    "state",
    "choke",
    "flow",
    "factor",
]
Name = Annotated[str, Field(min_length=1, max_length=256)]


class MemberBody(BaseModel):
    """One member in a request: the series id and its role."""

    model_config = ConfigDict(extra="forbid")

    series_id: uuid.UUID
    role: MemberRole = "member"


class GroupCreate(BaseModel):
    """Body of `POST /api/series-groups`."""

    model_config = ConfigDict(extra="forbid")

    name: Name
    kind: GroupKind
    members: list[MemberBody]
    params: dict[str, Any] = Field(default_factory=dict)


class GroupPatch(BaseModel):
    """Body of `PATCH /api/series-groups/{id}`: any of name, members and params."""

    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    members: list[MemberBody] | None = None
    params: dict[str, Any] | None = None


class MemberOut(BaseModel):
    """One member of a stored group."""

    series_id: str
    external_id: str
    role: str


class GroupOut(BaseModel):
    """A stored group with its members in declaration order."""

    id: str
    name: str
    kind: str
    members: list[MemberOut]
    params: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class GroupList(BaseModel):
    """One page of groups and the cursor of the next page, if any."""

    items: list[GroupOut]
    next_cursor: str | None


def _group_out(group: SeriesGroup, members: list[groups_service.MemberOut]) -> GroupOut:
    return GroupOut(
        id=str(group.id),
        name=group.name,
        kind=group.kind,
        members=[
            MemberOut(series_id=str(m.series_id), external_id=m.external_id, role=m.role) for m in members
        ],
        params=group.params,
        created_at=group.created_at,
        updated_at=group.updated_at,
    )


async def _out(session: AsyncSession, group: SeriesGroup) -> GroupOut:
    members = await groups_service.members_of(session, [group.id])
    return _group_out(group, members[group.id])


def _parse_id(group_id: str) -> uuid.UUID:
    """A malformed id is simply not found (404)."""
    try:
        return uuid.UUID(group_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="series group not found") from exc


def _unprocessable(exc: groups_service.GroupError) -> HTTPException:
    return HTTPException(
        status_code=422, detail=[{"loc": ["body", exc.field], "msg": exc.message, "type": "value_error"}]
    )


def _conflict() -> HTTPException:
    return HTTPException(status_code=409, detail="a series group with this name already exists")


def _members_in(members: list[MemberBody]) -> list[groups_service.MemberIn]:
    return [groups_service.MemberIn(series_id=m.series_id, role=m.role) for m in members]


@router.post("", response_model=GroupOut, status_code=201)
async def create_group(
    body: Annotated[GroupCreate, Body()],
    session: Annotated[AsyncSession, Depends(get_session)],
    scope: WriteScope,
) -> GroupOut:
    """Create a group; 422 names the invalid field, 409 when the name is taken."""
    try:
        group = await groups_service.create_group(
            session,
            scope,
            name=body.name,
            kind=body.kind,
            members=_members_in(body.members),
            params=body.params,
            now=datetime.now(UTC),
        )
    except groups_service.GroupError as exc:
        raise _unprocessable(exc) from exc
    except groups_service.GroupNameTakenError as exc:
        raise _conflict() from exc
    return await _out(session, group)


@router.get("", response_model=GroupList)
async def list_groups(
    session: Annotated[AsyncSession, Depends(get_session)],
    scope: ReadScope,
    series_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    cursor: str | None = None,
) -> GroupList:
    """Groups newest first; `series_id` selects the groups a series belongs to."""
    parsed: uuid.UUID | None = None
    if series_id is not None:
        try:
            parsed = uuid.UUID(series_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="series_id is not a UUID") from exc
    try:
        rows, next_cursor = await groups_service.list_groups(
            session, scope, series_id=parsed, limit=limit, cursor=cursor
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    members = await groups_service.members_of(session, [g.id for g in rows])
    return GroupList(items=[_group_out(g, members[g.id]) for g in rows], next_cursor=next_cursor)


@router.get("/{group_id}", response_model=GroupOut)
async def get_group(
    group_id: str, session: Annotated[AsyncSession, Depends(get_session)], scope: ReadScope
) -> GroupOut:
    """One group with its members."""
    group = await groups_service.get_group(session, scope, _parse_id(group_id))
    if group is None:
        raise HTTPException(status_code=404, detail="series group not found")
    return await _out(session, group)


class BandOut(BaseModel):
    """The loss band of a balance at each residual point."""

    lo: list[float | None]
    hi: list[float | None]


class ResidualOut(BaseModel):
    """`GET /api/series-groups/{id}/residual`: chart points of the group's residual."""

    kind: Literal["balance", "pair"]
    grid_ns: int
    window: dict[str, str] | None
    ts: list[str]
    residual: list[float | None] = Field(description="null where the line breaks across skipped bins")
    band: BandOut | None
    missing: list[str]
    # Only when the request names a layer other than raw (spec 036): the layer, and the version
    # read of each member by series id.
    layer: str | None = None
    layer_versions: dict[str, int | None] | None = None


@router.get("/{group_id}/residual", response_model=ResidualOut, response_model_exclude_unset=True)
async def get_residual(
    group_id: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    scope: ReadScope,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    width_px: Annotated[int, Query(ge=100, le=4000)] = 1200,
    layer: Annotated[
        str | None, Query(description="raw (the default) or corrected@latest", max_length=64)
    ] = None,
) -> ResidualOut:
    """Inputs minus outputs of a balance, or A − B of a two-member group, on the checks' grid
    and downsampled to the chart's bins (spec 018). Default window: the last 7 days of the
    members' data. `layer=corrected@latest` reads each member's corrected layer (spec 036).

    422 for a group of another kind with three or more members, and for `window_too_large`.
    """
    ref = layer_or_422(layer, versions=False)
    group = await groups_service.get_group(session, scope, _parse_id(group_id))
    if group is None:
        raise HTTPException(status_code=404, detail="series group not found")
    members = (await groups_service.members_of(session, [group.id]))[group.id]
    try:
        kind = compare.residual_kind(group, members)
    except compare.NoResidualError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    series, _ = await compare.series_by_id(session, scope, [m.series_id for m in members])
    found = await compare.extents(session, series)
    window = window_or_422(from_, to) or compare.default_window(found)
    balance = kind == "balance"
    versions = {s.id: (await version_or_422(session, s, ref))[0] for s in series}
    named: dict[str, Any] = (
        {} if ref.is_raw else {"layer": ref.name, "layer_versions": {str(k): v for k, v in versions.items()}}
    )
    if window is None:
        return ResidualOut(
            **named,
            kind=kind,
            grid_ns=0,
            window=None,
            ts=[],
            residual=[],
            band=BandOut(lo=[], hi=[]) if balance else None,
            missing=[str(m.series_id) for m in members],
        )
    try:
        compare.check_size(found, *window, request.app.state.settings.chart_max_rows)
    except series_chart.WindowTooLargeError as exc:
        raise HTTPException(status_code=422, detail="window_too_large") from exc
    cache = request.app.state.run_cache
    batches = {}
    for s in series:
        batch = await read_layer_or_503(cache, session, s, window, versions[s.id])
        if batch is not None:
            batches[str(s.id)] = batch
    try:
        out = await compare.group_residual(group, members, series, batches, *window, width_px)
    except compare.NoResidualError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ResidualOut(
        **named,
        kind=out.kind,
        grid_ns=out.grid_ns,
        window={"from": str(window[0]), "to": str(window[1])},
        ts=[str(t) for t in out.ts],
        residual=out.residual,
        band=BandOut(lo=out.lo, hi=out.hi) if out.lo is not None and out.hi is not None else None,
        missing=out.missing,
    )


class MonthShareOut(BaseModel):
    """One local month of the estimated share (spec 058)."""

    month: str
    intervals: int
    estimated: int
    share: float


class EstimatedShareOut(BaseModel):
    """`GET /api/series-groups/{id}/estimated-share`: a meter's interval series per month."""

    group_id: str
    group_name: str
    series_id: str
    external_id: str
    year: int
    timezone: str
    layer: str
    layer_version: int | None
    months: list[MonthShareOut]


@router.get("/{group_id}/estimated-share", response_model=EstimatedShareOut)
async def get_estimated_share(
    group_id: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    scope: ReadScope,
    year: Annotated[int | None, Query(ge=1971, le=2199)] = None,
    layer: Annotated[
        str | None, Query(description="raw (the default) or corrected@latest", max_length=64)
    ] = None,
) -> EstimatedShareOut:
    """The share of estimated samples of a meter's interval series, per calendar month of the
    workspace's timezone (spec 058); `year` defaults to the current year of that zone.
    `layer=corrected@latest` reads its corrected layer.

    422 for a group that is not `metering`, an invalid layer or version, and `window_too_large`.
    """
    ref = layer_or_422(layer)
    group = await groups_service.get_group(session, scope, _parse_id(group_id))
    if group is None:
        raise HTTPException(status_code=404, detail="series group not found")
    if group.kind != "metering":
        raise HTTPException(
            status_code=422,
            detail=[{"field": "kind", "message": "estimated share is for metering groups"}],
        )
    members = (await groups_service.members_of(session, [group.id]))[group.id]
    interval = next((m for m in members if m.role == "interval"), None)
    if interval is None:  # a metering group always has one; refuse rather than guess
        raise HTTPException(
            status_code=422,
            detail=[{"field": "members", "message": "metering group has no interval series"}],
        )
    found, missing = await compare.series_by_id(session, scope, [interval.series_id])
    if missing or not found:
        raise HTTPException(status_code=404, detail="series not found")
    series = found[0]
    workspace = await session.get(Workspace, scope.workspace_id)
    timezone = workspace.timezone if workspace is not None else "UTC"
    year = estimated_share.current_year(timezone) if year is None else year
    months = estimated_share.month_bounds(year, timezone)
    window = (months[0].start_ns, months[-1].end_ns)
    version = (await version_or_422(session, series, ref))[0]
    extent = await series_chart.extent(session, series.id)
    try:
        series_chart.check_size(extent, *window, request.app.state.settings.chart_max_rows)
    except series_chart.WindowTooLargeError as exc:
        raise HTTPException(status_code=422, detail="window_too_large") from exc
    batch = await read_layer_or_503(request.app.state.run_cache, session, series, window, version)
    counts = estimated_share.monthly_counts(batch, months)
    return EstimatedShareOut(
        group_id=str(group.id),
        group_name=group.name,
        series_id=str(series.id),
        external_id=series.external_id,
        year=year,
        timezone=timezone,
        layer=ref.name,
        layer_version=version,
        months=[
            MonthShareOut(month=c.month, intervals=c.intervals, estimated=c.estimated, share=c.share)
            for c in counts
        ],
    )


@router.patch("/{group_id}", response_model=GroupOut)
async def patch_group(
    group_id: str,
    patch: Annotated[GroupPatch, Body()],
    session: Annotated[AsyncSession, Depends(get_session)],
    scope: WriteScope,
) -> GroupOut:
    """Partial update of name, members and params; members are validated against the kind."""
    changes: dict[str, Any] = {}
    for field in patch.model_fields_set:
        value = getattr(patch, field)
        if value is None:
            raise HTTPException(
                status_code=422,
                detail=[{"loc": ["body", field], "msg": "may not be null", "type": "value_error"}],
            )
        changes[field] = _members_in(value) if field == "members" else value
    try:
        group = await groups_service.patch_group(
            session, scope, _parse_id(group_id), changes, now=datetime.now(UTC)
        )
    except groups_service.GroupError as exc:
        raise _unprocessable(exc) from exc
    except groups_service.GroupNameTakenError as exc:
        raise _conflict() from exc
    if group is None:
        raise HTTPException(status_code=404, detail="series group not found")
    return await _out(session, group)


@router.delete("/{group_id}", status_code=204)
async def delete_group(
    group_id: str, session: Annotated[AsyncSession, Depends(get_session)], scope: WriteScope
) -> Response:
    """Delete a group; findings it produced stay."""
    if not await groups_service.delete_group(session, scope, _parse_id(group_id)):
        raise HTTPException(status_code=404, detail="series group not found")
    return Response(status_code=204)
