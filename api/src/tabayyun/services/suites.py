"""Check suites (spec 027): a dataset, the checks to run on it and optionally a cron schedule.

A suite's run is a dataset run (spec 008) that carries the suite's checks. The scheduler
claims due suites across orgs through `tabayyun_claim_due_suites`, then starts each run in
its org's tenant context.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from croniter import CroniterBadDateError, croniter
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun import core
from tabayyun import plugins as plugin_ids
from tabayyun.authz.scope import Scope
from tabayyun.db import for_org
from tabayyun.db.models import CheckSuite, Dataset, Run, Series, ThresholdSuggestion, Workspace
from tabayyun.plugins.manifest import validate_params
from tabayyun.plugins.registry import Registry
from tabayyun.services import asset_types as asset_types_service
from tabayyun.services import dataset_runs, presets, suite_rules, suite_yaml
from tabayyun.services import datasets as datasets_service
from tabayyun.services import runs as runs_service
from tabayyun.services.pagination import decode_keyset, encode_keyset

log = structlog.get_logger()

MAX_NAME = 256
MAX_SCHEDULE = 256
# Successive firings of a schedule must be at least this far apart.
MIN_INTERVAL = timedelta(minutes=5)
DAY_MINUTES = 24 * 60
CLAIM_DUE_SQL = text("SELECT suite_id, org_id, workspace_id FROM tabayyun_claim_due_suites(:now)")
ACTIVE_STATUSES = ("queued", "running")
# Check 5 judges its local days in a timezone (spec 058); a new suite takes the workspace's
# zone for it when the suite sets none (spec 060).
SAMPLING_REGULARITY = "tby.sampling_regularity"


class SuiteError(ValueError):
    """A suite field the request must change (422).

    `field` and `message` are what the JSON API answers. `place` says where in the suite's
    JSON form the trouble is (`checks[1].rules[0].where.unit`; the field itself when not
    given) and `detail` what is wrong there without naming the place again; the YAML routes
    (spec 047) answer with those two.
    """

    def __init__(
        self, field: str, message: str, *, place: str | None = None, detail: str | None = None
    ) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message
        self.place = place or field
        self.detail = detail or message


class SuiteNameTakenError(Exception):
    """Another suite of the workspace has this name (409)."""


class NoDatasetError(Exception):
    """The suite's dataset was deleted, so it cannot run (409)."""


@dataclass(frozen=True)
class Threshold:
    """One parameter of a suite's check and where its value comes from."""

    param: str
    value: Any
    source: str
    note: str | None


SERIES_SCOPE = "series"
BUILTIN = "builtin"
PLUGIN = "plugin"
NO_PLUGINS = Registry()


def catalogue(plugins: Registry = NO_PLUGINS) -> dict[str, dict[str, Any]]:
    """The check catalogue by check id: the core's checks in catalogue order, then the checks
    of the installed plugins (spec 046). Every entry carries its `origin`."""
    known = {c["id"]: {**c, "origin": BUILTIN} for c in core.check_catalogue()}
    known.update({c["id"]: c for c in plugins.catalogue()})
    return known


def default_checks() -> list[dict[str, Any]]:
    """Every built-in check, enabled, without overrides: what a new suite runs. Plugin checks
    are added to a suite by hand (spec 046)."""
    return [{"id": check_id, "enabled": True, "params": {}} for check_id in catalogue()]


def checks_for_preset(preset: presets.Preset) -> list[dict[str, Any]]:
    """The checks a suite created from a VEE rule preset starts with (spec 056): every
    built-in check enabled, as without `checks`, with the preset's parameters stored as
    overrides on the checks it names. Runs through `validate_checks`, so a preset value the
    core refuses is a 422 and never a stored suite."""
    overrides = preset.params()
    checks = default_checks()
    for check in checks:
        if check["id"] in overrides:
            check["params"] = dict(overrides[check["id"]])
    return validate_checks(checks)


def checks_for(
    checks: Sequence[dict[str, Any]] | None,
    preset: str | None,
    plugins: Registry = NO_PLUGINS,
) -> list[dict[str, Any]]:
    """The checks a new suite stores: the `checks` the request sent, the values of the VEE
    rule preset it names (spec 056), or every built-in check without overrides. A preset and
    `checks` together, and an unknown preset, are a SuiteError at `preset`."""
    if preset is None:
        return default_checks() if checks is None else validate_checks(checks, plugins)
    if checks is not None:
        raise SuiteError("preset", "give a preset or checks, not both")
    chosen = presets.get(preset)
    if chosen is None:
        known = ", ".join(presets.known_ids())
        raise SuiteError("preset", f"unknown preset `{preset}`; known: {known}")
    return checks_for_preset(chosen)


def with_workspace_timezone(checks: list[dict[str, Any]], timezone: str) -> list[dict[str, Any]]:
    """Check 5's `timezone` set to the workspace's zone when the suite leaves it out (spec 060).

    Only the creation of a suite fills it: a stored suite is its own, so a later change of the
    workspace's zone touches no suite. UTC is left out because it is the core's default.

    A zone the core refuses is left out too: `clean_timezone` accepts what Python's `zoneinfo`
    can open, which includes names chrono-tz does not know (`Factory`, `posixrules` on Debian).
    Storing one would be a suite that can never run, and the person did not choose that value.
    """
    if timezone == "UTC":
        return checks
    try:
        core.validate_configs([{"id": SAMPLING_REGULARITY, "params": {"timezone": timezone}}])
    except ValueError:
        log.warning("workspace timezone refused by the core; check 5 keeps its default", timezone=timezone)
        return checks
    out: list[dict[str, Any]] = []
    for check in checks:
        params = check.get("params") or {}
        if check["id"] == SAMPLING_REGULARITY and "timezone" not in params:
            check = {**check, "params": {**params, "timezone": timezone}}
        out.append(check)
    return out


async def _workspace_timezone(session: AsyncSession, scope: Scope) -> str:
    """The workspace's timezone, "UTC" when the row is missing."""
    workspace = await session.get(Workspace, scope.workspace_id)
    return workspace.timezone if workspace is not None else "UTC"


def validate_name(name: str) -> str:
    """The trimmed name, 1 to 256 characters, without a NUL character (the database cannot
    store one)."""
    name = name.strip()
    if not 1 <= len(name) <= MAX_NAME:
        raise SuiteError("name", f"must be 1 to {MAX_NAME} characters")
    if "\x00" in name:
        raise SuiteError("name", "must not contain a NUL character")
    return name


def validate_schedule(
    schedule: str | None,
    *,
    min_interval: timedelta = MIN_INTERVAL,
    too_often: str = "must not fire more often than every 5 minutes",
) -> str | None:
    """A five-field cron expression whose firings are at least `min_interval` apart (five
    minutes for a suite), or None. `too_often` is what a closer schedule is told; reports
    (spec 048) ask for a day."""
    if schedule is None:
        return None
    schedule = " ".join(schedule.split())
    if len(schedule) > MAX_SCHEDULE:
        # Also keeps the suite's head within what `suite_yaml.HEAD_BYTES` leaves for it.
        raise SuiteError("schedule", f"must be at most {MAX_SCHEDULE} characters")
    if len(schedule.split(" ")) != 5 or not croniter.is_valid(schedule):
        raise SuiteError("schedule", "must be a cron expression of five fields, for example `5 * * * *`")
    try:
        croniter(schedule, datetime(2026, 1, 1, tzinfo=UTC)).get_next(datetime)
    except CroniterBadDateError as exc:  # fields that parse but name no date, like 31 February
        raise SuiteError("schedule", "never fires: no date matches it") from exc
    if _shortest_gap(schedule) < min_interval:
        raise SuiteError("schedule", too_often)
    return schedule


def _shortest_gap(schedule: str) -> timedelta:
    """The shortest time between two firings of a valid schedule on days it fires.

    Computed from every minute and hour the expression names, not from sampled firings, so a
    close pair late in the day counts. The gap over midnight assumes the next day fires too,
    which errs on the strict side for schedules limited to some days.
    """
    fields = croniter.expand(schedule)[0]
    minutes = range(60) if "*" in fields[0] else [int(m) for m in fields[0]]
    hours = range(24) if "*" in fields[1] else [int(h) for h in fields[1]]
    times = sorted(h * 60 + m for h in hours for m in minutes)
    gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
    gaps.append(times[0] + DAY_MINUTES - times[-1])
    return timedelta(minutes=min(gaps))


def _rule_error(check_id: str, place: str, rule_place: str, message: str) -> SuiteError:
    """A 422 for a rule: the JSON API's message names the check and the rule
    (`` `tby.spikes` rules[0].where.unit: … ``), `place` is the whole path."""
    return SuiteError(
        "checks", f"`{check_id}` {rule_place}: {message}", place=f"{place}.{rule_place}", detail=message
    )


def _validated_rules(
    check: dict[str, Any], info: dict[str, Any], params: dict[str, Any], plugins: Registry, place: str
) -> list[dict[str, Any]]:
    """A check's rules as stored (spec 047): their shape, parameter names the check has, and
    each rule's merged parameters (the check's `params` overlaid with the rule's) accepted by
    the core, or for a plugin check by its manifest. Not allowed on a check across series."""
    check_id = check["id"]
    if check.get("rules") and info["scope"] != SERIES_SCOPE:
        raise _rule_error(
            check_id, place, "rules", "rules are not allowed on a check across the series of a group"
        )
    try:
        rules = suite_rules.normalise(check.get("rules"))
    except suite_rules.RuleError as exc:
        raise _rule_error(check_id, place, exc.place, exc.message) from exc
    found = plugins.find(check_id)
    for index, rule in enumerate(rules):
        if "params" not in rule:
            continue
        here = f"rules[{index}].params"
        unknown = sorted(set(rule["params"]) - set(info["defaults"]))
        if unknown:
            name = unknown[0]
            raise _rule_error(
                check_id, place, f"{here}.{name[:64]}", f"`{check_id}` has no parameter `{name[:64]}`"
            )
        merged = {**params, **rule["params"]}
        try:
            if found is not None:
                validate_params(found[1], merged)
            else:
                core.validate_configs([{"id": check_id, "params": merged}])
        except ValueError as exc:  # the core's refusal, or a ParamError of the manifest
            raise _rule_error(check_id, place, here, str(exc)) from exc
    return rules


def validate_checks(checks: Sequence[dict[str, Any]], plugins: Registry = NO_PLUGINS) -> list[dict[str, Any]]:
    """The checks as stored: known ids, each once, parameters the check has and accepts, and
    rules per series (spec 047; stored only for a check that has some). Built-in checks are
    validated by the core, plugin checks against their manifest. Every `SuiteError` carries
    the place of the trouble (`checks[1].params.t`)."""
    known = catalogue(plugins)
    if not checks:
        raise SuiteError("checks", "a suite needs at least one check")
    stored: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, check in enumerate(checks):
        place = f"checks[{index}]"
        check_id = check["id"]
        info = known.get(check_id)
        if info is None:
            if plugin_ids.is_plugin_id(check_id):
                raise SuiteError("checks", f"plugin check `{check_id}` is not installed", place=f"{place}.id")
            raise SuiteError("checks", f"unknown check `{check_id}`", place=f"{place}.id")
        if check_id in seen:
            raise SuiteError("checks", f"`{check_id}` is listed twice", place=f"{place}.id")
        seen.add(check_id)
        params = check.get("params") or {}
        unknown = sorted(set(params) - set(info["defaults"]))
        if unknown:
            raise SuiteError(
                "checks",
                f"`{check_id}` has no parameter `{unknown[0]}`",
                place=f"{place}.params.{unknown[0][:64]}",
            )
        found = plugins.find(check_id)
        try:
            if found is not None:
                validate_params(found[1], params)
            else:
                # The core builds the check, enabled or not: a disabled one may be switched
                # on later. It knows the built-in checks only.
                core.validate_configs([{"id": check_id, "params": params or None}])
        except ValueError as exc:  # the core's refusal, or a ParamError of the manifest
            raise SuiteError("checks", str(exc), place=f"{place}.params") from exc
        item = {"id": check_id, "enabled": bool(check.get("enabled", True)), "params": params}
        rules = _validated_rules(check, info, params, plugins, place)
        if rules:
            item["rules"] = rules
        stored.append(item)
    if not any(c["enabled"] for c in stored):
        # A run with every check off would succeed with no findings and say nothing ran.
        raise SuiteError("checks", "at least one check must be switched on")
    if not suite_yaml.checks_fit(stored):
        # One limit for both notations: a suite stored through JSON must be readable back
        # from its own YAML form.
        limit = (suite_yaml.MAX_BYTES - suite_yaml.HEAD_BYTES) // 1024
        raise SuiteError("checks", f"are larger than {limit} KiB written as YAML: use fewer or shorter rules")
    return stored


def next_run(schedule: str | None, enabled: bool, now: datetime) -> datetime | None:
    """The first firing of the schedule after `now`, in UTC; None without one or when disabled."""
    if schedule is None or not enabled:
        return None
    fired: datetime = croniter(schedule, now.astimezone(UTC)).get_next(datetime)
    return fired


def thresholds(check: dict[str, Any], info: dict[str, Any]) -> list[Threshold]:
    """Every parameter of the check with the value that applies and where it comes from."""
    params = check.get("params") or {}
    out = []
    for param, default in info["defaults"].items():
        auto = info["auto"].get(param)
        # A null for a parameter decided at run time is not an override: the core falls back
        # to the metadata or baseline all the same.
        if param in params and not (auto is not None and params[param] is None):
            out.append(Threshold(param, params[param], "override", None))
        elif auto is not None and default is None:
            out.append(Threshold(param, None, auto["source"], auto["note"]))
        else:
            out.append(Threshold(param, default, "default", None))
    return out


@dataclass(frozen=True)
class SeriesCheck:
    """One enabled check of a suite on one series (spec 089): whether it runs there, the
    rule that decided (None: none matched), and its parameters with their sources."""

    id: str
    runs: bool
    rule: int | None
    thresholds: list[suite_rules.Explained]


async def thresholds_for_series(
    session: AsyncSession, scope: Scope, suite: CheckSuite, series: Series, plugins: Registry = NO_PLUGINS
) -> list[SeriesCheck]:
    """For every enabled check of the suite that looks at one series: the value of each
    parameter on this series and where it comes from, as the suite's next run resolves it
    (ADR-0036) with the series' asset type as it is now. Checks across series are left out:
    neither rules nor asset types reach them. A plugin check whose plugin is not installed
    lists the parameters something sets."""
    known = catalogue(plugins)
    checks = await asset_types_service.live(session, scope, suite.checks, series)
    names = await asset_types_service.names(session, [series.asset_type_id])
    facts = dataset_runs.series_facts(series, names)
    out: list[SeriesCheck] = []
    for check in checks:
        if not check.get("enabled", True):
            continue
        info = known.get(check["id"])
        if info is None and not plugin_ids.is_plugin_id(check["id"]):
            continue  # a check a later version no longer ships
        if info is not None and info["scope"] != SERIES_SCOPE:
            continue
        if info is None:
            decided = suite_rules.decide(check, facts).params or {}
            defaults: dict[str, Any] = dict.fromkeys(decided)
            auto: dict[str, Any] = {}
        else:
            defaults, auto = info["defaults"], info["auto"]
        decision, explained = suite_rules.explain(check, facts, defaults, auto)
        out.append(SeriesCheck(check["id"], not decision.skipped, decision.rule, explained))
    return out


async def _dataset_or_error(session: AsyncSession, scope: Scope, dataset_id: uuid.UUID) -> Dataset:
    dataset = await datasets_service.get_dataset(session, scope, dataset_id)
    if dataset is None:
        raise SuiteError("dataset_id", "no such dataset in this workspace")
    return dataset


async def _flush_or_conflict(session: AsyncSession) -> None:
    """Flush; a unique violation on the name (a concurrent write) becomes a 409."""
    try:
        await session.flush()
    except IntegrityError as exc:
        if "uq_check_suites_workspace_id_name" in str(exc.orig):
            raise SuiteNameTakenError from exc
        raise


async def _name_taken(
    session: AsyncSession, scope: Scope, name: str, *, but: uuid.UUID | None = None
) -> bool:
    stmt = select(CheckSuite.id).where(CheckSuite.workspace_id == scope.workspace_id, CheckSuite.name == name)
    if but is not None:
        stmt = stmt.where(CheckSuite.id != but)
    return (await session.execute(stmt)).first() is not None


async def create_suite(
    session: AsyncSession,
    scope: Scope,
    *,
    name: str,
    dataset_id: uuid.UUID,
    schedule: str | None,
    enabled: bool,
    checks: Sequence[dict[str, Any]] | None,
    now: datetime,
    plugins: Registry = NO_PLUGINS,
    preset: str | None = None,
) -> CheckSuite:
    """Validate and store a new suite in the caller's transaction. `plugins` are the plugin
    checks the suite may name. `preset` names a VEE rule preset (spec 056) whose values the
    checks start with; it cannot be combined with `checks`. Check 5 takes the workspace's
    timezone when the suite sets none (spec 060).

    Raises SuiteError (422) or SuiteNameTakenError (409).
    """
    name = validate_name(name)
    schedule = validate_schedule(schedule)
    timezone = await _workspace_timezone(session, scope)
    base = checks_for(checks, preset, plugins)
    stored = with_workspace_timezone(base, timezone)
    if stored is not base:
        # Validated again so the filled zone is held to the same rules as one the request
        # sent: accepted by the core and within the YAML size limit (spec 060).
        stored = validate_checks(stored, plugins)
    await _dataset_or_error(session, scope, dataset_id)
    if await _name_taken(session, scope, name):
        raise SuiteNameTakenError
    suite = CheckSuite(
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        name=name,
        dataset_id=dataset_id,
        schedule=schedule,
        enabled=enabled,
        checks=stored,
        next_run_at=next_run(schedule, enabled, now),
        created_at=now,
        updated_at=now,
    )
    session.add(suite)
    await _flush_or_conflict(session)
    log.info("suite.created", suite_id=str(suite.id), schedule=schedule, n_checks=len(stored))
    return suite


async def get_suite(session: AsyncSession, scope: Scope, suite_id: uuid.UUID) -> CheckSuite | None:
    """One suite of the workspace, or None."""
    suite = await session.get(CheckSuite, suite_id)
    return suite if suite is not None and suite.workspace_id == scope.workspace_id else None


async def list_suites(
    session: AsyncSession, scope: Scope, *, limit: int, cursor: str | None
) -> tuple[list[CheckSuite], str | None]:
    """Suites newest first; keyset pagination."""
    stmt = select(CheckSuite).where(CheckSuite.workspace_id == scope.workspace_id)
    if cursor is not None:
        ts, last_id = decode_keyset(cursor)
        stmt = stmt.where(
            (CheckSuite.created_at < ts) | ((CheckSuite.created_at == ts) & (CheckSuite.id < last_id))
        )
    stmt = stmt.order_by(CheckSuite.created_at.desc(), CheckSuite.id.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    next_cursor = encode_keyset(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def patch_suite(
    session: AsyncSession,
    scope: Scope,
    suite: CheckSuite,
    changes: dict[str, Any],
    *,
    now: datetime,
    plugins: Registry = NO_PLUGINS,
) -> dict[str, Any]:
    """Apply the fields the request sent (`changes` holds only those). Returns what changed,
    as `{field: [before, after]}`, for the audit log. `plugins` are the plugin checks the
    suite may name.

    Raises SuiteError (422) or SuiteNameTakenError (409).
    """
    before = {f: getattr(suite, f) for f in ("name", "dataset_id", "schedule", "enabled", "checks")}
    if "name" in changes:
        name = validate_name(changes["name"])
        if await _name_taken(session, scope, name, but=suite.id):
            raise SuiteNameTakenError
        suite.name = name
    if "dataset_id" in changes:
        suite.dataset_id = (await _dataset_or_error(session, scope, changes["dataset_id"])).id
    if "schedule" in changes:
        suite.schedule = validate_schedule(changes["schedule"])
    if "enabled" in changes:
        suite.enabled = bool(changes["enabled"])
    if "checks" in changes:
        suite.checks = validate_checks(changes["checks"], plugins)
    if before["schedule"] != suite.schedule or before["enabled"] != suite.enabled:
        suite.next_run_at = next_run(suite.schedule, suite.enabled, now)
    suite.updated_at = now
    await _flush_or_conflict(session)
    changed = {}
    for field, old in before.items():
        new = getattr(suite, field)
        if old != new:
            # The audit log keeps ids as strings and does not repeat the whole check list.
            pair = ["changed", "changed"] if field == "checks" else [_plain(old), _plain(new)]
            changed[field] = pair
    return changed


def _plain(value: Any) -> Any:
    return str(value) if isinstance(value, uuid.UUID) else value


# The YAML form (spec 047)


async def _dataset_named(
    session: AsyncSession, scope: Scope, name: str, *, current: uuid.UUID | None = None
) -> uuid.UUID:
    """The id of the workspace's dataset with this name. Dataset names are not unique: when
    several carry the name, the suite's `current` dataset is taken if it is one of them (so
    that saving an export changes nothing), else the document is refused.

    Raises:
        SuiteError: no dataset of that name, or several.
    """
    in_workspace = Dataset.workspace_id == scope.workspace_id
    if current is not None:
        kept = await session.scalar(select(Dataset.name).where(Dataset.id == current, in_workspace))
        if kept == name:
            return current
    ids = list(await session.scalars(select(Dataset.id).where(in_workspace, Dataset.name == name).limit(2)))
    shown = name if len(name) <= 80 else f"{name[:80]}…"
    if not ids:
        raise SuiteError("dataset_id", f"no dataset named `{shown}`")
    if len(ids) > 1:
        raise SuiteError("dataset_id", f"several datasets are named `{shown}`; give them distinct names")
    return ids[0]


async def create_from_document(
    session: AsyncSession,
    scope: Scope,
    doc: suite_yaml.SuiteDocument,
    *,
    now: datetime,
    plugins: Registry = NO_PLUGINS,
) -> CheckSuite:
    """Store a new suite from a parsed YAML document: `create_suite` with the dataset looked
    up by name. Nothing is stored when anything is refused.

    Raises SuiteError (422) or SuiteNameTakenError (409).
    """
    # The fields are validated before the dataset is looked up, as `create_suite` does.
    validate_name(doc.name)
    validate_schedule(doc.schedule)
    validate_checks(doc.checks, plugins)
    if doc.dataset is None:
        raise SuiteError("dataset_id", "is required: the name of a dataset of the workspace")
    dataset_id = await _dataset_named(session, scope, doc.dataset)
    return await create_suite(
        session,
        scope,
        name=doc.name,
        dataset_id=dataset_id,
        schedule=doc.schedule,
        enabled=doc.enabled,
        checks=doc.checks,
        now=now,
        plugins=plugins,
    )


async def replace_from_document(
    session: AsyncSession,
    scope: Scope,
    suite: CheckSuite,
    doc: suite_yaml.SuiteDocument,
    *,
    now: datetime,
    plugins: Registry = NO_PLUGINS,
) -> dict[str, Any]:
    """Replace the suite's name, dataset, schedule, switch and checks with the document's, as
    one `patch_suite`. A document without `dataset` keeps the suite's dataset (the export of
    a suite whose dataset was deleted has none). Returns what changed, for the audit log; a
    document that changes nothing leaves the suite as it was, `updated_at` included.

    Raises SuiteError (422) or SuiteNameTakenError (409).
    """
    changes: dict[str, Any] = {
        "name": doc.name,
        "schedule": doc.schedule,
        "enabled": doc.enabled,
        "checks": doc.checks,
    }
    validate_name(doc.name)
    validate_schedule(doc.schedule)
    validate_checks(doc.checks, plugins)
    if doc.dataset is not None:
        changes["dataset_id"] = await _dataset_named(session, scope, doc.dataset, current=suite.dataset_id)
    updated_at = suite.updated_at
    changed = await patch_suite(session, scope, suite, changes, now=now, plugins=plugins)
    if not changed:
        suite.updated_at = updated_at
        await session.flush()
    return changed


async def export_yaml(session: AsyncSession, suite: CheckSuite, plugins: Registry = NO_PLUGINS) -> str:
    """The suite's YAML form (spec 047). A check the core no longer ships is left out, as in
    the suite's JSON answer; a plugin check is written whether its plugin is installed here
    or not."""
    known = catalogue(plugins)
    names = await dataset_names(session, [suite.dataset_id] if suite.dataset_id is not None else [])
    return suite_yaml.export(
        name=suite.name,
        dataset=names.get(suite.dataset_id) if suite.dataset_id is not None else None,
        schedule=suite.schedule,
        enabled=suite.enabled,
        checks=[c for c in suite.checks if c["id"] in known or plugin_ids.is_plugin_id(c["id"])],
    )


async def delete_suite(session: AsyncSession, suite: CheckSuite) -> None:
    """Delete the suite; its runs and threshold suggestions stay with `suite_id` null."""
    # The delete sets `suite_id` to null on the suggestions that name the suite, which locks
    # their rows after the suite's. Accepting a suggestion (spec 086) locks the suggestion
    # first and its suite second; taking the suggestions first here keeps one order, so the
    # two never wait for each other.
    await session.execute(
        select(ThresholdSuggestion.id)
        .where(ThresholdSuggestion.suite_id == suite.id)
        .order_by(ThresholdSuggestion.id)
        .with_for_update()
    )
    await session.delete(suite)
    await session.flush()


async def start_run(session: AsyncSession, scope: Scope, suite: CheckSuite, *, now: datetime) -> Run:
    """Queue a run of the suite over its dataset's window at `now`, in the caller's transaction.

    Raises NoDatasetError, or DatasetError when the window lies outside the core's range.
    """
    if suite.dataset_id is None:
        raise NoDatasetError
    try:
        run = await dataset_runs.create_dataset_run(
            session, scope, suite.dataset_id, now=now, suite_id=suite.id, checks=list(suite.checks)
        )
    except dataset_runs.DatasetNotFoundError as exc:
        raise NoDatasetError from exc
    suite.last_run_at = now
    return run


async def last_runs(session: AsyncSession, suite_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Run]:
    """The newest run of each suite that has one."""
    if not suite_ids:
        return {}
    stmt = (
        select(Run)
        .where(Run.suite_id.in_(suite_ids))
        .ext(distinct_on(Run.suite_id))
        .order_by(Run.suite_id, Run.created_at.desc(), Run.id.desc())
    )
    return {run.suite_id: run for run in (await session.execute(stmt)).scalars() if run.suite_id is not None}


async def dataset_names(session: AsyncSession, dataset_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Names of the datasets, by id."""
    if not dataset_ids:
        return {}
    rows = await session.execute(select(Dataset.id, Dataset.name).where(Dataset.id.in_(dataset_ids)))
    return {dataset_id: name for dataset_id, name in rows}


# The scheduler (worker path)


async def claim_due_suites(
    factory: async_sessionmaker[AsyncSession], now: datetime
) -> list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
    """Suites whose schedule is due, with a ten-minute lease: (suite, org, workspace)."""
    async with factory() as session, session.begin():
        rows = await session.execute(CLAIM_DUE_SQL, {"now": now})
        return [(r.suite_id, r.org_id, r.workspace_id) for r in rows]


async def fire_suite(
    factory: async_sessionmaker[AsyncSession], suite_id: uuid.UUID, now: datetime
) -> uuid.UUID | None:
    """Start the run of one claimed suite (in its org's factory) and set its next firing.

    Returns the run's id, or None when no run was started: the previous run of the suite has
    not finished, or the suite changed since the claim. Either way the next firing is the
    first one after `now`, so downtime gives one run and not one per missed firing.
    """
    async with factory() as session, session.begin():
        suite = await session.get(CheckSuite, suite_id, with_for_update=True)
        if suite is None:
            return None
        suite.next_run_at = next_run(suite.schedule, suite.enabled, now)
        if suite.next_run_at is None or suite.dataset_id is None:
            return None
        busy = select(Run.id).where(Run.suite_id == suite.id, Run.status.in_(ACTIVE_STATUSES)).limit(1)
        if (await session.execute(busy)).first() is not None:
            log.info("suite.skipped_busy", suite_id=str(suite.id))
            return None
        scope = Scope(org_id=suite.org_id, workspace_id=suite.workspace_id)
        try:
            run = await start_run(session, scope, suite, now=now)
        except (NoDatasetError, datasets_service.DatasetError) as exc:
            log.warning("suite.not_started", suite_id=str(suite.id), reason=type(exc).__name__)
            return None
        await runs_service.enqueue_run(
            session, run.id, suite.org_id, queue=runs_service.queue_for(run.checks, run.workspace_id)
        )
        log.info("suite.fired", suite_id=str(suite.id), run_id=str(run.id))
        return run.id


async def fire_due_suites(factory: async_sessionmaker[AsyncSession], now: datetime) -> list[uuid.UUID]:
    """One scheduler tick: start a run for every due suite. Returns the runs started."""
    started = []
    for suite_id, org_id, _workspace in await claim_due_suites(factory, now):
        run_id = await fire_suite(for_org(factory, org_id), suite_id, now)
        if run_id is not None:
            started.append(run_id)
    return started
