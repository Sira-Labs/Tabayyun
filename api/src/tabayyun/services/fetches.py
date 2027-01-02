"""The fetch engine (spec 021): fill a connector source's coverage gaps from its system.

A fetch is a `source_fetches` row (manual, poll or run; checks, point searches and metadata
imports are rows too and run through `execute_task`, spec 022). Executing a fetch:

1. loads the source, its series and their gaps (coverage against the fetch window), decrypts
   the credentials and builds the connector, then marks the fetch `running`;
2. runs the planned calls in time order, paced per source; each call's batches go to the raw
   layer of the cache, and the call's span is recorded as covered up to `now - settle_s`, in
   its own transaction, so progress survives a later failure;
3. ends `succeeded`, or `partial` / `failed` on an error, and updates the source's health. A
   point the connector cannot read (`PointFailure`) gets no coverage for that call and ends the
   fetch `partial`, not retryable, with the point's message in `result.point_errors`.

A retryable error leaves the fetch `partial` and the caller (the job) retries; the retry
fetches only what is still missing. Connector errors carry admin-facing messages; anything
else a connector raises is logged with its type only and reported as an internal error, so a
library message cannot leak a credential.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import structlog
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun import connectors, secrets
from tabayyun.connectors import (
    BATCH_SCHEMA,
    QUALITIES,
    Connector,
    ConnectorError,
    NetPolicy,
    PointDescription,
    PointFailure,
    PointRef,
)
from tabayyun.connectors.plan import Call, Pacer, plan_calls, settled_end
from tabayyun.db.models import Series, Source, SourceFetch
from tabayyun.jobs.names import CHECK_SOURCE_TASK, FETCH_QUEUE, FETCH_WINDOW_TASK, INGEST_SOURCE_TASK
from tabayyun.licence import Licensing
from tabayyun.logs import JOB_TRACE
from tabayyun.services import coverage as coverage_service
from tabayyun.services import source_metadata
from tabayyun.services.admin import audit
from tabayyun.services.cache import CacheError, RunCache
from tabayyun.services.runs import utc_now
from tabayyun.services.timeconv import datetime_to_ns

log = structlog.get_logger()

SECOND_NS = 1_000_000_000
DEGRADED_AFTER = 1
FAILING_AFTER = 3
KEEP_FOR = timedelta(days=30)
INTERNAL_ERROR = "internal connector error"
BUDGET_SPENT = "fetch budget spent"
NO_MASTER_KEY = "credentials unavailable: TABAYYUN_MASTER_KEY is not set"
# Triggers that read data into the cache (of them, those that ask for a window), and the source
# jobs that only talk to the system. `ingest` scans a file-drop source's folder (spec 026).
WINDOW_TRIGGERS = ("manual", "poll", "run")
DATA_TRIGGERS = (*WINDOW_TRIGGERS, "ingest")
TASK_TRIGGERS = ("check", "search", "metadata")

# Procrastinate's defer function with a lock: one fetch per source runs at a time.
# The queueing lock names the deferring request, as in `services.runs.DEFER_JOB_SQL`.
DEFER_LOCKED_SQL = text(
    "SELECT procrastinate_defer_jobs_v1(ARRAY[ROW("
    ":queue, :task, 0, :lock, :trace, CAST(:args AS jsonb), NULL)::procrastinate_job_to_defer_v1])"
).bindparams(JOB_TRACE)
CLAIM_DUE_SQL = text("SELECT source_id, org_id, workspace_id FROM tabayyun_claim_due_sources(:now, :types)")
PRUNE_SQL = text("SELECT tabayyun_prune_source_fetches(:before)")


class RetryableFetchError(Exception):
    """A fetch stopped on a retryable error; the job raises it so Procrastinate retries."""


@dataclass
class FetchDeps:
    """What executing a fetch needs besides the database."""

    cache: RunCache | None
    net: NetPolicy
    keyring: secrets.Keyring | None
    files_root: Path | None = None
    clock: Callable[[], datetime] = utc_now
    pacer: Callable[[float], Pacer] = Pacer
    monotonic: Callable[[], float] = time.monotonic
    # The process's licence (spec 095); None is licensing off. A scan of a file-drop source
    # asks it before it makes a series.
    licence: Licensing | None = None


@dataclass
class FetchOutcome:
    """How a fetch ended."""

    status: str
    calls: int = 0
    rows: int = 0
    error: str | None = None
    retryable: bool = False
    series_rows: dict[str, int] = field(default_factory=dict)
    point_errors: dict[str, str] = field(default_factory=dict)
    result: dict[str, Any] | None = None


@dataclass
class JobPlan:
    source_id: uuid.UUID
    org_id: uuid.UUID
    connector: Connector
    calls: list[Call]
    settle_ns: int
    trigger: str = "manual"
    params: dict[str, Any] | None = None
    series_ids: list[uuid.UUID] | None = None
    workspace_id: uuid.UUID | None = None


class StopError(Exception):
    """Ends a fetch early with an error message."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


# Creation (request path, poll, run)


async def create_fetch(
    session: AsyncSession,
    source: Source,
    *,
    trigger: str,
    start: datetime,
    end: datetime,
    series_ids: Sequence[uuid.UUID] | None = None,
    force: bool = False,
    user_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    status: str = "queued",
    params: dict[str, Any] | None = None,
) -> SourceFetch:
    """A fetch row of `source` in the caller's transaction."""
    fetch = SourceFetch(
        org_id=source.org_id,
        workspace_id=source.workspace_id,
        source_id=source.id,
        trigger=trigger,
        status=status,
        window_start=start,
        window_end=end,
        series_ids=list(series_ids) if series_ids is not None else None,
        force=force,
        requested_by=user_id,
        run_id=run_id,
        params=params,
    )
    session.add(fetch)
    await session.flush()
    return fetch


async def enqueue(session: AsyncSession, fetch: SourceFetch) -> None:
    """Defer the fetch's job in the caller's transaction, locked to its source."""
    # Checks, searches and metadata imports share the unretried source-task job (spec 022); scans
    # of a file-drop source have their own (spec 026).
    if fetch.trigger in TASK_TRIGGERS:
        task = CHECK_SOURCE_TASK
    elif fetch.trigger == "ingest":
        task = INGEST_SOURCE_TASK
    else:
        task = FETCH_WINDOW_TASK
    args = {"fetch_id": str(fetch.id), "org_id": str(fetch.org_id)}
    await session.execute(
        DEFER_LOCKED_SQL,
        {"queue": FETCH_QUEUE, "task": task, "lock": f"source:{fetch.source_id}", "args": json.dumps(args)},
    )


# Execution (worker, or inline)


async def execute_fetch(
    factory: async_sessionmaker[AsyncSession],
    deps: FetchDeps,
    fetch_id: uuid.UUID,
    *,
    deadline: float | None = None,
    resume: bool = False,
) -> FetchOutcome | None:
    """Execute a queued (or partial, on a retry) fetch; None when it is not one to run.

    `deadline` (on `deps.monotonic`) stops before a call that would start after it. With
    `resume` (the job was queued again after its worker died, spec 091) a fetch left
    `running` is taken too: its gaps are planned again from the coverage, so it goes on where
    the dead worker's last recorded write ended.
    """
    fetch_log = log.bind(fetch_id=str(fetch_id))
    started = deps.monotonic()
    outcome = FetchOutcome(status="running")
    try:
        plan = await prepare(factory, deps, fetch_id, resume=resume)
    except StopError as stop:
        return await finish(factory, deps, fetch_id, FetchOutcome("failed", error=str(stop)), fetch_log)
    if plan is None:
        fetch_log.warning("fetch.skipped")
        return None
    fetch_log = fetch_log.bind(source_id=str(plan.source_id))
    fetch_log.info("fetch.started", calls=len(plan.calls))
    pacer = deps.pacer(plan.connector.limits().requests_per_second)
    try:
        for call in plan.calls:
            if deadline is not None and deps.monotonic() >= deadline:
                raise StopError(BUDGET_SPENT, retryable=False)
            await pacer.wait()
            rows = await _run_call(factory, deps, plan, fetch_id, call, outcome)
            outcome.calls += 1
            outcome.rows += rows
    except StopError as stop:
        # Retryable: the retry continues where this one stopped. A spent budget kept what it
        # fetched. Anything else will not get better by itself.
        outcome.status = "partial" if stop.retryable or str(stop) == BUDGET_SPENT else "failed"
        outcome.error, outcome.retryable = str(stop), stop.retryable
    else:
        outcome.status = "succeeded"
    if outcome.point_errors:
        outcome.result = {"point_errors": outcome.point_errors}
        if outcome.status == "succeeded":
            # A missing point will not come back by retrying; the others are in the cache.
            first = next(iter(outcome.point_errors.values()))
            outcome.status = "partial"
            outcome.error = f"{len(outcome.point_errors)} point(s) failed: {first}"
    result = await finish(factory, deps, fetch_id, outcome, fetch_log)
    fetch_log.info(
        "fetch.finished",
        status=outcome.status,
        calls=outcome.calls,
        rows=outcome.rows,
        duration_s=round(deps.monotonic() - started, 3),
    )
    return result


async def execute_task(
    factory: async_sessionmaker[AsyncSession], deps: FetchDeps, fetch_id: uuid.UUID, *, resume: bool = False
) -> FetchOutcome | None:
    """Run a check, point search or metadata import of a source (specs 021, 022).

    The outcome lands on the row (`result` for searches and imports) and in the source's health.
    With `resume`, one left `running` by a dead worker is done again from the beginning.
    """
    fetch_log = log.bind(fetch_id=str(fetch_id))
    try:
        plan = await prepare(factory, deps, fetch_id, with_calls=False, resume=resume)
    except StopError as stop:
        return await finish(factory, deps, fetch_id, FetchOutcome("failed", error=str(stop)), fetch_log)
    if plan is None:
        return None
    try:
        if plan.trigger == "search":
            outcome = await _search(plan)
        elif plan.trigger == "metadata":
            outcome = await _describe(factory, deps, plan, fetch_id)
        else:
            outcome = FetchOutcome("succeeded", result=await plan.connector.check())
    except ConnectorError as exc:
        outcome = FetchOutcome("failed", error=str(exc), retryable=exc.retryable)
    except Exception as exc:  # noqa: BLE001  (a connector bug must land on the fetch, not the worker)
        fetch_log.error("fetch.connector_crashed", error_type=type(exc).__name__)
        outcome = FetchOutcome("failed", error=INTERNAL_ERROR)
    return await finish(factory, deps, fetch_id, outcome, fetch_log)


async def _search(plan: JobPlan) -> FetchOutcome:
    """The connector's matches for the row's query, at most its limit."""
    params = plan.params or {}
    limit = int(params.get("limit", 100))
    found = await plan.connector.search(str(params.get("query", "")), limit)
    items = [
        {"external_id": p.external_id, "name": p.name, "unit": p.unit, "description": p.description}
        for p in found[:limit]
    ]
    return FetchOutcome("succeeded", result={"items": items, "truncated": len(found) >= limit})


async def _describe(
    factory: async_sessionmaker[AsyncSession], deps: FetchDeps, plan: JobPlan, fetch_id: uuid.UUID
) -> FetchOutcome:
    """Describe the row's series in chunks, then apply the metadata in one transaction."""
    async with factory() as session:
        stmt = select(Series.id, Series.external_id).where(Series.source_id == plan.source_id)
        if plan.series_ids is not None:
            stmt = stmt.where(Series.id.in_(plan.series_ids))
        refs = [PointRef(i, e) for i, e in (await session.execute(stmt.order_by(Series.external_id)))]
    chunk = plan.connector.limits().max_points
    descriptions: list[PointDescription] = []
    for lo in range(0, len(refs), chunk):
        part = refs[lo : lo + chunk]
        got = await plan.connector.describe(part)
        if {d.series_id for d in got} != {r.series_id for r in part}:
            raise ConnectorError("connector described other points than it was asked for", retryable=False)
        descriptions.extend(got)

    overwrite = bool((plan.params or {}).get("overwrite", False))
    now = deps.clock()
    per_series: dict[str, dict[str, Any]] = {}
    updated = unchanged = failed = 0
    async with factory() as session, session.begin():
        source = await session.get(Source, plan.source_id)
        source_type = source.type if source is not None else "connector"
        rows = {
            s.id: s
            for s in (
                await session.scalars(
                    select(Series).where(Series.id.in_([d.series_id for d in descriptions])).with_for_update()
                )
            ).all()
        }
        for desc in descriptions:
            series = rows.get(desc.series_id)
            if desc.metadata is None or series is None:
                failed += 1
                per_series[str(desc.series_id)] = {"error": desc.error or "series not found"}
                continue
            applied = source_metadata.apply(
                series, desc.metadata, source_type=source_type, overwrite=overwrite, now=now
            )
            per_series[str(desc.series_id)] = applied.as_result()
            if applied.changed:
                updated += 1
            else:
                unchanged += 1
        result = {"updated": updated, "unchanged": unchanged, "failed": failed, "series": per_series}
        fetch = await session.get(SourceFetch, fetch_id)
        if fetch is not None and fetch.requested_by is not None and source is not None:
            await audit.record(
                session,
                audit.Actor(user_id=fetch.requested_by, org_id=plan.org_id),
                "source.metadata_imported",
                "source",
                source.id,
                workspace_id=source.workspace_id,
                details={
                    "fetch_id": str(fetch_id),
                    "updated": updated,
                    "unchanged": unchanged,
                    "failed": failed,
                },
            )
    if failed:
        first = next(v["error"] for v in per_series.values() if "error" in v)
        return FetchOutcome("partial", error=f"{failed} series failed: {first}", result=result)
    return FetchOutcome("succeeded", result=result)


async def prepare(
    factory: async_sessionmaker[AsyncSession],
    deps: FetchDeps,
    fetch_id: uuid.UUID,
    *,
    with_calls: bool = True,
    resume: bool = False,
) -> JobPlan | None:
    """Claim the fetch and plan its calls; None when it is not queued (or partial). With
    `resume`, a fetch that is `running` is claimed too: the caller's job was queued again
    after the worker that had it died (spec 091), and the job's lock on the source keeps a
    second job of the source from running beside it."""
    claimable = ("queued", "partial", "running") if resume else ("queued", "partial")
    async with factory() as session, session.begin():
        fetch = await session.get(SourceFetch, fetch_id, with_for_update=True)
        if fetch is None or fetch.status not in claimable:
            return None
        source = await session.get(Source, fetch.source_id)
        if source is None:
            raise StopError("source deleted", retryable=False)
        fetch.status = "running"
        fetch.started_at = fetch.started_at or deps.clock()
        if not source.enabled and fetch.trigger in DATA_TRIGGERS:
            raise StopError("source disabled", retryable=False)
        try:
            credentials = await secrets.load(session, deps.keyring, org_id=source.org_id, source_id=source.id)
        except secrets.CredentialsUnavailableError:
            raise StopError(NO_MASTER_KEY, retryable=False) from None
        except secrets.CredentialsError as exc:
            raise StopError(str(exc), retryable=False) from None
        try:
            connector = connectors.build(
                source.type, source.config, credentials, deps.net, files_root=deps.files_root
            )
        except ConnectorError as exc:
            raise StopError(str(exc), retryable=False) from None
        calls: list[Call] = []
        if with_calls:
            gaps = await _gaps(session, source, fetch)
            calls = plan_calls(gaps, connector.limits().within(connectors.Limits.of(connector.config)))
        return JobPlan(
            source.id,
            source.org_id,
            connector,
            calls,
            connector.config.settle_s * SECOND_NS,
            trigger=fetch.trigger,
            params=fetch.params,
            series_ids=fetch.series_ids,
            workspace_id=source.workspace_id,
        )


async def _gaps(
    session: AsyncSession, source: Source, fetch: SourceFetch
) -> dict[PointRef, list[tuple[int, int]]]:
    """Per series of the fetch, the parts of its window the cache lacks (all of it with `force`)."""
    stmt = select(Series.id, Series.external_id).where(Series.source_id == source.id)
    if fetch.series_ids is not None:
        stmt = stmt.where(Series.id.in_(fetch.series_ids))
    start_ns, end_ns = datetime_to_ns(fetch.window_start), datetime_to_ns(fetch.window_end)
    gaps: dict[PointRef, list[tuple[int, int]]] = {}
    for series_id, external_id in await session.execute(stmt.order_by(Series.external_id)):
        if fetch.force:
            gaps[PointRef(series_id, external_id)] = [(start_ns, end_ns)]
            continue
        covered = await coverage_service.covered_ranges(session, series_id)
        missing = coverage_service.missing_ranges(covered, start_ns, end_ns)
        if missing:
            gaps[PointRef(series_id, external_id)] = missing
    return gaps


async def _run_call(
    factory: async_sessionmaker[AsyncSession],
    deps: FetchDeps,
    plan: JobPlan,
    fetch_id: uuid.UUID,
    call: Call,
    outcome: FetchOutcome,
) -> int:
    """One connector call: collect its batches, write them to the cache, record coverage."""
    wanted = {p.series_id for p in call.points}
    tables: dict[uuid.UUID, list[pa.Table]] = defaultdict(list)
    failed: set[uuid.UUID] = set()
    try:
        async for batch in plan.connector.fetch(call.points, call.start_ns, call.end_ns):
            if batch.series_id not in wanted:
                raise StopError("connector returned rows for a point it was not asked for", retryable=False)
            if isinstance(batch, PointFailure):
                failed.add(batch.series_id)
                outcome.point_errors[str(batch.series_id)] = batch.message[:500]
                continue
            tables[batch.series_id].append(_checked(batch.table))
    except ConnectorError as exc:
        raise StopError(str(exc), retryable=exc.retryable) from None
    except StopError:
        raise
    except Exception as exc:  # noqa: BLE001  (library messages may carry URLs or credentials)
        log.error("fetch.connector_crashed", fetch_id=str(fetch_id), error_type=type(exc).__name__)
        raise StopError(INTERNAL_ERROR, retryable=False) from None
    if deps.cache is None and tables:
        raise StopError("no cache configured", retryable=False)
    rows = 0
    for series_id, parts in tables.items():
        if series_id in failed:
            continue
        table = pa.concat_tables(parts)
        if table.num_rows == 0:
            continue
        try:
            assert deps.cache is not None
            written = await asyncio.to_thread(
                deps.cache.write_series,
                source_id=str(plan.source_id),
                series_id=str(series_id),
                table=table,
                ts_col="ts",
                value_col="value",
                quality_col="quality",
                ingest_col=None,
            )
        except CacheError as exc:
            raise StopError(f"cache write failed: {exc}", retryable=True) from None
        rows += written.rows
        outcome.series_rows[str(series_id)] = outcome.series_rows.get(str(series_id), 0) + written.rows
    now = deps.clock()
    covered_end = settled_end(call.end_ns, datetime_to_ns(now), plan.settle_ns)
    async with factory() as session, session.begin():
        if covered_end > call.start_ns:
            for point in call.points:
                if point.series_id in failed:
                    continue
                await coverage_service.record(
                    session,
                    org_id=plan.org_id,
                    series_id=point.series_id,
                    start_ns=call.start_ns,
                    end_ns=covered_end,
                    rows=outcome.series_rows.get(str(point.series_id), 0),
                    now=now,
                )
        await session.execute(
            update(SourceFetch)
            .where(SourceFetch.id == fetch_id)
            .values(calls=SourceFetch.calls + 1, rows=SourceFetch.rows + rows)
        )
    return rows


def _checked(table: pa.Table) -> pa.Table:
    """A connector's table in `BATCH_SCHEMA` with known qualities, else a non-retryable stop.

    An optional `quality_code` column (raw source status codes, spec 076) is kept as uint32.
    """
    names = table.schema.names
    has_code = "quality_code" in names
    try:
        base = table.select(["ts", "value", "quality"]).cast(BATCH_SCHEMA)
        if has_code:
            codes = table.column("quality_code")
            # Only an integer column carries raw status codes; a float or string column named
            # `quality_code` would be cast silently (spec 076, behaviour 2).
            if not pa.types.is_integer(codes.type):
                raise StopError("connector returned a malformed batch", retryable=False)
            base = base.append_column("quality_code", codes.cast(pa.uint32()))
    except (KeyError, pa.ArrowInvalid, pa.ArrowNotImplementedError, ValueError):
        raise StopError("connector returned a malformed batch", retryable=False) from None
    unknown = set(base.column("quality").unique().to_pylist()) - set(QUALITIES)
    if unknown:
        raise StopError("connector returned an unknown quality", retryable=False)
    return base


async def finish(
    factory: async_sessionmaker[AsyncSession],
    deps: FetchDeps,
    fetch_id: uuid.UUID,
    outcome: FetchOutcome,
    fetch_log: Any,
) -> FetchOutcome:
    """Store the outcome on the fetch and the source's health."""
    now = deps.clock()
    async with factory() as session, session.begin():
        fetch = await session.get(SourceFetch, fetch_id, with_for_update=True)
        if fetch is None:
            return outcome
        fetch.status = outcome.status
        fetch.error = outcome.error
        fetch.finished_at = now
        if outcome.result is not None:
            fetch.result = outcome.result
        source = await session.get(Source, fetch.source_id, with_for_update=True)
        if source is not None:
            before = (source.health or {}).get("status", "unknown")
            source.health = next_health(
                source.health or {}, fetch=fetch, now=now, retryable=outcome.retryable
            )
            if source.health["status"] != before:
                log.info(
                    "source.health_changed",
                    source_id=str(source.id),
                    before=before,
                    after=source.health["status"],
                )
    if outcome.status != "succeeded":
        fetch_log.warning(
            "fetch.failed", status=outcome.status, error=outcome.error, retryable=outcome.retryable
        )
    return outcome


def next_health(
    health: dict[str, Any], *, fetch: SourceFetch, now: datetime, retryable: bool
) -> dict[str, Any]:
    """The source's health after `fetch` ended (spec 021): ok, then degraded, then failing."""
    out = dict(health)
    out["checked_at"] = now.isoformat()
    if fetch.status == "succeeded":
        out.update(status="ok", consecutive_failures=0, last_success_at=now.isoformat())
    else:
        failures = int(out.get("consecutive_failures", 0)) + 1
        out.update(
            status="failing" if failures >= FAILING_AFTER else "degraded",
            consecutive_failures=failures,
            last_error={"at": now.isoformat(), "message": fetch.error, "retryable": retryable},
        )
    if fetch.trigger in DATA_TRIGGERS:
        out["last_fetch"] = {
            "id": str(fetch.id),
            "status": fetch.status,
            "finished_at": now.isoformat(),
            "rows": int(fetch.rows or 0),
        }
    return out


# Polling and pruning (cross-org, through the definer functions of migration 0008)


async def claim_due_sources(
    factory: async_sessionmaker[AsyncSession], now: datetime
) -> list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
    """Sources whose poll interval has passed, marked polled: (source, org, workspace)."""
    types = connectors.types()
    async with factory() as session, session.begin():
        rows = await session.execute(CLAIM_DUE_SQL, {"now": now, "types": types})
        return [(r.source_id, r.org_id, r.workspace_id) for r in rows]


async def queue_poll(
    factory: async_sessionmaker[AsyncSession], source_id: uuid.UUID, now: datetime, *, inline: bool = False
) -> uuid.UUID | None:
    """A `poll` fetch over `[now - backfill_s, now)` for one claimed source (in its org's factory),
    or an `ingest` scan for a source that reads no windows (spec 026)."""
    async with factory() as session, session.begin():
        source = await session.get(Source, source_id)
        if source is None:
            return None
        cls = connectors.get(source.type)
        if cls is not None and not cls.reads_windows:
            fetch = await create_fetch(session, source, trigger="ingest", start=now, end=now)
        else:
            backfill = int((source.config or {}).get("backfill_s", 86_400))
            fetch = await create_fetch(
                session, source, trigger="poll", start=now - timedelta(seconds=backfill), end=now
            )
        if not inline:
            await enqueue(session, fetch)
        return fetch.id


async def prune(factory: async_sessionmaker[AsyncSession], now: datetime | None = None) -> int:
    """Delete fetches older than 30 days; how many."""
    async with factory() as session, session.begin():
        return int((await session.execute(PRUNE_SQL, {"before": (now or utc_now()) - KEEP_FOR})).scalar_one())


async def in_flight(session: AsyncSession, source_id: uuid.UUID) -> int:
    """Fetches of the source queued or running."""
    count = await session.scalar(
        select(func.count())
        .select_from(SourceFetch)
        .where(SourceFetch.source_id == source_id, SourceFetch.status.in_(("queued", "running")))
    )
    return int(count or 0)
