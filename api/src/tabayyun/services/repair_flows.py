"""Repair flows (spec 059, ADR-0010): a scheduled pipeline of repair blocks over a dataset.

A flow is a workspace's list of steps — core repair operations in order, optionally followed
by a `publish` step naming the targets to write to — run on a cron schedule, on request, or
after a successful run of a suite. Each repair step becomes one Correction per series of the
dataset over the dataset's window resolved at the run's time: the common cases say "the last
day" in the dataset's window policy and the flow runs nightly.

The approval policy decides who makes the correction the layer: `auto` approves each
computed correction as the flow (no deciding user, the note names the flow); `editor` leaves
them `computed` for an editor and takes one repair step per flow, because steps are computed
on the latest approved layer and only chain when the flow approves them itself. With `auto`,
the approved layer is re-scored and, when the flow has a publish step, published to the live
targets of that step; nothing is published when a step failed. A series or a step that fails
is recorded in the run's summary and does not stop the other series.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
import tabayyun_core
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.authz.scope import Scope
from tabayyun.db import for_org
from tabayyun.db.models import (
    REPAIR_FLOW_NAME_MAX,
    REPAIR_FLOW_POLICIES,
    CheckSuite,
    Correction,
    Dataset,
    DatasetSeries,
    PublishTarget,
    RepairFlow,
    RepairFlowRun,
    Run,
    Series,
)
from tabayyun.jobs.names import RUN_REPAIR_FLOW_TASK
from tabayyun.jobs.partitions import run_queue
from tabayyun.services import corrections, publishing, rescoring, suites
from tabayyun.services import datasets as datasets_service
from tabayyun.services import runs as runs_service
from tabayyun.services.cache import RunCache
from tabayyun.services.pagination import decode_keyset, encode_keyset
from tabayyun.services.runs import DEFER_JOB_SQL, job_lock
from tabayyun.services.timeconv import datetime_to_ns

log = structlog.get_logger()

MAX_NAME = REPAIR_FLOW_NAME_MAX
MAX_SCHEDULE = 256
MAX_STEPS = 8
MAX_OP = 64
MAX_PUBLISH_TARGETS = 50
AUTO = "auto"
EDITOR = "editor"
PUBLISH = "publish"
CLAIM_DUE_SQL = text("SELECT flow_id, org_id FROM tabayyun_claim_due_repair_flows(:now)")
MISSING_DATASET = "dataset_missing"


# The series a flow's steps are checked against when the flow is saved: no series is known
# yet, so it has what an operation may ask of one (a location for `impute.clear_sky`, spec
# 066) and only the step's own parameters are judged. What a member series lacks at run time
# is that step's error then.
FLOW_STEP_META: dict[str, Any] = {"id": "repair-flow", "latitude": 0.0, "longitude": 0.0}


class FlowError(ValueError):
    """The request's fields are refused; `errors` is the list of `{field, message}`."""

    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("; ".join(f"{e['field']}: {e['message']}" for e in errors))
        self.errors = errors


class FlowNameTakenError(Exception):
    """Another flow of the workspace has this name, ignoring case (409)."""


@dataclass(frozen=True)
class FlowData:
    """The writable fields of a flow, as the API takes them."""

    name: str
    dataset_id: str | None
    after_suite_id: str | None
    schedule: str | None
    enabled: bool
    steps: Any
    approval_policy: str


@dataclass(frozen=True)
class Clean:
    """A validated flow as it is stored."""

    name: str
    dataset_id: uuid.UUID | None
    after_suite_id: uuid.UUID | None
    schedule: str | None
    enabled: bool
    steps: list[dict[str, Any]]
    approval_policy: str


# Validation


def _one_line(value: str) -> bool:
    """Whether the text has no control character: no line break, no NUL, nothing invisible."""
    return value.isprintable()


def _uuid_of(value: object, field: str, problem: Callable[[str, str], None]) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        problem(field, "must be a UUID")
        return None


def _publish_params(
    params: Mapping[str, Any], where: str, problem: Callable[[str, str], None]
) -> dict[str, Any] | None:
    """A `publish` step's parameters: `target_ids`, empty meaning every enabled target."""
    unknown = sorted(set(params) - {"target_ids"})
    if unknown:
        problem(f"{where}.params", f"unknown field `{unknown[0]}`")
        return None
    raw = params.get("target_ids", [])
    if not isinstance(raw, list) or len(raw) > MAX_PUBLISH_TARGETS:
        problem(f"{where}.params.target_ids", f"must be a list of at most {MAX_PUBLISH_TARGETS} target ids")
        return None
    ids: list[str] = []
    for value in raw:
        try:
            ids.append(str(uuid.UUID(str(value))))
        except ValueError:
            problem(f"{where}.params.target_ids", "every id must be a UUID")
            return None
    if len(set(ids)) != len(ids):
        problem(f"{where}.params.target_ids", "ids must not repeat")
        return None
    return {"target_ids": ids}


def _validated_steps(steps: object, problem: Callable[[str, str], None]) -> list[dict[str, Any]]:
    """The flow's steps in their stored form (`*_ns` parameters as integers), or what is
    wrong with them as entries of `problem`. Each repair step is checked by the core against a
    series-less metadata: an operation that needs limits of a series names them here."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        problem("steps", f"must be a list of 1 to {MAX_STEPS} steps")
        return []
    out: list[dict[str, Any]] = []
    seen_publish = False
    for index, raw in enumerate(steps):
        where = f"steps[{index}]"
        if not isinstance(raw, Mapping) or "op" not in raw or set(raw) - {"op", "params"}:
            problem(where, "must be an object with `op` and optional `params`")
            continue
        op = raw.get("op")
        params = raw.get("params", {})
        if not isinstance(op, str) or not op or len(op) > MAX_OP:
            problem(f"{where}.op", "must name a repair operation")
            continue
        if not isinstance(params, Mapping):
            problem(f"{where}.params", "must be an object")
            continue
        if op == PUBLISH:
            if seen_publish:
                problem(where, "a flow has one publish step")
                continue
            seen_publish = True
            if index != len(steps) - 1:
                problem(where, "publish must be the last step")
                continue
            if not out:
                problem(where, "publish must follow a repair step")
                continue
            cleaned = _publish_params(params, where, problem)
            if cleaned is not None:
                out.append({"op": PUBLISH, "params": cleaned})
            continue
        try:
            stored = corrections.params_in(params)
        except corrections.InvalidCorrectionError as exc:
            problem(f"{where}.params", str(exc))
            continue
        try:
            tabayyun_core.validate_repair(FLOW_STEP_META, corrections.operation(op, stored))
        except (ValueError, TypeError) as exc:
            problem(where, corrections.first_line(exc))
            continue
        out.append({"op": op, "params": stored})
    return out


def validate(data: FlowData) -> Clean:
    """The flow in its stored form.

    Raises:
        FlowError: one entry per wrong field.
    """
    errors: list[dict[str, str]] = []

    def problem(field: str, message: str) -> None:
        errors.append({"field": field, "message": message})

    name = data.name.strip() if isinstance(data.name, str) else ""
    if not 1 <= len(name) <= MAX_NAME:
        problem("name", f"must have 1 to {MAX_NAME} characters")
    elif not _one_line(name):
        problem("name", "must be one line without control characters")
    dataset_id = _uuid_of(data.dataset_id, "dataset_id", problem)
    after_suite_id = _uuid_of(data.after_suite_id, "after_suite_id", problem)
    schedule: str | None = None
    try:
        schedule = suites.validate_schedule(data.schedule, min_interval=suites.MIN_INTERVAL)
    except suites.SuiteError as exc:
        problem("schedule", exc.message)
    if data.approval_policy not in REPAIR_FLOW_POLICIES:
        problem("approval_policy", f"must be one of {', '.join(REPAIR_FLOW_POLICIES)}")
    steps = _validated_steps(data.steps, problem)
    # Each step is computed on the series' latest approved layer: under `editor` nothing is
    # approved between two steps, so a second one would be computed on the same base and be
    # stale as soon as the editor decides the first. A pipeline needs `auto`.
    repair_steps = [s for s in steps if s["op"] != PUBLISH]
    if data.approval_policy == EDITOR and len(repair_steps) > 1:
        problem("steps", "an editor flow has one repair step; several steps need the auto policy")
    if errors:
        raise FlowError(errors)
    return Clean(
        name=name,
        dataset_id=dataset_id,
        after_suite_id=after_suite_id,
        schedule=schedule,
        enabled=bool(data.enabled),
        steps=steps,
        approval_policy=data.approval_policy,
    )


def publish_target_ids(steps: Sequence[Mapping[str, Any]]) -> list[str] | None:
    """The ids of the flow's publish step; `[]` when it publishes to every enabled target,
    None when the flow has no publish step."""
    if not steps or steps[-1].get("op") != PUBLISH:
        return None
    params = steps[-1].get("params") or {}
    return [str(v) for v in params.get("target_ids") or []]


async def _check_refs(session: AsyncSession, scope: Scope, clean: Clean) -> None:
    """The dataset, suite and publish targets the flow names exist in the workspace.

    Raises:
        FlowError: one entry per unknown reference.
    """
    errors: list[dict[str, str]] = []
    if clean.dataset_id is not None:
        dataset = await datasets_service.get_dataset(session, scope, clean.dataset_id)
        if dataset is None:
            errors.append({"field": "dataset_id", "message": "unknown dataset"})
    if clean.after_suite_id is not None:
        found = await session.scalar(
            select(CheckSuite.id).where(
                CheckSuite.id == clean.after_suite_id, CheckSuite.workspace_id == scope.workspace_id
            )
        )
        if found is None:
            errors.append({"field": "after_suite_id", "message": "unknown suite"})
    ids = publish_target_ids(clean.steps)
    if ids:
        known = set(
            (
                await session.execute(
                    select(PublishTarget.id).where(
                        PublishTarget.workspace_id == scope.workspace_id,
                        PublishTarget.id.in_([uuid.UUID(v) for v in ids]),
                    )
                )
            )
            .scalars()
            .all()
        )
        missing = [v for v in ids if uuid.UUID(v) not in known]
        if missing:
            errors.append({"field": "steps", "message": "unknown publish target"})
    if errors:
        raise FlowError(errors)


async def _name_taken(session: AsyncSession, scope: Scope, name: str, *, but: uuid.UUID | None) -> bool:
    """Whether another flow of the workspace has this name, ignoring case."""
    stmt = select(RepairFlow.id).where(
        RepairFlow.workspace_id == scope.workspace_id, func.lower(RepairFlow.name) == name.lower()
    )
    if but is not None:
        stmt = stmt.where(RepairFlow.id != but)
    return (await session.execute(stmt.limit(1))).first() is not None


async def _flush_or_taken(session: AsyncSession, flow: RepairFlow) -> None:
    """Flush the flow; a unique violation on the name is `FlowNameTakenError`."""
    try:
        await session.flush()
    except IntegrityError as exc:
        if "uq_repair_flows_workspace_id_lower_name" in str(exc.orig):
            raise FlowNameTakenError from exc
        raise


def _apply(flow: RepairFlow, clean: Clean) -> None:
    flow.name = clean.name
    flow.dataset_id = clean.dataset_id
    flow.after_suite_id = clean.after_suite_id
    flow.schedule = clean.schedule
    flow.enabled = clean.enabled
    flow.steps = clean.steps
    flow.approval_policy = clean.approval_policy


async def create_flow(
    session: AsyncSession, scope: Scope, user_id: uuid.UUID | None, data: FlowData, *, now: datetime
) -> RepairFlow:
    """A new flow; its first firing is the first of its schedule after `now`.

    Raises:
        FlowError: with the wrong fields or an unknown reference.
        FlowNameTakenError: another flow of the workspace has the name.
    """
    clean = validate(data)
    await _check_refs(session, scope, clean)
    if await _name_taken(session, scope, clean.name, but=None):
        raise FlowNameTakenError
    flow = RepairFlow(
        id=uuid.uuid4(),
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        name=clean.name,
        dataset_id=clean.dataset_id,
        after_suite_id=clean.after_suite_id,
        schedule=clean.schedule,
        enabled=clean.enabled,
        steps=clean.steps,
        approval_policy=clean.approval_policy,
        next_run_at=suites.next_run(clean.schedule, clean.enabled, now),
        created_by=user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(flow)
    await _flush_or_taken(session, flow)
    return flow


def data_of(flow: RepairFlow) -> FlowData:
    """The flow's stored values as `FlowData` (parameters as the API gives them)."""
    steps = [
        {"op": str(s["op"]), "params": corrections.params_out(s.get("params") or {})} for s in flow.steps
    ]
    return FlowData(
        name=flow.name,
        dataset_id=None if flow.dataset_id is None else str(flow.dataset_id),
        after_suite_id=None if flow.after_suite_id is None else str(flow.after_suite_id),
        schedule=flow.schedule,
        enabled=flow.enabled,
        steps=steps,
        approval_policy=flow.approval_policy,
    )


async def change_flow(
    session: AsyncSession, scope: Scope, flow: RepairFlow, data: FlowData, *, now: datetime
) -> RepairFlow:
    """Change a flow to `data`; the next firing is recomputed from `now`.

    Raises:
        FlowError: with the wrong fields or an unknown reference.
        FlowNameTakenError: another flow of the workspace has the name.
    """
    clean = validate(data)
    await _check_refs(session, scope, clean)
    if await _name_taken(session, scope, clean.name, but=flow.id):
        raise FlowNameTakenError
    _apply(flow, clean)
    flow.next_run_at = suites.next_run(clean.schedule, clean.enabled, now)
    flow.updated_at = now
    await _flush_or_taken(session, flow)
    return flow


async def get_flow(
    session: AsyncSession, scope: Scope, flow_id: uuid.UUID, *, lock: bool = False
) -> RepairFlow | None:
    """One flow of the workspace, or None."""
    stmt = select(RepairFlow).where(RepairFlow.id == flow_id, RepairFlow.workspace_id == scope.workspace_id)
    if lock:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_flows(
    session: AsyncSession, scope: Scope, *, limit: int, cursor: str | None
) -> tuple[list[RepairFlow], str | None]:
    """The workspace's flows newest first; keyset pagination. Raises ValueError on a bad cursor."""
    stmt = select(RepairFlow).where(RepairFlow.workspace_id == scope.workspace_id)
    if cursor is not None:
        ts, last_id = decode_keyset(cursor)
        stmt = stmt.where(
            (RepairFlow.created_at < ts) | ((RepairFlow.created_at == ts) & (RepairFlow.id < last_id))
        )
    stmt = stmt.order_by(RepairFlow.created_at.desc(), RepairFlow.id.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    next_cursor = encode_keyset(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def delete_flow(session: AsyncSession, flow: RepairFlow) -> None:
    """Delete a flow; its runs go with it."""
    await session.delete(flow)


async def list_runs(
    session: AsyncSession, flow: RepairFlow, *, limit: int, cursor: str | None
) -> tuple[list[RepairFlowRun], str | None]:
    """The flow's runs newest first, without their summary; keyset pagination."""
    stmt = select(RepairFlowRun).where(RepairFlowRun.flow_id == flow.id)
    if cursor is not None:
        ts, last_id = decode_keyset(cursor)
        stmt = stmt.where(
            (RepairFlowRun.created_at < ts)
            | ((RepairFlowRun.created_at == ts) & (RepairFlowRun.id < last_id))
        )
    stmt = stmt.order_by(RepairFlowRun.created_at.desc(), RepairFlowRun.id.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    next_cursor = encode_keyset(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def get_run(session: AsyncSession, flow: RepairFlow, run_id: uuid.UUID) -> RepairFlowRun | None:
    """One run of the flow, or None."""
    stmt = select(RepairFlowRun).where(RepairFlowRun.id == run_id, RepairFlowRun.flow_id == flow.id)
    return (await session.execute(stmt)).scalar_one_or_none()


def flow_to_dict(flow: RepairFlow) -> dict[str, Any]:
    """A flow as the API returns it."""
    return {
        "id": str(flow.id),
        "name": flow.name,
        "dataset_id": None if flow.dataset_id is None else str(flow.dataset_id),
        "after_suite_id": None if flow.after_suite_id is None else str(flow.after_suite_id),
        "schedule": flow.schedule,
        "enabled": flow.enabled,
        "approval_policy": flow.approval_policy,
        "steps": [
            {"op": s["op"], "params": corrections.params_out(s.get("params") or {})} for s in flow.steps
        ],
        "next_run_at": flow.next_run_at,
        "last_run_at": flow.last_run_at,
        "created_by": None if flow.created_by is None else str(flow.created_by),
        "created_at": flow.created_at,
        "updated_at": flow.updated_at,
    }


def run_to_dict(run: RepairFlowRun, *, summary: bool = False) -> dict[str, Any]:
    """A run as the API returns it; its summary only where it is asked for."""
    out: dict[str, Any] = {
        "id": str(run.id),
        "flow_id": str(run.flow_id),
        "trigger": run.trigger,
        "status": run.status,
        "error": run.error,
        "created_by": None if run.created_by is None else str(run.created_by),
        "created_at": run.created_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
    }
    if summary:
        out["summary"] = run.summary
    return out


def audit_details(flow: RepairFlow) -> dict[str, Any]:
    """What the audit log keeps of a flow, steps and their parameters included so that a
    changed step is a changed detail."""
    return {
        "name": flow.name,
        "dataset_id": None if flow.dataset_id is None else str(flow.dataset_id),
        "after_suite_id": None if flow.after_suite_id is None else str(flow.after_suite_id),
        "schedule": flow.schedule,
        "enabled": flow.enabled,
        "approval_policy": flow.approval_policy,
        "steps": [{"op": str(s["op"]), "params": dict(s.get("params") or {})} for s in flow.steps],
    }


# Starting runs


async def start_run(
    session: AsyncSession,
    flow: RepairFlow,
    *,
    trigger: str,
    user_id: uuid.UUID | None,
    now: datetime,
    defer: bool = True,
) -> RepairFlowRun:
    """Store a new run of the flow in `running`, and with `defer` queue its job in the
    caller's transaction."""
    run = RepairFlowRun(
        id=uuid.uuid4(),
        org_id=flow.org_id,
        workspace_id=flow.workspace_id,
        flow_id=flow.id,
        trigger=trigger,
        status="running",
        summary={},
        created_by=user_id,
        created_at=now,
    )
    session.add(run)
    await session.flush()
    if defer:
        args = {"run_id": str(run.id), "org_id": str(flow.org_id)}
        # The run queue of the flow's workspace, as the suite run it may follow (spec 091).
        await session.execute(
            DEFER_JOB_SQL,
            {
                "queue": run_queue(flow.workspace_id),
                "task": RUN_REPAIR_FLOW_TASK,
                "lock": job_lock("flow_run", run.id),
                "args": json.dumps(args),
            },
        )
    return run


async def enqueue_after_suite(session: AsyncSession, run_id: uuid.UUID) -> list[uuid.UUID]:
    """Start every enabled flow that runs after the suite of this successful run (spec 059),
    in the caller's transaction; returns the flows. Called by `dataset_runs._persist`; does
    nothing for a run without a suite."""
    row = (
        await session.execute(select(Run.suite_id, Run.org_id, Run.workspace_id).where(Run.id == run_id))
    ).first()
    if row is None or row.suite_id is None:
        return []
    flows = list(
        (
            await session.execute(
                select(RepairFlow)
                .where(
                    RepairFlow.after_suite_id == row.suite_id,
                    RepairFlow.workspace_id == row.workspace_id,
                    RepairFlow.enabled,
                )
                .order_by(RepairFlow.created_at, RepairFlow.id)
            )
        ).scalars()
    )
    now = runs_service.utc_now()
    for flow in flows:
        flow.last_run_at = now
        await start_run(session, flow, trigger="after_suite", user_id=None, now=now, defer=True)
    return [flow.id for flow in flows]


async def queue_due_flow(
    factory: async_sessionmaker[AsyncSession], flow_id: uuid.UUID, now: datetime
) -> bool:
    """Set a claimed flow's next firing (the first after `now`, so downtime gives one run and
    not one per missed firing) and queue its run, in one transaction. `factory` must be in the
    flow's org. False when the flow changed since the claim and has no schedule any more."""
    async with factory() as session, session.begin():
        flow = await session.get(RepairFlow, flow_id, with_for_update=True)
        if flow is None or not flow.enabled or flow.schedule is None:
            return False
        flow.next_run_at = suites.next_run(flow.schedule, flow.enabled, now)
        flow.last_run_at = now
        await start_run(session, flow, trigger="schedule", user_id=None, now=now, defer=True)
    return True


async def fire_due_flows(factory: async_sessionmaker[AsyncSession], now: datetime) -> list[uuid.UUID]:
    """One scheduler tick: a run for every due flow. Returns the flows started."""
    async with factory() as session, session.begin():
        rows = await session.execute(CLAIM_DUE_SQL, {"now": now})
        due = [(r.flow_id, r.org_id) for r in rows]
    queued: list[uuid.UUID] = []
    for flow_id, org_id in due:
        try:
            if await queue_due_flow(for_org(factory, org_id), flow_id, now):
                queued.append(flow_id)
        except Exception:
            # A flow that cannot be queued must not cost the others their tick; the claim's
            # lease makes this one due again after the recovery time (spec 059).
            log.exception("repair_flow.queue_failed", flow_id=str(flow_id))
    return queued


# Running one flow


@dataclass(frozen=True)
class _Plan:
    """What one run of a flow does, read in one transaction before the series work."""

    flow_id: uuid.UUID
    flow_name: str
    org_id: uuid.UUID
    workspace_id: uuid.UUID
    policy: str
    steps: list[dict[str, Any]]
    has_publish: bool
    targets: list[uuid.UUID]
    publish_errors: list[str]
    start_ns: int
    end_ns: int
    series: list[tuple[uuid.UUID, str]]


def _note_publish_error(plan: _Plan, message: str) -> None:
    """Record a publish target that could not be written, once per run (a target can fail for
    every series, the run names it once)."""
    if message not in plan.publish_errors:
        plan.publish_errors.append(message)


async def _finish(
    session: AsyncSession,
    run: RepairFlowRun,
    status: str,
    now: datetime,
    *,
    error: str | None = None,
    summary: dict[str, Any] | None = None,
    started_at: datetime | None = None,
) -> str:
    run.status = status
    run.error = error
    run.started_at = run.started_at or started_at or now
    run.finished_at = now
    if summary is not None:
        run.summary = summary
    await session.flush()
    return status


async def _resolve_targets(
    session: AsyncSession, flow: RepairFlow, publish_step: Mapping[str, Any] | None
) -> tuple[list[uuid.UUID], list[str]]:
    """The publish step's live targets and what was wrong with the others. No publish step,
    no targets."""
    if publish_step is None:
        return [], []
    raw = (publish_step.get("params") or {}).get("target_ids") or []
    if not raw:
        rows = await session.execute(
            select(PublishTarget.id)
            .where(PublishTarget.workspace_id == flow.workspace_id, PublishTarget.enabled)
            .order_by(PublishTarget.name, PublishTarget.id)
        )
        return list(rows.scalars()), []
    wanted = [uuid.UUID(str(v)) for v in raw]
    found = {
        t.id: t
        for t in (
            await session.execute(
                select(PublishTarget).where(
                    PublishTarget.workspace_id == flow.workspace_id, PublishTarget.id.in_(wanted)
                )
            )
        ).scalars()
    }
    targets: list[uuid.UUID] = []
    errors: list[str] = []
    for target_id in wanted:
        target = found.get(target_id)
        if target is None:
            errors.append(f"publish target {target_id} not found")
        elif not target.enabled:
            errors.append(f"publish target {target.name} is disabled")
        else:
            targets.append(target_id)
    return targets, errors


async def _plan_run(
    factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, now: datetime
) -> _Plan | str:
    """Read the run's plan in one transaction; a string is the run-level failure."""
    async with factory() as session, session.begin():
        run = await session.get(RepairFlowRun, run_id, with_for_update=True)
        if run is None:
            return "missing"
        if run.status != "running":
            return run.status
        flow = await session.get(RepairFlow, run.flow_id)
        if flow is None:
            return await _finish(session, run, "failed", now, error="flow_deleted")
        dataset = None if flow.dataset_id is None else await session.get(Dataset, flow.dataset_id)
        if dataset is None or dataset.workspace_id != flow.workspace_id:
            return await _finish(session, run, "failed", now, error=MISSING_DATASET)
        try:
            start_dt, end_dt = datasets_service.resolve_window(dataset.window_policy, now)
            start_ns, end_ns = datetime_to_ns(start_dt), datetime_to_ns(end_dt)
        except (datasets_service.DatasetError, ValueError, OverflowError) as exc:
            return await _finish(session, run, "failed", now, error=runs_service.error_line(exc))
        members = [
            (series_id, external_id)
            for series_id, external_id in (
                await session.execute(
                    select(Series.id, Series.external_id)
                    .join(DatasetSeries, DatasetSeries.series_id == Series.id)
                    .where(DatasetSeries.dataset_id == dataset.id)
                    .order_by(Series.external_id, Series.id)
                )
            ).all()
        ]
        if not members:
            return await _finish(session, run, "failed", now, error="dataset has no series")
        steps = [{"op": str(s["op"]), "params": dict(s.get("params") or {})} for s in flow.steps]
        has_publish = bool(steps) and steps[-1]["op"] == PUBLISH
        publish_step = steps[-1] if has_publish else None
        targets, publish_errors = await _resolve_targets(session, flow, publish_step)
        repair_steps = steps[:-1] if has_publish else steps
        plan = _Plan(
            flow_id=flow.id,
            flow_name=flow.name,
            org_id=flow.org_id,
            workspace_id=flow.workspace_id,
            policy=flow.approval_policy,
            steps=repair_steps,
            has_publish=has_publish,
            targets=targets,
            publish_errors=publish_errors,
            start_ns=start_ns,
            end_ns=end_ns,
            series=members,
        )
    return plan


async def _propose_step(
    factory: async_sessionmaker[AsyncSession], plan: _Plan, step: Mapping[str, Any], series_id: uuid.UUID
) -> tuple[uuid.UUID, int, str] | str:
    """Propose one step as a correction of the series; a string is why it was refused."""
    op = str(step["op"])
    params = dict(step.get("params") or {})
    async with factory() as session, session.begin():
        series = await session.get(Series, series_id)
        if series is None:
            return "series_missing"
        try:
            proposal = corrections.validate(
                series,
                method=op,
                params=params,
                from_=str(plan.start_ns),
                to=str(plan.end_ns),
                reason=f"RepairFlow {plan.flow_name}"[: corrections.MAX_REASON],
            )
            # The proposal can be refused too: a power curve needs the turbine's wind speed.
            correction = await corrections.propose(session, series, proposal, user_id=None, defer=False)
        except corrections.InvalidCorrectionError as exc:
            return corrections.first_line(exc)
        return correction.id, correction.version, correction.method


async def _approve(
    factory: async_sessionmaker[AsyncSession], correction_id: uuid.UUID, flow_name: str
) -> str | None:
    """Approve a computed correction as the flow; the error code, or None when approved."""
    async with factory() as session, session.begin():
        correction = await session.get(Correction, correction_id)
        if correction is None:
            return "correction_missing"
        try:
            await corrections.approve(
                session, correction, user_id=None, note=f"RepairFlow {flow_name}"[: corrections.MAX_REASON]
            )
        except corrections.CorrectionError as exc:
            return exc.code
        return None


async def _outcome(
    factory: async_sessionmaker[AsyncSession], correction_id: uuid.UUID
) -> tuple[str, str | None]:
    """The correction's status and error after its computation or approval."""
    async with factory() as session:
        correction = await session.get(Correction, correction_id)
        if correction is None:
            return "missing", None
        return correction.status, correction.error


async def _run_series(
    factory: async_sessionmaker[AsyncSession],
    plan: _Plan,
    series_id: uuid.UUID,
    external_id: str,
    cache: RunCache,
    deps: publishing.Deps,
    max_rows: int,
    *,
    inline: bool,
    entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One series through the repair steps and the optional publish step; errors are kept
    on the entry and never raise. `entry` is filled in place, so the caller keeps the
    corrections done before an unexpected error."""
    if entry is None:
        entry = _series_entry(series_id, external_id)
    log_ = log.bind(series_id=str(series_id), flow_id=str(plan.flow_id))
    last_approved: uuid.UUID | None = None
    try:
        for step in plan.steps:
            made = await _propose_step(factory, plan, step, series_id)
            if isinstance(made, str):
                entry["error"] = made
                break
            correction_id, version, method = made
            record: dict[str, Any] = {
                "id": str(correction_id),
                "version": version,
                "method": method,
                "status": "proposed",
            }
            entry["corrections"].append(record)
            await corrections.compute(factory, correction_id, cache, max_rows)
            status, error = await _outcome(factory, correction_id)
            record["status"] = status
            if error:
                record["error"] = error
            if status == "failed":
                entry["error"] = error or "the correction failed"
                log_.info("repair_flow.step_failed", correction_id=str(correction_id), error=entry["error"])
                break
            if status != "computed":
                entry["error"] = f"the correction ended {status}"
                break
            if plan.policy != AUTO:
                continue
            refused = await _approve(factory, correction_id, plan.flow_name)
            approved_status, approved_error = await _outcome(factory, correction_id)
            record["status"] = approved_status
            if approved_status != "approved":
                entry["error"] = refused or approved_error or f"the correction is {approved_status}"
                break
            entry["approved"] += 1
            last_approved = correction_id
    except Exception as exc:
        # An unexpected error (an engine error escaping a step) stays on the entry; what the
        # series approved before it is re-scored below and is never published.
        log.exception("repair_flow.steps_raised")
        entry["error"] = runs_service.error_line(exc)
    if entry["approved"]:
        if inline:
            try:
                await rescoring.rescore(factory, series_id, cache, max_rows)
            except SQLAlchemyError:
                log.exception("repair_flow.rescore_failed", series_id=str(series_id))
        pubs: list[uuid.UUID] = []
        async with factory() as session, session.begin():
            if not inline:
                await rescoring.enqueue(session, series_id, plan.org_id, plan.workspace_id)
            series = await session.get(Series, series_id)
            if series is not None and plan.has_publish and entry["error"] is None:
                for target_id in plan.targets:
                    target = await session.get(PublishTarget, target_id)
                    if target is None or target.workspace_id != plan.workspace_id:
                        _note_publish_error(plan, f"publish target {target_id} not found")
                        continue
                    if not target.enabled:
                        _note_publish_error(plan, f"publish target {target.name} is disabled")
                        continue
                    try:
                        publication = await publishing.request(
                            session,
                            series,
                            target,
                            user_id=None,
                            defer=not inline,
                            correction_id=last_approved,
                        )
                        pubs.append(publication.id)
                        entry["publications"] += 1
                    except publishing.TargetError as exc:
                        _note_publish_error(plan, f"publish target {target.name}: {exc.code}")
                        continue
        if inline:
            for publication_id in pubs:
                try:
                    await publishing.publish(factory, publication_id, deps)
                except SQLAlchemyError:
                    log.exception("repair_flow.publish_failed", publication_id=str(publication_id))
    return entry


def _series_entry(series_id: uuid.UUID, external_id: str) -> dict[str, Any]:
    """A series' entry in the run summary, before any step ran."""
    return {
        "id": str(series_id),
        "external_id": external_id,
        "corrections": [],
        "approved": 0,
        "publications": 0,
        "error": None,
    }


def _totals(series: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The run summary's counts."""
    return {
        "corrections": sum(len(e["corrections"]) for e in series),
        "approved": sum(int(e["approved"]) for e in series),
        "publications": sum(int(e["publications"]) for e in series),
        "failed": sum(1 for e in series if e["error"] is not None),
    }


async def execute_run(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    cache: RunCache,
    deps: publishing.Deps,
    max_rows: int,
    *,
    now: datetime | None = None,
    inline: bool = False,
    again: bool = False,
) -> str:
    """The `run_repair_flow` job: run one flow from its run's row to a terminal status.
    `factory` must be in the flow's org. Returns the run's status.

    Never raises for a flow's own failures: they are recorded on the run or in its summary.
    Safe to call twice: a run that is not `running` is left alone. With `inline` (the inline
    jobs mode of the API, no worker) the re-scoring and the publications this run approves
    are done here instead of being queued.

    With `again` (the job was queued again after its worker died, spec 091) a run that is
    still `running` ends as `failed` with `worker lost` and is not run a second time: the
    first execution may have approved corrections, and the steps run again would lay new
    ones over them. What it approved stays; the flow's next firing makes the next run.
    """
    started = now or runs_service.utc_now()
    if again:
        async with factory() as session, session.begin():
            lost = await session.get(RepairFlowRun, run_id, with_for_update=True)
            if lost is None:
                return "missing"
            if lost.status != "running":
                return lost.status
            await _finish(session, lost, "failed", started, error=runs_service.WORKER_LOST)
        log.warning("repair_flow.worker_lost", run_id=str(run_id))
        return "failed"
    plan = await _plan_run(factory, run_id, started)
    if not isinstance(plan, _Plan):
        return plan
    series: list[dict[str, Any]] = []
    for series_id, external_id in plan.series:
        entry = _series_entry(series_id, external_id)
        try:
            await _run_series(
                factory,
                plan,
                series_id,
                external_id,
                cache,
                deps,
                max_rows,
                inline=inline,
                entry=entry,
            )
        except Exception as exc:
            # A series' unexpected error (a dropped connection, an engine error) is kept on
            # its entry; the others still run and the run still finishes (spec 059).
            log.exception("repair_flow.series_failed", series_id=str(series_id), flow_id=str(plan.flow_id))
            entry["error"] = runs_service.error_line(exc)
        series.append(entry)
    totals = _totals(series)
    all_failed = bool(series) and all(e["error"] is not None for e in series)
    status = "failed" if all_failed else "done"
    error = series[0]["error"] if all_failed else None
    summary = {
        "window": {"from": str(plan.start_ns), "to": str(plan.end_ns)},
        "series": series,
        "publish_errors": plan.publish_errors,
        **totals,
    }
    finished = runs_service.utc_now()
    async with factory() as session, session.begin():
        run = await session.get(RepairFlowRun, run_id, with_for_update=True)
        if run is None:
            return "missing"
        if run.status != "running":
            return run.status
        await _finish(session, run, status, finished, error=error, summary=summary, started_at=started)
    log.info(
        "repair_flow.finished",
        run_id=str(run_id),
        flow_id=str(plan.flow_id),
        status=status,
        **totals,
    )
    return status
