"""Threshold suggestions (spec 039, spec 086): what people decide about findings, counted per
series and check, the suggestion "this check looks too sensitive here" where they contradict
it often enough, the value that would loosen it, and accepting that value into the suite.

A signal is a decision of a person inside the window: a finding marked as a false positive,
a rejected correction that answers a finding (both contradict the check), or an approved
one (somebody found the finding worth a repair; it counts against the others). `refresh`
makes the open suggestions of one org agree with the signals and, for the checks of
`suggestion_values.RULES`, fills in the parameter, its current and suggested value and the
effect; it changes no suite. `accept` does, on an editor's request: it writes the value as a
rule for the one series. The counting is pure (`tally`, `qualifies`, `evidence_of`); the
rest reads and writes inside the org's row-level security.

Lock order, for everything that locks more than one of these rows: suggestions in ascending
id order, then the suite. `refresh` locks the open suggestions it is going to update or
delete by id before it writes any (an update that sets `suite_id` then takes a key-share lock
on that suite); `accept` locks its one suggestion and then the suite; `suites.delete_suite`
locks the suite's suggestions by id and then deletes the suite. A suite's own update takes
the suite's row alone.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from sqlalchemy import and_, delete, func, null, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun import core
from tabayyun.authz.scope import Scope
from tabayyun.db.models import (
    CheckSuite,
    Correction,
    DatasetSeries,
    Finding,
    Run,
    Series,
    ThresholdSuggestion,
    User,
)
from tabayyun.plugins import is_plugin_id
from tabayyun.plugins.registry import Registry
from tabayyun.services import asset_types as asset_types_service
from tabayyun.services import suggestion_values as values
from tabayyun.services import suite_rules, suites
from tabayyun.services.dataset_runs import series_facts
from tabayyun.services.pagination import decode_keyset, encode_keyset

log = structlog.get_logger()

MAX_NOTE = 500
ORGS_SQL = text("SELECT tabayyun_orgs_with_feedback(:since)")
OPEN_ONLY = text("status = 'open'")
# One refresh of an org at a time, until its transaction ends. Two that overlap could
# otherwise bring a suggestion back: the first reads, the second inserts, somebody dismisses
# it, and the first inserts again from what it read.
REFRESH_LOCK_SQL = text(
    "SELECT pg_advisory_xact_lock(hashtextextended("
    "'suggestions:' || coalesce(current_setting('app.org_id', true), ''), 0))"
)

SignalKind = Literal["false_positive", "rejected", "approved"]
StatusFilter = Literal["open", "dismissed", "accepted", "all"]
# The statuses a person gave a suggestion; the job leaves such a suggestion alone.
DECIDED = ("dismissed", "accepted")
GLOB_CHARACTERS = ("*", "?")
# A series and one of the catalogue's checks.
Pair = tuple[uuid.UUID, str]


class SuggestionError(Exception):
    """A decision about a suggestion that cannot be made; `code` is what the API answers."""

    code = "error"

    def __init__(self) -> None:
        super().__init__(self.code)


class NotOpenError(SuggestionError):
    """Only an open suggestion can be dismissed or accepted (409)."""

    code = "not_open"


class NoValueError(SuggestionError):
    """The suggestion has no value to accept (422)."""

    code = "no_value"


class SuiteGoneError(SuggestionError):
    """The suite the value was computed for no longer exists (409)."""

    code = "suite_gone"


class StaleError(SuggestionError):
    """The suite's value for the series is no longer the one the suggestion was computed
    from (409): the check or a rule changed, was switched off or skips the series now."""

    code = "stale"


class TooManyRulesError(SuggestionError):
    """The check already has as many rules as a suite stores (422)."""

    code = "too_many_rules"


class AmbiguousSeriesError(SuggestionError):
    """A rule by the series' external id would decide for more than that series (422)."""

    code = "ambiguous_series"


class RuleRefusedError(SuggestionError):
    """The suite with the new rule does not pass the suite's own validation (422); `reason`
    is what that validation says."""

    code = "rule_refused"

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason


# Counting (pure)


@dataclass(frozen=True)
class Signal:
    """One decision of a person about a finding of `check_id` on a series."""

    series_id: uuid.UUID
    check_id: str
    kind: SignalKind
    at: datetime


@dataclass
class Tally:
    """The signals of one series and check inside the window."""

    false_positives: int = 0
    rejected_corrections: int = 0
    approved_corrections: int = 0
    # When each contradicting signal (false positive, rejected correction) was made.
    contradicting_at: list[datetime] = field(default_factory=list)

    @property
    def contradicting(self) -> int:
        return self.false_positives + self.rejected_corrections

    @property
    def last_signal_at(self) -> datetime | None:
        return max(self.contradicting_at, default=None)


def tally(signals: Iterable[Signal]) -> dict[Pair, Tally]:
    """The signals counted per series and check. Signals about plugin checks are left out:
    a suggestion is about a built-in check's thresholds (spec 046)."""
    out: dict[Pair, Tally] = {}
    for signal in signals:
        if is_plugin_id(signal.check_id):
            continue
        counted = out.setdefault((signal.series_id, signal.check_id), Tally())
        if signal.kind == "approved":
            counted.approved_corrections += 1
            continue
        if signal.kind == "false_positive":
            counted.false_positives += 1
        else:
            counted.rejected_corrections += 1
        counted.contradicting_at.append(signal.at)
    return out


def qualifies(counted: Tally, min_signals: int, dismissed_at: datetime | None = None) -> bool:
    """Whether a series and check deserve an open suggestion: at least `min_signals`
    contradicting signals, and more of them than approved corrections. After a dismissal
    (`dismissed_at`, the newest one) that many of them must also be newer than it."""
    if counted.contradicting < min_signals or counted.contradicting <= counted.approved_corrections:
        return False
    if dismissed_at is None:
        return True
    return sum(1 for at in counted.contradicting_at if at > dismissed_at) >= min_signals


def evidence_of(counted: Tally, window_days: int) -> dict[str, Any]:
    """The counts a suggestion stores; `last_signal_at` is the newest contradicting signal."""
    last = counted.last_signal_at
    return {
        "window_days": window_days,
        "false_positives": counted.false_positives,
        "rejected_corrections": counted.rejected_corrections,
        "approved_corrections": counted.approved_corrections,
        "last_signal_at": None if last is None else last.astimezone(UTC).isoformat(),
    }


# The job


async def orgs_with_feedback(factory: async_sessionmaker[AsyncSession], since: datetime) -> list[uuid.UUID]:
    """The orgs the job has to visit: those with a signal since `since`, and those with an
    open suggestion (which may no longer qualify). `factory` names no org: the database
    function crosses them."""
    async with factory() as session, session.begin():
        rows = (await session.execute(ORGS_SQL, {"since": since})).scalars().all()
    return sorted(uuid.UUID(str(org)) for org in rows)


async def _signals(session: AsyncSession, since: datetime, now: datetime) -> list[Signal]:
    """Every signal of the session's org made in `[since, now]`."""
    marked = await session.execute(
        select(Finding.series_id, Finding.check_id, Finding.feedback_at).where(
            Finding.feedback == "false_positive", Finding.feedback_at >= since, Finding.feedback_at <= now
        )
    )
    signals = [
        Signal(series_id, check_id, "false_positive", at)
        for series_id, check_id, at in marked.all()
        if at is not None
    ]
    # The check of a correction is its finding's. `corrections.finding_id` is no foreign key
    # (`findings` is a hypertable): a finding that is gone gives no check and no signal.
    check_id = (
        select(Finding.check_id)
        .where(Finding.id == Correction.finding_id, Finding.series_id == Correction.series_id)
        .limit(1)
        .correlate(Correction)
        .scalar_subquery()
    )
    decided = await session.execute(
        select(Correction.series_id, check_id, Correction.status, Correction.decided_at).where(
            Correction.status.in_(("approved", "rejected")),
            Correction.finding_id.is_not(None),
            Correction.decided_at >= since,
            Correction.decided_at <= now,
        )
    )
    for series_id, check, status, at in decided.all():
        if check is not None and at is not None:
            signals.append(Signal(series_id, check, "approved" if status == "approved" else "rejected", at))
    return signals


async def _last_dismissals(session: AsyncSession) -> dict[Pair, datetime]:
    """The newest decision per series and check: a dismissal, or an accept, after which the
    pair is treated as after a dismissal (spec 086)."""
    rows = await session.execute(
        select(
            ThresholdSuggestion.series_id,
            ThresholdSuggestion.check_id,
            func.max(ThresholdSuggestion.decided_at),
        )
        .where(ThresholdSuggestion.status.in_(DECIDED), ThresholdSuggestion.decided_at.is_not(None))
        .group_by(ThresholdSuggestion.series_id, ThresholdSuggestion.check_id)
    )
    return {(series_id, check_id): at for series_id, check_id, at in rows.all() if at is not None}


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


# The value (spec 086)


@dataclass(frozen=True)
class ValueFields:
    """The columns of a suggestion that say what to change: the suite the value is for, the
    parameter, its value for the series now, the suggested one and its effect. Without a
    suite there is no value; with a suite and no value the other four are null."""

    suite_id: uuid.UUID | None = None
    param: str | None = None
    current_value: Any = None
    suggested_value: Any = None
    effect: dict[str, Any] | None = None

    @classmethod
    def of(cls, suggestion: ThresholdSuggestion) -> ValueFields:
        """The fields as a suggestion row holds them."""
        return cls(
            suggestion.suite_id,
            suggestion.param,
            suggestion.current_value,
            suggestion.suggested_value,
            suggestion.effect,
        )

    def columns(self) -> dict[str, Any]:
        """The fields by column name, for a statement. A JSON column without a value gets
        SQL NULL: a plain None would be stored as the JSON value `null`."""

        def stored(value: Any) -> Any:
            return null() if value is None else value

        return {
            "suite_id": self.suite_id,
            "param": self.param,
            "current_value": stored(self.current_value),
            "suggested_value": stored(self.suggested_value),
            "effect": stored(self.effect),
        }


NO_VALUE = ValueFields()


@dataclass(frozen=True)
class Applied:
    """How a suite's check runs on one series now: the check's place in the suite, the check,
    the rule that decides for the series and the value of the one parameter."""

    index: int
    check: dict[str, Any]
    decision: suite_rules.Decision
    value: Any


def applied(
    rule: values.Rule,
    checks: Sequence[dict[str, Any]],
    series: Series,
    asset_types: Mapping[uuid.UUID, str] | None = None,
) -> Applied | None:
    """The rule's parameter for the series as a run of the suite resolves it (spec 047): the
    first matching rule's params over the check's params over the thresholds of the series'
    asset type (spec 089; the check's `templates`, when `checks` carry them) over the check's
    default. `asset_types` names the asset types by id, for rules that ask for one. None
    when the check is not in the suite, is switched off, or a rule skips the series."""
    for index, check in enumerate(checks):
        if check.get("id") != rule.check_id:
            continue
        if not check.get("enabled", True):
            return None
        decision = suite_rules.decide(check, series_facts(series, asset_types))
        if decision.params is None:
            return None
        defaults = suites.catalogue()[rule.check_id]["defaults"]
        value = decision.params.get(rule.param)
        # The check as the suite stores it: the templates are the server's, never written back.
        own = {key: item for key, item in check.items() if key != "templates"}
        return Applied(index, own, decision, defaults.get(rule.param) if value is None else value)
    return None


async def applied_now(
    session: AsyncSession, rule: values.Rule, suite: CheckSuite, series: Series
) -> Applied | None:
    """`applied` for the suite and the series' asset type as they are now: what the suite's
    next run resolves for the series (spec 089, behaviour 6)."""
    scope = Scope(org_id=series.org_id, workspace_id=series.workspace_id)
    checks = await asset_types_service.live(session, scope, suite.checks, series)
    names = await asset_types_service.names(session, [series.asset_type_id])
    return applied(rule, checks, series, names)


async def _in_dataset(session: AsyncSession, suite: CheckSuite, series: Series) -> bool:
    """Whether the series is one of the suite's dataset, so that a run of the suite checks it."""
    if suite.dataset_id is None:
        return False
    member = await session.execute(
        select(DatasetSeries.series_id).where(
            DatasetSeries.dataset_id == suite.dataset_id, DatasetSeries.series_id == series.id
        )
    )
    return member.first() is not None


async def _suite_of_newest_false_positive(
    session: AsyncSession, series: Series, check_id: str, since: datetime, now: datetime
) -> CheckSuite | None:
    """The suite of the last run of the newest false positive in the window, or None: the
    finding came from a one-off run, or the suite is gone. Looked up in the series' workspace."""
    in_workspace = Run.workspace_id == series.workspace_id
    newest = await session.execute(
        select(Run.suite_id)
        .select_from(Finding)
        .outerjoin(Run, and_(Run.id == Finding.last_run_id, in_workspace))
        .where(
            Finding.series_id == series.id,
            Finding.check_id == check_id,
            Finding.feedback == "false_positive",
            Finding.feedback_at >= since,
            Finding.feedback_at <= now,
        )
        .order_by(Finding.feedback_at.desc(), Finding.id.desc())
        .limit(1)
    )
    suite_id = newest.scalar_one_or_none()
    if suite_id is None:
        return None
    suite: CheckSuite | None = await session.scalar(
        select(CheckSuite).where(CheckSuite.id == suite_id, CheckSuite.workspace_id == series.workspace_id)
    )
    return suite


async def _value_for(
    session: AsyncSession, series: Series, check_id: str, since: datetime, now: datetime
) -> ValueFields:
    """What an open suggestion for the series and check says to change (spec 086, behaviour
    1 to 4 and 8), from the findings of the suite's runs. Everything is read in the series'
    workspace, inside the session's org."""
    rule = values.RULES.get(check_id)
    if rule is None:
        return NO_VALUE
    suite = await _suite_of_newest_false_positive(session, series, check_id, since, now)
    if suite is None:
        return NO_VALUE
    without = ValueFields(suite_id=suite.id)
    found = await applied_now(session, rule, suite, series)
    if found is None or not await _in_dataset(session, suite, series):
        return without
    marked_in_window = and_(
        Finding.feedback == "false_positive", Finding.feedback_at >= since, Finding.feedback_at <= now
    )
    run_in_window = and_(Run.created_at >= since, Run.created_at <= now)
    rows = (
        await session.execute(
            select(
                Finding.id, Finding.evidence, marked_in_window.label("marked"), run_in_window.label("recent")
            )
            .join(Run, Run.id == Finding.last_run_id)
            .where(
                Finding.series_id == series.id,
                Finding.check_id == check_id,
                Run.suite_id == suite.id,
                Run.workspace_id == series.workspace_id,
                or_(marked_in_window, run_in_window),
            )
            .order_by(Finding.feedback_at.desc().nulls_last(), Finding.id.desc())
        )
    ).all()
    marked = [values.statistic(rule, row.evidence) for row in rows if row.marked]
    # The threshold the newest usable false positive was judged with: the current value
    # where the stored one is `auto`.
    effective = next(
        (
            values.compared(rule, row.evidence)
            for row in rows
            if row.marked and values.statistic(rule, row.evidence) is not None
        ),
        None,
    )
    current = values.current_number(rule, found.value, effective)
    if current is None:
        return without
    recent = [row for row in rows if row.recent]
    confirmed: set[uuid.UUID] = set()
    if recent:
        # `corrections.finding_id` is no foreign key; the series ties it to this workspace.
        answered = await session.execute(
            select(Correction.finding_id).where(
                Correction.series_id == series.id,
                Correction.status == "approved",
                Correction.finding_id.in_([row.id for row in recent]),
            )
        )
        confirmed = {finding_id for finding_id in answered.scalars() if finding_id is not None}
    suggested = values.suggest(
        rule,
        current,
        marked,
        [values.statistic(rule, row.evidence) for row in recent],
        [values.statistic(rule, row.evidence) for row in recent if row.id in confirmed],
    )
    if suggested is None:
        return without
    try:
        # The check must accept the value together with what else applies to the series.
        core.validate_configs(
            [{"id": check_id, "params": {**(found.decision.params or {}), rule.param: suggested.value}}]
        )
    except ValueError:
        return without
    return ValueFields(suite.id, rule.param, found.value, suggested.value, suggested.effect)


async def _insert(
    session: AsyncSession,
    wanted: Mapping[Pair, tuple[dict[str, Any], ValueFields]],
    series: Mapping[uuid.UUID, Series],
) -> int:
    """An open suggestion per pair, with its counts and value; a pair another run opened
    meanwhile is skipped (the unique index of open suggestions). Returns how many were
    inserted."""
    rows = [
        {
            "id": uuid.uuid4(),
            "org_id": series[series_id].org_id,
            "workspace_id": series[series_id].workspace_id,
            "series_id": series_id,
            "check_id": check_id,
            "direction": "loosen",
            "status": "open",
            "evidence": evidence,
            **fields.columns(),
        }
        for (series_id, check_id), (evidence, fields) in sorted(
            wanted.items(), key=lambda item: (str(item[0][0]), item[0][1])
        )
        if series_id in series
    ]
    if not rows:
        return 0
    made = await session.execute(
        pg_insert(ThresholdSuggestion)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["series_id", "check_id"], index_where=OPEN_ONLY)
        .returning(ThresholdSuggestion.id)
    )
    return len(made.all())


async def refresh(
    factory: async_sessionmaker[AsyncSession], now: datetime, *, window_days: int, min_signals: int
) -> dict[str, int]:
    """Make the open suggestions of the factory's org agree with the signals of the
    `window_days` before `now`, in one transaction and one refresh of the org at a time
    (an advisory lock held to its end): insert one for each qualifying series and
    check without it, update the counts and the value (spec 086) that changed, delete the
    open ones that no longer qualify. Dismissed and accepted suggestions stay as they are.
    Writes no audit event and changes no suite: no user acted.

    Returns `{"inserted", "updated", "deleted"}`.
    """
    since = now - timedelta(days=window_days)
    counts = {"inserted": 0, "updated": 0, "deleted": 0}
    async with factory() as session, session.begin():
        await session.execute(REFRESH_LOCK_SQL)
        tallies = tally(await _signals(session, since, now))
        # The open suggestions are read before the dismissals. A dismissal committed between
        # the two reads is then still seen as open here (nothing is inserted, and the guarded
        # statements below leave it alone); read the other way round it would be seen as
        # neither, and the pair would get a new suggestion from the signals it was dismissed
        # with.
        rows = await session.execute(select(ThresholdSuggestion).where(ThresholdSuggestion.status == "open"))
        existing = {
            (row.series_id, row.check_id): (row.id, row.evidence, ValueFields.of(row))
            for row in rows.scalars()
        }
        dismissed = await _last_dismissals(session)
        counted = {
            pair: evidence_of(counted, window_days)
            for pair, counted in tallies.items()
            if qualifies(counted, min_signals, dismissed.get(pair))
        }
        found = await session.execute(select(Series).where(Series.id.in_({s for s, _ in counted})))
        series = {row.id: row for row in found.scalars()}
        wanted = {
            pair: (evidence, await _value_for(session, series[pair[0]], pair[1], since, now))
            for pair, evidence in counted.items()
            if pair[0] in series
        }
        stale = [id_ for pair, (id_, _evidence, _fields) in existing.items() if pair not in wanted]
        changed = [
            (id_, wanted[pair])
            for pair, (id_, evidence, fields) in existing.items()
            if pair in wanted and (evidence, fields) != wanted[pair]
        ]
        # Every row that is going to be deleted or updated is locked first, in the order of
        # the module's lock order (suggestions by id): a suite's deletion locks its
        # suggestions in that order too, so the two never hold one row each and wait for the
        # other's.
        touched = sorted([*stale, *(id_ for id_, _wanted in changed)])
        if touched:
            await session.execute(
                select(ThresholdSuggestion.id)
                .where(ThresholdSuggestion.id.in_(touched))
                .order_by(ThresholdSuggestion.id)
                .with_for_update()
            )
        # The statements name `status = 'open'` again: a suggestion somebody dismissed or
        # accepted since the read is theirs.
        if stale:
            counts["deleted"] = _rowcount(
                await session.execute(
                    delete(ThresholdSuggestion).where(
                        ThresholdSuggestion.id.in_(stale), ThresholdSuggestion.status == "open"
                    )
                )
            )
        for id_, (evidence, fields) in sorted(changed, key=lambda item: item[0]):
            counts["updated"] += _rowcount(
                await session.execute(
                    update(ThresholdSuggestion)
                    .where(ThresholdSuggestion.id == id_, ThresholdSuggestion.status == "open")
                    .values(evidence=evidence, updated_at=func.now(), **fields.columns())
                )
            )
        counts["inserted"] = await _insert(
            session, {pair: item for pair, item in wanted.items() if pair not in existing}, series
        )
    if any(counts.values()):
        log.info("suggestions.refreshed", **counts)
    return counts


# Reads and the decisions


async def list_for_series(
    session: AsyncSession, series_id: uuid.UUID, status: StatusFilter = "open"
) -> list[ThresholdSuggestion]:
    """The series' suggestions, newest first; `status` keeps the open, the dismissed or the
    accepted ones."""
    stmt = select(ThresholdSuggestion).where(ThresholdSuggestion.series_id == series_id)
    if status != "all":
        stmt = stmt.where(ThresholdSuggestion.status == status)
    stmt = stmt.order_by(ThresholdSuggestion.created_at.desc(), ThresholdSuggestion.id.desc())
    return list((await session.execute(stmt)).scalars().all())


async def list_for_workspace(
    session: AsyncSession, scope: Scope, *, status: StatusFilter = "open", limit: int, cursor: str | None
) -> tuple[list[ThresholdSuggestion], str | None]:
    """One page of the workspace's suggestions, newest first, and the cursor of the next page
    (keyset pagination).

    Raises:
        ValueError: the cursor is not one this list gave.
    """
    stmt = select(ThresholdSuggestion).where(ThresholdSuggestion.workspace_id == scope.workspace_id)
    if status != "all":
        stmt = stmt.where(ThresholdSuggestion.status == status)
    if cursor is not None:
        ts, last_id = decode_keyset(cursor)
        stmt = stmt.where(
            (ThresholdSuggestion.created_at < ts)
            | ((ThresholdSuggestion.created_at == ts) & (ThresholdSuggestion.id < last_id))
        )
    stmt = stmt.order_by(ThresholdSuggestion.created_at.desc(), ThresholdSuggestion.id.desc()).limit(
        limit + 1
    )
    rows = list((await session.execute(stmt)).scalars())
    next_cursor = encode_keyset(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def get_suggestion(
    session: AsyncSession, scope: Scope, suggestion_id: uuid.UUID, *, lock: bool = False
) -> ThresholdSuggestion | None:
    """The suggestion in the scope's workspace, or None; with `lock` its row is locked and read
    again, so that of two decisions about it the second sees the first."""
    stmt = select(ThresholdSuggestion).where(
        ThresholdSuggestion.id == suggestion_id, ThresholdSuggestion.workspace_id == scope.workspace_id
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one_or_none()


def _note(note: str | None) -> str | None:
    trimmed = (note or "").strip()
    return trimmed[:MAX_NOTE] or None


async def _decide(
    session: AsyncSession,
    suggestion: ThresholdSuggestion,
    status: Literal["dismissed", "accepted"],
    *,
    user_id: uuid.UUID | None,
    note: str | None,
) -> None:
    """`open` → `status`, with who, when (the database's clock) and the note."""
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    suggestion.status = status
    suggestion.decided_by = user_id
    suggestion.decided_at = now
    suggestion.decision_note = _note(note)
    suggestion.updated_at = now
    await session.flush()


async def dismiss(
    session: AsyncSession, suggestion: ThresholdSuggestion, *, user_id: uuid.UUID | None, note: str | None
) -> ThresholdSuggestion:
    """`open` → `dismissed`, with who, when (the database's clock) and the note. The caller
    holds the row's lock (`get_suggestion(..., lock=True)`).

    Raises:
        NotOpenError: the suggestion is dismissed or accepted already.
    """
    if suggestion.status != "open":
        raise NotOpenError
    await _decide(session, suggestion, "dismissed", user_id=user_id, note=note)
    log.info("suggestion.dismissed", suggestion_id=str(suggestion.id), check_id=suggestion.check_id)
    return suggestion


@dataclass(frozen=True)
class Accepted:
    """What an accept did: the suite it changed and what `suites.patch_suite` reports as
    changed, for the suite's audit event."""

    suite: CheckSuite
    changed: dict[str, Any]


async def _ambiguous(session: AsyncSession, suite: CheckSuite, series: Series) -> bool:
    """Whether a rule `where: {name: <external id>}` would decide for more than this series
    in the suite's dataset: the external id reads as a glob, or another member carries it as
    its name or external id (a rule's `name` matches either, spec 047)."""
    external_id = series.external_id
    if any(c in external_id for c in GLOB_CHARACTERS):
        return True
    other = await session.execute(
        select(Series.id)
        .join(DatasetSeries, DatasetSeries.series_id == Series.id)
        .where(
            DatasetSeries.dataset_id == suite.dataset_id,
            Series.workspace_id == series.workspace_id,
            Series.id != series.id,
            or_(Series.name == external_id, Series.external_id == external_id),
        )
        .limit(1)
    )
    return other.first() is not None


def same_json(seen: Any, stored: Any) -> bool:
    """Whether a value a client sent is the stored JSON value: numbers by value (a client
    writes 4.0 as 4), a boolean only equal to a boolean, everything else as it is."""
    if isinstance(seen, bool) or isinstance(stored, bool):
        return isinstance(seen, bool) and isinstance(stored, bool) and seen == stored
    return bool(seen == stored)


async def accept(
    session: AsyncSession,
    scope: Scope,
    suggestion: ThresholdSuggestion,
    series: Series,
    *,
    seen_suite_id: uuid.UUID,
    seen_param: str,
    seen_current: Any,
    seen_suggested: Any,
    user_id: uuid.UUID | None,
    note: str | None,
    now: datetime,
    plugins: Registry = suites.NO_PLUGINS,
) -> Accepted:
    """Write the suggested value into its suite as a rule for the one series, and make the
    suggestion `accepted` (spec 086, behaviour 6), all in the caller's transaction.

    The caller holds the suggestion's lock (`get_suggestion(..., lock=True)`) and passes its
    series, read in the same scope, and everything the confirmation named as the person saw
    it: the suite, the parameter, the current and the suggested value (`seen_suite_id`,
    `seen_param`, `seen_current`, `seen_suggested`). The job may have written other ones
    since (another suite when a newer false positive came from it, with the same values or
    not), and only what was confirmed is written, where it was confirmed. The suite's row
    is locked here, after the suggestion's:
    every writer that takes both takes them in this order (`suites.delete_suite` locks the
    suggestions that name the suite before it deletes), and a suite update takes the suite's
    row only, so no two of them wait for each other. Under the lock the value the series has
    in the suite is resolved again; the check's entry then gets a new first rule
    `{"where": {"name": <external id>}, "params": {...}}` whose params are those of the rule
    that matched the series before, with the suggested value laid over. The changed checks
    go through `suites.patch_suite`, so through the validation of the suite API. No finding
    is touched: the next run uses the rule.

    Raises:
        NotOpenError: the suggestion is decided already.
        NoValueError: it has no value.
        SuiteGoneError: its suite was deleted.
        StaleError: the suggestion's suite, parameter or values are no longer the ones the
            person saw, or the
            series' value in the suite is no longer the recorded current value (also: the
            check is gone, switched off or skipped for the series, or the series left the
            suite's dataset).
        AmbiguousSeriesError: a rule by the external id would decide for other series too.
        TooManyRulesError: the check has no room for another rule.
        RuleRefusedError: the suite's validation refuses the changed checks.
    """
    if suggestion.status != "open":
        raise NotOpenError
    rule = values.RULES.get(suggestion.check_id)
    if rule is None or suggestion.param != rule.param or suggestion.suggested_value is None:
        raise NoValueError
    if suggestion.suite_id is None:
        raise SuiteGoneError
    if (
        seen_suite_id != suggestion.suite_id
        or seen_param != suggestion.param
        or not same_json(seen_suggested, suggestion.suggested_value)
        or not same_json(seen_current, suggestion.current_value)
    ):
        raise StaleError
    suite = (
        await session.execute(
            select(CheckSuite)
            .where(CheckSuite.id == suggestion.suite_id, CheckSuite.workspace_id == scope.workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if suite is None:
        raise SuiteGoneError
    found = await applied_now(session, rule, suite, series)
    if (
        found is None
        or found.value != suggestion.current_value
        or not await _in_dataset(session, suite, series)
    ):
        raise StaleError
    if await _ambiguous(session, suite, series):
        raise AmbiguousSeriesError
    rules = list(found.check.get("rules") or [])
    if len(rules) >= suite_rules.MAX_RULES:
        raise TooManyRulesError
    earlier = {} if found.decision.rule is None else dict(rules[found.decision.rule].get("params") or {})
    first = {
        "where": {"name": series.external_id},
        "params": {**earlier, rule.param: suggestion.suggested_value},
    }
    checks = [dict(check) for check in suite.checks]
    checks[found.index] = {**found.check, "rules": [first, *rules]}
    try:
        changed = await suites.patch_suite(
            session, scope, suite, {"checks": checks}, now=now, plugins=plugins
        )
    except suites.SuiteError as exc:
        raise RuleRefusedError(exc.message) from exc
    await _decide(session, suggestion, "accepted", user_id=user_id, note=note)
    log.info(
        "suggestion.accepted",
        suggestion_id=str(suggestion.id),
        check_id=suggestion.check_id,
        suite_id=str(suite.id),
    )
    return Accepted(suite=suite, changed=changed)


# Serialisation


@dataclass(frozen=True)
class Names:
    """What a suggestion's answer names beside its own columns."""

    users: Mapping[uuid.UUID, str]
    series: Mapping[uuid.UUID, str]
    suites: Mapping[uuid.UUID, str]


async def names_for(session: AsyncSession, suggestions: Sequence[ThresholdSuggestion]) -> Names:
    """The display names of the people who decided the suggestions, and the names of their
    series and suites. A suite that is not found (deleted, or not the session's) has none."""

    async def named(model: Any, column: Any, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await session.execute(select(model.id, column).where(model.id.in_(ids)))
        return {row_id: name for row_id, name in rows.all()}

    return Names(
        users=await named(User, User.display_name, {s.decided_by for s in suggestions if s.decided_by}),
        series=await named(Series, Series.name, {s.series_id for s in suggestions}),
        suites=await named(CheckSuite, CheckSuite.name, {s.suite_id for s in suggestions if s.suite_id}),
    )


def to_dict(suggestion: ThresholdSuggestion, names: Names) -> dict[str, Any]:
    """The API's form of a suggestion. `acceptable`: it is open, has a value and its suite
    exists."""
    by = suggestion.decided_by
    suite_id = suggestion.suite_id
    suite = (
        {"id": str(suite_id), "name": names.suites[suite_id]}
        if suite_id is not None and suite_id in names.suites
        else None
    )
    return {
        "id": str(suggestion.id),
        "series_id": str(suggestion.series_id),
        "series_name": names.series.get(suggestion.series_id),
        "check_id": suggestion.check_id,
        "direction": suggestion.direction,
        "status": suggestion.status,
        "evidence": suggestion.evidence,
        "suite": suite,
        "param": suggestion.param,
        "current_value": suggestion.current_value,
        "suggested_value": suggestion.suggested_value,
        "effect": suggestion.effect,
        "acceptable": suggestion.status == "open"
        and suggestion.suggested_value is not None
        and suite is not None,
        "created_at": suggestion.created_at,
        "updated_at": suggestion.updated_at,
        "decided_by": None if by is None else {"id": str(by), "name": names.users.get(by)},
        "decided_at": suggestion.decided_at,
        "decision_note": suggestion.decision_note,
    }


def audit_details(suggestion: ThresholdSuggestion, series: Series) -> dict[str, Any]:
    """What the audit event of a dismissal says: series, check, the counts and the note."""
    return {
        "series_id": str(series.id),
        "series": series.name,
        "check_id": suggestion.check_id,
        "evidence": suggestion.evidence,
        "note": suggestion.decision_note,
    }


def accepted_details(suggestion: ThresholdSuggestion, series: Series, suite: CheckSuite) -> dict[str, Any]:
    """What the audit event of an accept says: series, check, the parameter, its value before
    and after, the suite and the note."""
    return {
        "series_id": str(series.id),
        "series": series.name,
        "check_id": suggestion.check_id,
        "param": suggestion.param,
        "from": suggestion.current_value,
        "to": suggestion.suggested_value,
        "suite_id": str(suite.id),
        "suite": suite.name,
        "note": suggestion.decision_note,
    }
