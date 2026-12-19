"""Repair flow endpoints (spec 059): a workspace's scheduled repair pipelines, their manual
start and their run history.

Reading needs any role in the workspace; changing a flow, starting one or deleting it needs
its admin role, as publish targets and reports do: a flow approves and publishes corrections
under its approval policy, which is more than proposing one by hand.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip
from tabayyun.authz import ManageScope, Principal, ReadScope, Scope, get_principal, get_session
from tabayyun.db import for_org
from tabayyun.db.models import RepairFlow, RepairFlowRun
from tabayyun.routers.publishing import deps_of
from tabayyun.services import repair_flows
from tabayyun.services import runs as runs_service
from tabayyun.services.admin import audit

router = APIRouter(prefix="/api/repair-flows", tags=["repair_flows"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]
FIELDS = ("name", "dataset_id", "after_suite_id", "schedule", "enabled", "steps", "approval_policy")
# These fields have no "none": a null in a change is refused instead of meaning "unchanged".
NOT_NULL = ("name", "enabled", "steps", "approval_policy")


class FlowCreate(BaseModel):
    """Body of `POST /api/repair-flows`."""

    model_config = ConfigDict(extra="forbid")

    name: str
    dataset_id: str | None = None
    after_suite_id: str | None = None
    schedule: str | None = None
    enabled: bool = True
    steps: list[dict[str, Any]]
    approval_policy: str = "editor"


class FlowPatch(BaseModel):
    """Body of `PATCH /api/repair-flows/{id}`: any of the fields; a null `dataset_id`,
    `after_suite_id` or `schedule` removes it."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    dataset_id: str | None = None
    after_suite_id: str | None = None
    schedule: str | None = None
    enabled: bool | None = None
    steps: list[dict[str, Any]] | None = None
    approval_policy: str | None = None


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _refused(exc: repair_flows.FlowError) -> HTTPException:
    return HTTPException(status_code=422, detail=exc.errors)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="not found")


async def _flow(session: AsyncSession, scope: Scope, flow_id: str, *, lock: bool = False) -> RepairFlow:
    """The workspace's flow, or 404 (also for a malformed id)."""
    try:
        parsed = uuid.UUID(flow_id)
    except ValueError as exc:
        raise _not_found() from exc
    flow = await repair_flows.get_flow(session, scope, parsed, lock=lock)
    if flow is None:
        raise _not_found()
    return flow


async def _run(session: AsyncSession, flow: RepairFlow, run_id: str) -> RepairFlowRun:
    """One run of the flow, or 404."""
    try:
        parsed = uuid.UUID(run_id)
    except ValueError as exc:
        raise _not_found() from exc
    run = await repair_flows.get_run(session, flow, parsed)
    if run is None:
        raise _not_found()
    return run


def _data(body: FlowCreate | FlowPatch, base: repair_flows.FlowData | None = None) -> repair_flows.FlowData:
    """The flow's data from a create body, or from a patch body over `base`."""
    if isinstance(body, FlowCreate):
        return repair_flows.FlowData(**body.model_dump())
    assert base is not None
    values = {name: getattr(base, name) for name in FIELDS}
    for name in body.model_fields_set:
        values[name] = getattr(body, name)
    return repair_flows.FlowData(**values)


@router.get("")
async def list_flows(
    session: SessionDep,
    scope: ReadScope,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    """The workspace's repair flows, newest first."""
    try:
        found, next_cursor = await repair_flows.list_flows(session, scope, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"items": [repair_flows.flow_to_dict(f) for f in found], "next_cursor": next_cursor}


@router.post("", status_code=201)
async def create_flow(
    body: FlowCreate, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> dict[str, Any]:
    """Create a repair flow. 422 with the wrong fields, 409 `name_taken`."""
    try:
        flow = await repair_flows.create_flow(
            session, scope, principal.user_id, _data(body), now=runs_service.utc_now()
        )
    except repair_flows.FlowError as exc:
        raise _refused(exc) from exc
    except repair_flows.FlowNameTakenError as exc:
        raise HTTPException(status_code=409, detail="name_taken") from exc
    await audit.record(
        session,
        _actor(request, principal),
        "repair_flow.created",
        "repair_flow",
        flow.id,
        workspace_id=scope.workspace_id,
        details=repair_flows.audit_details(flow),
    )
    return repair_flows.flow_to_dict(flow)


@router.get("/{flow_id}")
async def get_flow(flow_id: str, session: SessionDep, scope: ReadScope) -> dict[str, Any]:
    """One repair flow."""
    return repair_flows.flow_to_dict(await _flow(session, scope, flow_id))


@router.patch("/{flow_id}")
async def patch_flow(
    flow_id: str,
    body: FlowPatch,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> dict[str, Any]:
    """Change the given fields of a flow; the result is validated as a whole."""
    flow = await _flow(session, scope, flow_id, lock=True)
    before = repair_flows.audit_details(flow)
    given = body.model_fields_set
    missing = [
        {"field": f, "message": "must not be null"}
        for f in NOT_NULL
        if f in given and getattr(body, f) is None
    ]
    if missing:
        raise HTTPException(status_code=422, detail=missing)
    data = _data(body, repair_flows.data_of(flow))
    try:
        await repair_flows.change_flow(session, scope, flow, data, now=runs_service.utc_now())
    except repair_flows.FlowError as exc:
        raise _refused(exc) from exc
    except repair_flows.FlowNameTakenError as exc:
        raise HTTPException(status_code=409, detail="name_taken") from exc
    after = repair_flows.audit_details(flow)
    if after != before:
        await audit.record(
            session,
            _actor(request, principal),
            "repair_flow.updated",
            "repair_flow",
            flow.id,
            workspace_id=scope.workspace_id,
            details=audit.change(before, after),
        )
    return repair_flows.flow_to_dict(flow)


@router.delete("/{flow_id}", status_code=204)
async def delete_flow(
    flow_id: str, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> Response:
    """Delete a flow and its runs."""
    flow = await _flow(session, scope, flow_id, lock=True)
    details = repair_flows.audit_details(flow)
    await repair_flows.delete_flow(session, flow)
    await audit.record(
        session,
        _actor(request, principal),
        "repair_flow.deleted",
        "repair_flow",
        flow.id,
        workspace_id=scope.workspace_id,
        details=details,
    )
    return Response(status_code=204)


@router.post("/{flow_id}/run", status_code=202)
async def run_flow(
    flow_id: str,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> dict[str, Any]:
    """Start the flow now: 202 with the new run. With inline jobs the run is done before the
    answer, which then carries its status and summary."""
    flow = await _flow(session, scope, flow_id)
    state = request.app.state
    inline = bool(state.settings.inline_jobs)
    now = runs_service.utc_now()
    run = await repair_flows.start_run(
        session, flow, trigger="manual", user_id=principal.user_id, now=now, defer=not inline
    )
    flow.last_run_at = now
    await audit.record(
        session,
        _actor(request, principal),
        "repair_flow.run",
        "repair_flow",
        flow.id,
        workspace_id=scope.workspace_id,
        details={"run_id": str(run.id), "trigger": "manual"},
    )
    if not inline:
        return repair_flows.run_to_dict(run, summary=True)
    run_id = run.id
    await session.commit()
    await repair_flows.execute_run(
        for_org(state.session_factory, scope.org_id),
        run_id,
        state.run_cache,
        deps_of(state),
        state.settings.correction_max_rows,
        now=now,
        inline=True,
    )
    async with for_org(state.session_factory, scope.org_id)() as fresh, fresh.begin():
        finished = await fresh.get(RepairFlowRun, run_id)
        return repair_flows.run_to_dict(finished or run, summary=True)


@router.get("/{flow_id}/runs")
async def list_runs(
    flow_id: str,
    session: SessionDep,
    scope: ReadScope,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """The flow's runs, newest first, without their summaries."""
    flow = await _flow(session, scope, flow_id)
    try:
        found, next_cursor = await repair_flows.list_runs(session, flow, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"items": [repair_flows.run_to_dict(r) for r in found], "next_cursor": next_cursor}


@router.get("/{flow_id}/runs/{run_id}")
async def get_run(flow_id: str, run_id: str, session: SessionDep, scope: ReadScope) -> dict[str, Any]:
    """One run of the flow with its summary."""
    flow = await _flow(session, scope, flow_id)
    return repair_flows.run_to_dict(await _run(session, flow, run_id), summary=True)
