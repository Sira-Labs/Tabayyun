"""Dataset runs (spec 008): check a dataset's cached series over its window.

`POST /api/runs {dataset_id}` resolves the dataset's window against "now", stores it in
`stats.window` and queues a run with trigger `manual`. The worker then:

1. fetches the parts of the window the cache lacks for series of connector sources (spec 021),
   within `TABAYYUN_RUN_FETCH_BUDGET_S`; a failed or unfinished fetch is listed in
   `stats.fetch_errors` and does not fail the run;
2. reads every series of the dataset from the Parquet cache (spec 006) and notes the parts
   of the window the cache still does not cover (`stats.missing`, from the coverage rows);
3. skips series without cached rows (`stats.series_skipped`) and fails the run when none has
   any;
4. runs the enabled plugin checks of the run on every series with data, each in a sandboxed
   child process (spec 046); a check that fails on a series is listed in that series'
   skipped checks as `{check, reason}` and costs nothing else;
   A suite's rules per series (spec 047) are resolved for every series with data first: a
   check runs on a series with the parameters of the first rule that matches it, or not at
   all; `stats.rules` counts the series each rule decided. The thresholds of the series'
   asset types (spec 089) were written into the run's checks as `templates` when the run was
   created and lie under the suite's own values; `stats.templates` counts the series each
   asset type decided a parameter for;
5. runs the single-series checks on every series and the cross-series checks on every group
   whose members are all in the dataset and have data; other groups are listed in
   `stats.groups_skipped`; the plugin findings join each series' findings before it is scored;
6. persists scores and findings per series like an upload run (spec 003), in one transaction
   that takes the per-series locks in series-id order, so two dataset runs sharing series
   cannot deadlock.

A cache read failure fails the run (unlike an upload's cache write): the run has no data
without it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pyarrow as pa
import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun import connectors, core, events
from tabayyun import plugins as plugin_ids
from tabayyun.authz.scope import Scope
from tabayyun.db.models import DatasetSeries, Run, Score, Series, Source
from tabayyun.licence import OFF, Status
from tabayyun.licence import enforce as licence_enforce
from tabayyun.plugins import host as plugin_host
from tabayyun.plugins.registry import Registry
from tabayyun.services import asset_types as asset_types_service
from tabayyun.services import baselines as baselines_service
from tabayyun.services import coverage as coverage_service
from tabayyun.services import datasets as datasets_service
from tabayyun.services import fetches, repair_flows, suite_rules
from tabayyun.services import findings as findings_service
from tabayyun.services import groups as groups_service
from tabayyun.services import overview as overview_service
from tabayyun.services import runs as runs_service
from tabayyun.services import series as series_service
from tabayyun.services.cache import CacheError, RunCache
from tabayyun.services.timeconv import datetime_to_ns, ns_to_datetime, ns_to_datetime_ceil, to_core_ns

log = structlog.get_logger()

# `runs` is imported as a module, not by name: `runs` -> jobs -> tasks -> execution -> here is
# an import cycle, harmless while names are looked up at call time.

DATASET_TRIGGER = "manual"
# A check suite starts dataset runs too, with its own checks (spec 027).
SUITE_TRIGGER = "suite"
DATASET_TRIGGERS = (DATASET_TRIGGER, SUITE_TRIGGER)
NO_CACHED_DATA = "no cached data"
NOT_IN_DATASET = "members not in dataset"
INGEST_COL = "ingest_ts"


class DatasetNotFoundError(LookupError):
    """The dataset does not exist in the workspace (404)."""


@dataclass(frozen=True)
class Member:
    """One series of the dataset as the worker needs it."""

    id: uuid.UUID
    external_id: str
    source_id: uuid.UUID
    meta: core.SeriesMetaIn
    # What a suite's rules can ask about the series (spec 047).
    facts: suite_rules.SeriesFacts


@dataclass
class Plan:
    """What a dataset run reads and checks, loaded when the run starts."""

    scope: Scope
    dataset_id: uuid.UUID
    start_ns: int
    end_ns: int
    now_ns: int
    members: list[Member]
    # The built-in checks to run, `[{id, params}]`; None runs the core's default set.
    configs: list[dict[str, Any]] | None = None
    # The enabled plugin checks of the run, `[{id, params}]` (spec 046).
    plugin_checks: list[dict[str, Any]] = field(default_factory=list)
    # The run's stored checks with their rules per series (spec 047) and the thresholds of
    # the asset types as they were when the run was created (spec 089); None without a suite.
    checks: list[dict[str, Any]] | None = None
    # The checks resolved for the series with data; None when the run's checks have neither
    # rules nor asset type thresholds.
    rules: suite_rules.Resolution | None = None
    # Stored baselines by series id, as `(version, profile)` (spec 028).
    baselines: dict[str, tuple[int, dict[str, Any]]] = field(default_factory=dict)
    groups: list[dict[str, Any]] = field(default_factory=list)
    groups_outside: list[dict[str, Any]] = field(default_factory=list)
    missing: dict[str, list[list[int]]] = field(default_factory=dict)
    fetched: dict[str, int] = field(default_factory=dict)
    fetch_errors: list[dict[str, Any]] = field(default_factory=list)
    # The enabled checks the licence does not allow (spec 095): left out of `configs` and
    # `plugin_checks`, and listed in the skipped checks of every series they would have run on.
    licence_denied: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunFetch:
    """What a run needs to fill its gaps from connectors (spec 021)."""

    deps: fetches.FetchDeps
    budget_s: float


def run_configs(checks: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """The core's configs for a run's stored checks: the enabled built-in ones with their
    parameters (the core does not know plugin checks, spec 046). None (a run without a suite)
    keeps the core's default set."""
    builtin = plugin_ids.builtin_only(checks)
    if builtin is None:
        return None
    return [{"id": c["id"], "params": c.get("params") or None} for c in builtin if c.get("enabled", True)]


def plugin_configs(checks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The enabled plugin checks of a run's stored checks, `[{id, params}]`."""
    return [
        {"id": c["id"], "params": c.get("params") or {}} for c in plugin_ids.enabled_plugin_checks(checks)
    ]


def series_facts(
    series: Series, asset_types: Mapping[uuid.UUID, str] | None = None
) -> suite_rules.SeriesFacts:
    """What a suite's rules can ask about a stored series (spec 047): name, external id,
    unit, kind and metadata as stored, and the asset type it is of (spec 089). `asset_types`
    are the names of the asset types by id (`asset_types.names`); a rule's `asset_type`
    matches no series without them."""
    type_id = series.asset_type_id
    return suite_rules.SeriesFacts(
        asset_type_id=None if type_id is None else str(type_id),
        asset_type=None if type_id is None else (asset_types or {}).get(type_id),
        id=str(series.id),
        name=series.name,
        external_id=series.external_id,
        unit=series.unit,
        kind=series.kind,
        metadata=series.metadata_ or {},
    )


def series_scope_ids() -> frozenset[str]:
    """Ids of the built-in checks that look at one series."""
    return frozenset(c["id"] for c in core.check_catalogue() if c.get("scope") == "series")


def series_configs(
    configs: list[dict[str, Any]] | None, rules: suite_rules.Resolution | None
) -> dict[str, list[dict[str, Any]]]:
    """The core's `series_configs` (spec 047): for each series whose resolved single-series
    checks differ from the suite-wide `configs`, the list it runs instead. Empty without
    rules; plugin checks and checks across series are never part of an entry."""
    if rules is None or configs is None:
        return {}
    single = series_scope_ids()
    suite_wide = [(c["id"], c.get("params") or None) for c in configs if c["id"] in single]
    out: dict[str, list[dict[str, Any]]] = {}
    for series_id, resolved in rules.per_series.items():
        own = [(check_id, params or None) for check_id, params in resolved if check_id in single]
        if own != suite_wide:
            out[series_id] = [{"id": check_id, "params": params} for check_id, params in own]
    return out


def plugin_series_params(
    plugin_checks: list[dict[str, Any]], rules: suite_rules.Resolution | None
) -> dict[str, dict[str, dict[str, Any] | None]]:
    """What the rules decided for the plugin checks (spec 047), by check id and series id:
    the overrides the check gets on that series, None where a rule skips it."""
    if rules is None:
        return {}
    return {c["id"]: {sid: rules.params_for(sid, c["id"]) for sid in rules.per_series} for c in plugin_checks}


# Creation (request path)


async def create_dataset_run(
    session: AsyncSession,
    scope: Scope,
    dataset_id: uuid.UUID,
    *,
    now: datetime,
    suite_id: uuid.UUID | None = None,
    checks: list[dict[str, Any]] | None = None,
) -> Run:
    """Queue a run of the dataset over its window resolved at `now`, in the caller's transaction.

    With `suite_id` it is that suite's run and executes `checks` (the suite's list as it is
    now) instead of the default set. The run's checks take a snapshot of the thresholds of
    the asset types of the dataset's series, as `templates` (spec 089).

    Raises DatasetNotFoundError, or DatasetError when that window lies outside the core's range.
    """
    dataset = await datasets_service.get_dataset(session, scope, dataset_id)
    if dataset is None:
        raise DatasetNotFoundError(str(dataset_id))
    start, end = datasets_service.resolve_window(dataset.window_policy, now)
    datasets_service.check_core_range(datetime_to_ns(start), datetime_to_ns(end))
    if checks is not None:
        checks = await asset_types_service.snapshot(session, scope, dataset.id, checks)
    run = Run(
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        dataset_id=dataset.id,
        suite_id=suite_id,
        checks=checks,
        trigger=SUITE_TRIGGER if suite_id is not None else DATASET_TRIGGER,
        status="queued",
        window_start=start,
        window_end=end,
        # The run works in the core's `i64` ns: a window past 2262 ends at its end of time.
        now_ns=to_core_ns(datetime_to_ns(now)),
        stats={
            "window": {"start": to_core_ns(datetime_to_ns(start)), "end": to_core_ns(datetime_to_ns(end))}
        },
        created_at=runs_service.utc_now(),
    )
    session.add(run)
    await session.flush()
    log.info("run.queued", run_id=str(run.id), dataset_id=str(dataset.id), window=dataset.window_policy)
    return run


# Execution (worker path)


async def _plan(session: AsyncSession, run: Run) -> Plan | None:
    """Series, groups and coverage gaps of the run's dataset; None when it was deleted."""
    if run.dataset_id is None:
        return None
    window = (run.stats or {}).get("window") or {}
    start_ns, end_ns = int(window["start"]), int(window["end"])
    rows = list(
        (
            await session.execute(
                select(Series)
                .join(DatasetSeries, DatasetSeries.series_id == Series.id)
                .where(DatasetSeries.dataset_id == run.dataset_id)
                .order_by(Series.id)
            )
        ).scalars()
    )
    # Which type a series is of is read now, like its unit and kind (spec 089, behaviour 3).
    type_names = await asset_types_service.names(session, [s.asset_type_id for s in rows])
    members = [
        Member(
            id=s.id,
            external_id=s.external_id,
            source_id=s.source_id,
            # Keyed by series id: frames, groups and reports all use it (the name stays readable).
            meta=series_service.meta_for_core(str(s.id), series_service.merged_for_run(s, {})),
            facts=series_facts(s, type_names),
        )
        for s in rows
    ]
    plan = Plan(
        scope=Scope(org_id=run.org_id, workspace_id=run.workspace_id),
        dataset_id=run.dataset_id,
        start_ns=start_ns,
        end_ns=end_ns,
        now_ns=run.now_ns if run.now_ns is not None else end_ns,
        members=members,
        configs=run_configs(run.checks),
        plugin_checks=plugin_configs(run.checks),
        checks=run.checks,
    )
    in_dataset = {m.id for m in members}
    stored = await baselines_service.current_for(session, list(in_dataset))
    plan.baselines = {str(sid): (b.version, b.profile) for sid, b in stored.items()}
    groups = await groups_service.groups_within(session, plan.scope, list(in_dataset))
    group_members = await groups_service.members_of(session, [g.id for g in groups])
    for group in groups:
        listed = group_members[group.id]
        outside = [str(m.series_id) for m in listed if m.series_id not in in_dataset]
        if outside:
            plan.groups_outside.append(
                {"group_id": str(group.id), "reason": NOT_IN_DATASET, "missing": outside}
            )
            continue
        plan.groups.append(
            {
                "id": str(group.id),
                "name": group.name,
                "kind": group.kind,
                "members": [{"series_id": str(m.series_id), "role": m.role} for m in listed],
                "params": group.params,
            }
        )
    await _note_missing(session, plan)
    return plan


async def _note_missing(session: AsyncSession, plan: Plan) -> None:
    """`plan.missing`: per member, the parts of the window the cache does not cover."""
    plan.missing = {}
    for m in plan.members:
        covered = await coverage_service.covered_ranges(session, m.id)
        gaps = coverage_service.missing_ranges(covered, plan.start_ns, plan.end_ns)
        if gaps:
            plan.missing[str(m.id)] = [[s, e] for s, e in gaps]


async def _fill_gaps(
    factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, plan: Plan, run_fetch: RunFetch | None
) -> None:
    """Fetch the gaps of members of connector sources inline, then note what is still missing.

    Sources that read no windows (spec 026: file drops) are not fetched; their gaps stay missing.

    One `run` fetch per source, all within the budget; errors and a spent budget are noted in
    `plan.fetch_errors`, never raised.
    """
    if not plan.missing or run_fetch is None or run_fetch.budget_s <= 0:
        return
    deps = run_fetch.deps
    wanted: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for m in plan.members:
        if str(m.id) in plan.missing:
            wanted[m.source_id].append(m.id)
    async with factory() as session:
        sources = {
            s.id: s
            for s in (await session.scalars(select(Source).where(Source.id.in_(list(wanted))))).all()
            if (cls := connectors.get(s.type)) is not None and cls.reads_windows and s.enabled
        }
    if not sources:
        return
    deadline = deps.monotonic() + run_fetch.budget_s
    for source_id in sorted(sources, key=str):
        if deps.monotonic() >= deadline:
            plan.fetch_errors.append({"source_id": str(source_id), "error": fetches.BUDGET_SPENT})
            continue
        async with factory() as session, session.begin():
            fetch = await fetches.create_fetch(
                session,
                sources[source_id],
                trigger="run",
                start=ns_to_datetime(plan.start_ns),
                end=ns_to_datetime_ceil(plan.end_ns),
                series_ids=wanted[source_id],
                run_id=run_id,
            )
        outcome = await fetches.execute_fetch(factory, deps, fetch.id, deadline=deadline)
        if outcome is not None:
            plan.fetched[str(source_id)] = outcome.rows
        if outcome is None or outcome.status != "succeeded":
            plan.fetch_errors.append(
                {
                    "source_id": str(source_id),
                    "fetch_id": str(fetch.id),
                    "status": None if outcome is None else outcome.status,
                    "error": None if outcome is None else outcome.error,
                }
            )
    async with factory() as session:
        await _note_missing(session, plan)


def _read(cache: RunCache, plan: Plan) -> dict[str, pa.RecordBatch]:
    """Cached rows of every member in the window, keyed by series id; blocking."""
    by_source: dict[uuid.UUID, list[str]] = defaultdict(list)
    for m in plan.members:
        by_source[m.source_id].append(str(m.id))
    batches: dict[str, pa.RecordBatch] = {}
    for source_id, series_ids in by_source.items():
        batches.update(
            cache.read_series(
                source_id=str(source_id), series_ids=series_ids, start_ns=plan.start_ns, end_ns=plan.end_ns
            )
        )
    return batches


def apply_licence(plan: Plan, licence: Status) -> None:
    """Take the checks the licence does not allow out of the plan (spec 095): a built-in
    check by its pack, a plugin check by the feature `plugins`. With licensing off, or when
    every check is allowed, the plan is left exactly as it is (`configs` None stays None)."""
    if not licence.enforced:
        return
    allowed = licence_enforce.builtin_checks(licence, plan.configs)
    plugins_denied = tuple(licence_enforce.denied_ids(licence, (c["id"] for c in plan.plugin_checks)))
    if not allowed.denied and not plugins_denied:
        return
    plan.configs = allowed.configs
    plan.plugin_checks = [c for c in plan.plugin_checks if c["id"] not in plugins_denied]
    plan.licence_denied = allowed.denied + plugins_denied


def licence_skips(plan: Plan, series_id: str) -> list[dict[str, str]]:
    """The skipped-check entries of one series for the checks the licence left out: all of
    them, or with rules per series (spec 047) those that would have run on this series."""
    denied: list[str] = list(plan.licence_denied)
    if plan.rules is not None and series_id in plan.rules.per_series:
        on_series = {check_id for check_id, _ in plan.rules.per_series[series_id]}
        denied = [check_id for check_id in denied if check_id in on_series]
    return [{"check": check_id, "reason": licence_enforce.SKIP_REASON} for check_id in denied]


def _run_plugins(
    plan: Plan, batches: dict[str, pa.RecordBatch], deps: plugin_host.Deps | None
) -> plugin_host.Outcome:
    """Run the plan's plugin checks on every member with data; blocking (it waits for child
    processes), so the executor calls it from a thread. Nothing a plugin does raises here."""
    if not plan.plugin_checks:
        return plugin_host.Outcome()
    # A process that was given no plugins has none installed: every check is skipped as such.
    deps = deps or plugin_host.Deps(registry=Registry(), config=plugin_host.HostConfig())
    series = [
        plugin_host.SeriesInput(
            id=sid,
            table=plugin_host.samples_table(batches[sid]),
            info={
                "id": sid,
                "name": m.meta.name,
                "unit": m.meta.unit,
                "kind": m.meta.kind,
                "expected_interval_ns": m.meta.expected_interval_ns,
            },
        )
        for m in plan.members
        if (sid := str(m.id)) in batches
    ]
    return plugin_host.run_checks(
        deps,
        plan.plugin_checks,
        series,
        window=(plan.start_ns, plan.end_ns),
        now_ns=plan.now_ns,
        series_params=plugin_series_params(plan.plugin_checks, plan.rules),
    )


def _check(
    plan: Plan, batches: dict[str, pa.RecordBatch], plugins: plugin_host.Outcome | None = None
) -> core.MultiReport:
    """Run the core over the members with data; blocking (the core releases the GIL). The
    valid findings of the plugin checks are scored with the core's own; the plugin checks
    that did not run join each series' skipped checks."""
    metas = {sid: m.meta for m in plan.members if (sid := str(m.id)) in batches}
    # The binding takes one ingest column for all tables: use it only when every series has one.
    has_ingest = all(INGEST_COL in b.schema.names for b in batches.values())
    per_series = series_configs(plan.configs, plan.rules)
    if plan.licence_denied:
        # The rules resolve the suite's checks as stored: what the licence left out goes here too.
        per_series = {
            sid: [c for c in own if c["id"] not in plan.licence_denied] for sid, own in per_series.items()
        }
    report = core.run_checks_multi(
        batches,
        metas,
        plan.groups,
        window=(plan.start_ns, plan.end_ns),
        now_ns=plan.now_ns,
        configs=plan.configs,
        quality_col="quality",
        ingest_col=INGEST_COL if has_ingest else None,
        # A series without a stored baseline is judged against its own data in the window.
        profiles={sid: profile for sid, (_, profile) in plan.baselines.items() if sid in batches},
        extra_findings=plugins.findings if plugins else None,
        series_configs=per_series,
    )
    for sid, skipped in (plugins.skipped if plugins else {}).items():
        if sid in report.reports:
            report.reports[sid].skipped.extend(skipped)
    if plan.licence_denied:
        for sid, series_report in report.reports.items():
            series_report.skipped.extend(licence_skips(plan, sid))
    return report


async def execute_dataset_run(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    cache: RunCache | None,
    run_fetch: RunFetch | None = None,
    plugins: plugin_host.Deps | None = None,
    *,
    restart: bool = False,
    licence: Status = OFF,
) -> None:
    """Execute one queued dataset run to a terminal state. Never raises; failures land on the run.
    The checks `licence` does not allow (spec 095) are skipped with the reason `licence`;
    the run succeeds without them.
    `plugins` holds the plugins of this process and how to run them; without it the run's
    plugin checks are skipped as not installed. With `restart`, a run left `running` by a
    dead worker is executed from the beginning (`runs.claimable`, spec 091): what its first
    execution fetched is in the cache, and its results are stored only on completion."""
    run_log = log.bind(run_id=str(run_id))
    plan: Plan | None = None
    metadata_error: str | None = None
    try:
        async with factory() as session, session.begin():
            run = await session.get(Run, run_id)
            if run is None or not runs_service.claimable(run.status, restart=restart):
                run_log.warning("run.skipped", status=None if run is None else run.status)
                return
            if not await runs_service.claim(session, run, restart=restart):
                run_log.warning("run.skipped", status="changed since it was read")
                return
            try:
                plan = await _plan(session, run)
            except series_service.MetadataError as exc:
                metadata_error = str(exc)
    # Any other planning error rolls the claim back and leaves the run queued, where neither a
    # retry nor the stale-run reaper would reach it: fail it from `queued` instead.
    except Exception as exc:  # noqa: BLE001
        run_log.exception("run.plan_failed")
        await runs_service.mark_failed(factory, run_id, f"plan error: {runs_service.error_line(exc)}")
        return
    run_log.info("run.started", kind="dataset")

    try:
        if metadata_error is not None:
            raise runs_service.RunFailureError(f"invalid series metadata: {metadata_error}")
        if plan is None:
            raise runs_service.RunFailureError("dataset deleted")
        if cache is None:
            raise runs_service.RunFailureError("no cache configured")
        await _fill_gaps(factory, run_id, plan, run_fetch)
        try:
            batches = await asyncio.to_thread(_read, cache, plan)
        except CacheError as exc:
            raise runs_service.RunFailureError(f"cache read failed: {exc}") from exc
        if not batches:
            raise runs_service.RunFailureError("no cached data in window")
        if suite_rules.has_rules(plan.checks):
            # Off the event loop: many series times many rules is seconds of matching.
            plan.rules = await asyncio.to_thread(
                suite_rules.resolve, plan.checks, [m.facts for m in plan.members if str(m.id) in batches]
            )
        apply_licence(plan, licence)
        # Off the event loop: the plugin host waits for its child processes.
        plugin_outcome = await asyncio.to_thread(_run_plugins, plan, batches, plugins)
        report = await asyncio.to_thread(_check, plan, batches, plugin_outcome)
    except runs_service.RunFailureError as exc:
        await runs_service.mark_failed(factory, run_id, str(exc))
        return
    except Exception as exc:  # noqa: BLE001  (any core error must land on the run, not the worker)
        run_log.exception("run.crashed")
        await runs_service.mark_failed(factory, run_id, f"core error: {runs_service.error_line(exc)}")
        return

    try:
        stats = await _persist(factory, run_id, plan, report)
    except SQLAlchemyError as exc:
        run_log.exception("run.persist_failed")
        await runs_service.mark_failed(factory, run_id, f"persist error: {runs_service.error_line(exc)}")
        return
    if stats is None:
        run_log.warning("run.completion_skipped", reason="run no longer running")
        return
    run_log.info(
        "run.finished",
        kind="dataset",
        n_series=stats["n_series"],
        n_findings=stats["n_findings"],
        n_findings_new=stats["n_findings_new"],
        groups=len(stats["groups"]),
        groups_skipped=len(stats["groups_skipped"]),
    )


async def _persist(
    factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, plan: Plan, report: core.MultiReport
) -> dict[str, Any] | None:
    """Complete the run and store scores, metrics and findings per series; None if not running."""
    async with factory() as session, session.begin():
        finished_at = runs_service.utc_now()
        result = await session.execute(
            update(Run)
            .where(Run.id == run_id, Run.status == "running")
            .values(
                status="succeeded",
                finished_at=finished_at,
                window_start=ns_to_datetime(plan.start_ns),
                window_end=ns_to_datetime_ceil(plan.end_ns),
                now_ns=plan.now_ns,
                error=None,
            )
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            await session.rollback()
            return None
        checked = [m for m in plan.members if str(m.id) in report.reports]  # already in id order
        totals = {
            "n_samples": 0,
            "n_findings": 0,
            "n_metrics": 0,
            "n_findings_new": 0,
            "n_findings_merged": 0,
        }
        series_out: list[dict[str, Any]] = []
        skipped_checks: list[dict[str, str]] = []
        for m in checked:
            rep = report.reports[str(m.id)]
            session.add(
                Score(
                    series_id=m.id,
                    org_id=plan.scope.org_id,
                    run_id=run_id,
                    layer="raw",
                    method_version=rep.score.method_version,
                    overall=rep.score.overall,
                    dimensions=rep.score.dimensions,
                    n_findings=rep.score.n_findings,
                    computed_at=finished_at,
                )
            )
            # The overview reads the day's score from `score_days`, never from `scores` (spec 032).
            await overview_service.record_score_day(
                session,
                plan.scope,
                series_id=m.id,
                overall=rep.score.overall,
                dimensions=rep.score.dimensions,
                n_findings=rep.score.n_findings,
                computed_at=finished_at,
            )
            outcome = await findings_service.persist_report(
                session, plan.scope, run_id=run_id, series_id=m.id, report=rep, now=finished_at
            )
            totals["n_samples"] += rep.n_samples
            totals["n_findings"] += len(rep.findings)
            totals["n_metrics"] += outcome.metrics
            totals["n_findings_new"] += outcome.new
            totals["n_findings_merged"] += outcome.merged
            series_out.append({"id": str(m.id), "external_id": m.external_id, "score": rep.score.overall})
            skipped_checks.extend({"series_id": str(m.id), **s} for s in rep.skipped)
        resolved = plan.rules
        core_skipped = [s.model_dump() for s in report.groups_skipped]
        skipped_ids = {s["group_id"] for s in core_skipped}
        stats: dict[str, Any] = {
            "n_series": len(checked),
            **totals,
            "skipped": len(skipped_checks),
            "skipped_checks": skipped_checks,
            "window": {"start": plan.start_ns, "end": plan.end_ns},
            "series": series_out,
            "groups": [g["id"] for g in plan.groups if g["id"] not in skipped_ids],
            "groups_skipped": plan.groups_outside + core_skipped,
            "series_skipped": [
                {"series_id": str(m.id), "external_id": m.external_id, "reason": NO_CACHED_DATA}
                for m in plan.members
                if str(m.id) not in report.reports
            ],
            "missing": plan.missing,
            "baselines": {
                str(m.id): plan.baselines[str(m.id)][0] for m in checked if str(m.id) in plan.baselines
            },
            # Each only when the run's checks have some: rules per series, asset type thresholds.
            **({"rules": resolved.counts} if resolved is not None and resolved.counts else {}),
            **({"templates": resolved.templates} if resolved is not None and resolved.templates else {}),
            **({"fetched": plan.fetched} if plan.fetched else {}),
            **({"fetch_errors": plan.fetch_errors} if plan.fetch_errors else {}),
        }
        await session.execute(update(Run).where(Run.id == run_id).values(stats=stats))
        await events.publish_run_completed(
            session, plan.scope, run_id, "succeeded", new_findings=totals["n_findings_new"]
        )
        # Spec 059: a successful suite run starts the repair flows that follow that suite.
        await repair_flows.enqueue_after_suite(session, run_id)
    return stats
