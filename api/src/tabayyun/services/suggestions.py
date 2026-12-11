"""Threshold suggestions (spec 039): what people decide about findings, counted per series
and check, and the suggestion "this check looks too sensitive here" where they contradict
it often enough.

A signal is a decision of a person inside the window: a finding marked as a false positive,
a rejected correction that answers a finding (both contradict the check), or an approved
one (somebody found the finding worth a repair; it counts against the others). `refresh`
makes the open suggestions of one org agree with the signals; it computes no new value and
changes no suite (S18-3). The counting is pure (`tally`, `qualifies`, `evidence_of`); the
rest reads and writes inside the org's row-level security.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.authz.scope import Scope
from tabayyun.db.models import Correction, Finding, Series, ThresholdSuggestion, User
from tabayyun.plugins import is_plugin_id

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
StatusFilter = Literal["open", "dismissed", "all"]
# A series and one of the catalogue's checks.
Pair = tuple[uuid.UUID, str]


class NotOpenError(Exception):
    """Only an open suggestion can be dismissed."""

    code = "not_open"

    def __init__(self) -> None:
        super().__init__(self.code)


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
    """The newest dismissal per series and check."""
    rows = await session.execute(
        select(
            ThresholdSuggestion.series_id,
            ThresholdSuggestion.check_id,
            func.max(ThresholdSuggestion.decided_at),
        )
        .where(ThresholdSuggestion.status == "dismissed", ThresholdSuggestion.decided_at.is_not(None))
        .group_by(ThresholdSuggestion.series_id, ThresholdSuggestion.check_id)
    )
    return {(series_id, check_id): at for series_id, check_id, at in rows.all() if at is not None}


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


async def _insert(session: AsyncSession, wanted: Mapping[Pair, dict[str, Any]]) -> int:
    """An open suggestion per pair; a pair another run opened meanwhile is skipped (the unique
    index of open suggestions). Returns how many were inserted."""
    if not wanted:
        return 0
    rows = await session.execute(
        select(Series.id, Series.org_id, Series.workspace_id).where(Series.id.in_({s for s, _ in wanted}))
    )
    tenants = {series_id: (org_id, workspace_id) for series_id, org_id, workspace_id in rows.all()}
    values = [
        {
            "id": uuid.uuid4(),
            "org_id": tenants[series_id][0],
            "workspace_id": tenants[series_id][1],
            "series_id": series_id,
            "check_id": check_id,
            "direction": "loosen",
            "status": "open",
            "evidence": evidence,
        }
        for (series_id, check_id), evidence in sorted(
            wanted.items(), key=lambda item: (str(item[0][0]), item[0][1])
        )
        if series_id in tenants
    ]
    if not values:
        return 0
    made = await session.execute(
        pg_insert(ThresholdSuggestion)
        .values(values)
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
    check without it, update the counts that changed, delete the open ones that no longer
    qualify. Dismissed suggestions stay as they are. Writes no audit event: no user acted.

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
        rows = await session.execute(
            select(
                ThresholdSuggestion.id,
                ThresholdSuggestion.series_id,
                ThresholdSuggestion.check_id,
                ThresholdSuggestion.evidence,
            ).where(ThresholdSuggestion.status == "open")
        )
        existing = {
            (series_id, check_id): (id_, evidence) for id_, series_id, check_id, evidence in rows.all()
        }
        dismissed = await _last_dismissals(session)
        wanted = {
            pair: evidence_of(counted, window_days)
            for pair, counted in tallies.items()
            if qualifies(counted, min_signals, dismissed.get(pair))
        }
        # The statements name `status = 'open'` again: a suggestion somebody dismissed since
        # the read is theirs.
        stale = [id_ for pair, (id_, _evidence) in existing.items() if pair not in wanted]
        if stale:
            counts["deleted"] = _rowcount(
                await session.execute(
                    delete(ThresholdSuggestion).where(
                        ThresholdSuggestion.id.in_(stale), ThresholdSuggestion.status == "open"
                    )
                )
            )
        for pair, (id_, evidence) in existing.items():
            if pair in wanted and evidence != wanted[pair]:
                counts["updated"] += _rowcount(
                    await session.execute(
                        update(ThresholdSuggestion)
                        .where(ThresholdSuggestion.id == id_, ThresholdSuggestion.status == "open")
                        .values(evidence=wanted[pair], updated_at=func.now())
                    )
                )
        counts["inserted"] = await _insert(
            session, {pair: evidence for pair, evidence in wanted.items() if pair not in existing}
        )
    if any(counts.values()):
        log.info("suggestions.refreshed", **counts)
    return counts


# Reads and the dismissal


async def list_for_series(
    session: AsyncSession, series_id: uuid.UUID, status: StatusFilter = "open"
) -> list[ThresholdSuggestion]:
    """The series' suggestions, newest first; `status` keeps the open or the dismissed ones."""
    stmt = select(ThresholdSuggestion).where(ThresholdSuggestion.series_id == series_id)
    if status != "all":
        stmt = stmt.where(ThresholdSuggestion.status == status)
    stmt = stmt.order_by(ThresholdSuggestion.created_at.desc(), ThresholdSuggestion.id.desc())
    return list((await session.execute(stmt)).scalars().all())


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


async def dismiss(
    session: AsyncSession, suggestion: ThresholdSuggestion, *, user_id: uuid.UUID | None, note: str | None
) -> ThresholdSuggestion:
    """`open` → `dismissed`, with who, when (the database's clock) and the note. The caller
    holds the row's lock (`get_suggestion(..., lock=True)`).

    Raises:
        NotOpenError: the suggestion is dismissed already.
    """
    if suggestion.status != "open":
        raise NotOpenError
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    suggestion.status = "dismissed"
    suggestion.decided_by = user_id
    suggestion.decided_at = now
    suggestion.decision_note = _note(note)
    suggestion.updated_at = now
    await session.flush()
    log.info("suggestion.dismissed", suggestion_id=str(suggestion.id), check_id=suggestion.check_id)
    return suggestion


# Serialisation


async def user_names(
    session: AsyncSession, suggestions: Sequence[ThresholdSuggestion]
) -> dict[uuid.UUID, str]:
    """Display names of the people who dismissed the suggestions."""
    ids = {s.decided_by for s in suggestions if s.decided_by is not None}
    if not ids:
        return {}
    rows = await session.execute(select(User.id, User.display_name).where(User.id.in_(ids)))
    return {user_id: name for user_id, name in rows.all()}


def to_dict(suggestion: ThresholdSuggestion, names: Mapping[uuid.UUID, str]) -> dict[str, Any]:
    """The API's form of a suggestion."""
    by = suggestion.decided_by
    return {
        "id": str(suggestion.id),
        "series_id": str(suggestion.series_id),
        "check_id": suggestion.check_id,
        "direction": suggestion.direction,
        "status": suggestion.status,
        "evidence": suggestion.evidence,
        "param": suggestion.param,
        "current_value": suggestion.current_value,
        "suggested_value": suggestion.suggested_value,
        "created_at": suggestion.created_at,
        "updated_at": suggestion.updated_at,
        "decided_by": None if by is None else {"id": str(by), "name": names.get(by)},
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
