"""Quality reports (spec 048): the overview of the last full days of a workspace, made on
request or on a schedule, stored as an issue that does not change, and emailed as PDF and CSV.

A report's issue is a copy of the numbers at the time it was made (`content`); the PDF
(`report_pdf`) and the CSV (`report_csv`) are drawn from that copy on request (ADR-0026).
The scheduler claims due reports across orgs through `tabayyun_claim_due_reports`, then
queues one `generate_report` job per report in its org's tenant context.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from tabayyun.alerts.rules import clean_recipients
from tabayyun.authz.scope import Scope
from tabayyun.db import for_org
from tabayyun.db.models import (
    REPORT_ASSET_MAX,
    REPORT_MAIL_ERROR_MAX,
    REPORT_NAME_MAX,
    REPORT_WINDOWS,
    Finding,
    Report,
    ReportIssue,
    Series,
    Source,
    Workspace,
)
from tabayyun.jobs.names import GENERATE_REPORT_TASK, MAIL_QUEUE, MAINTENANCE_QUEUE, SEND_REPORT_TASK
from tabayyun.mail import MailError, ReportMail, SmtpConfig, report_message, send
from tabayyun.services import overview as overview_service
from tabayyun.services import report_csv, report_pdf, suites
from tabayyun.services.admin import audit
from tabayyun.services.pagination import decode_keyset, encode_keyset
from tabayyun.services.runs import DEFER_JOB_SQL
from tabayyun.services.series import UNRESOLVED_STATUSES

log = structlog.get_logger()

CONTENT_VERSION = 1
MAX_ROWS = 5000
KEEP_ISSUES = 30
# A report covers whole days, so its schedule fires at most once a day.
MIN_INTERVAL = timedelta(days=1)
# A larger CSV is left out of the email (the PDF still goes); it stays a download.
MAX_CSV_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAIL_ATTEMPTS = 3
MAIL_OFF = "email is not configured on this server"
NO_RECIPIENTS = "the report has no recipients"
CLAIM_DUE_SQL = text("SELECT report_id, org_id, workspace_id FROM tabayyun_claim_due_reports(:now)")
_NOT_SLUG = re.compile(r"[^a-z0-9]+")


class ReportError(ValueError):
    """A report that is wrong in itself: one entry per field, for a 422."""

    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("; ".join(f"{e['field']}: {e['message']}" for e in errors))
        self.errors = errors


class ReportNameTakenError(Exception):
    """Another report of the workspace has the name, whatever the case of its letters (409)."""


@dataclass
class ReportData:
    """The fields of a report as a request gives them (already merged with the stored report
    on a change). `source_id` is the id as text, or None."""

    name: str
    days: int
    asset: str | None = None
    source_id: str | None = None
    schedule: str | None = None
    recipients: list[str] = field(default_factory=list)
    enabled: bool = True


@dataclass(frozen=True)
class Clean:
    """A validated report, as it is stored."""

    name: str
    days: int
    asset: str | None
    source_id: uuid.UUID | None
    schedule: str | None
    recipients: list[str]
    enabled: bool


def _one_line(value: str) -> bool:
    """Whether the text has no control character: no line break, no NUL (which the database
    cannot store) and nothing else invisible. A name becomes an email subject."""
    return value.isprintable()


def validate_schedule(schedule: str | None) -> str | None:
    """A five-field cron expression in UTC that fires at most once a day, or None.

    Raises:
        suites.SuiteError: with the field `schedule` and what is wrong.
    """
    return suites.validate_schedule(
        schedule, min_interval=MIN_INTERVAL, too_often="must not fire more than once a day"
    )


def validate(data: ReportData) -> Clean:
    """The report in its stored form; whether its source exists is the caller's to check.

    Raises:
        ReportError: with one entry per wrong field.
    """
    errors: list[dict[str, str]] = []

    def problem(where: str, message: str) -> None:
        errors.append({"field": where, "message": message})

    name = data.name.strip() if isinstance(data.name, str) else ""
    if not 1 <= len(name) <= REPORT_NAME_MAX:
        problem("name", f"must have 1 to {REPORT_NAME_MAX} characters")
    elif not _one_line(name):
        problem("name", "must be one line without control characters")
    if isinstance(data.days, bool) or data.days not in REPORT_WINDOWS:
        problem("days", f"must be one of {', '.join(map(str, REPORT_WINDOWS))}")
    asset = (data.asset or "").strip() or None if isinstance(data.asset, str | None) else ""
    if asset is not None and not 1 <= len(asset) <= REPORT_ASSET_MAX:
        problem("asset", f"must be text of at most {REPORT_ASSET_MAX} characters")
    elif asset is not None and not _one_line(asset):
        problem("asset", "must be one line without control characters")
    source_id: uuid.UUID | None = None
    if data.source_id is not None:
        try:
            source_id = uuid.UUID(str(data.source_id))
        except ValueError:
            problem("source_id", "unknown source")
    schedule: str | None = None
    try:
        schedule = validate_schedule(data.schedule)
    except suites.SuiteError as exc:
        problem("schedule", exc.message)
    recipients = clean_recipients(data.recipients, problem, at_least=0)
    if errors:
        raise ReportError(errors)
    return Clean(
        name=name,
        days=data.days,
        asset=asset,
        source_id=source_id,
        schedule=schedule,
        recipients=recipients,
        enabled=bool(data.enabled),
    )


def window_of(days: int, now: datetime) -> tuple[date, date]:
    """The first and last day of the `days` full UTC days that end yesterday: a report made
    on Monday morning covers no part of Monday."""
    yesterday = now.astimezone(UTC).date() - timedelta(days=1)
    return overview_service.window_of(days, yesterday)


def file_name(name: str, window_end: date | str) -> str:
    """The name of an issue's files without the extension: the report's name reduced to
    `[a-z0-9-]`, then the window's last day. `Plant A, weekly` → `plant-a-weekly-2026-12-13`."""
    slug = _NOT_SLUG.sub("-", name.lower()).strip("-") or "report"
    return f"{slug}-{window_end}"


# Storing reports


async def _source_or_error(session: AsyncSession, scope: Scope, source_id: uuid.UUID | None) -> None:
    """A source of another workspace is unknown, as one that does not exist."""
    if source_id is None:
        return
    found = await session.execute(
        select(Source.id).where(Source.id == source_id, Source.workspace_id == scope.workspace_id)
    )
    if found.first() is None:
        raise ReportError([{"field": "source_id", "message": "unknown source"}])


async def _name_taken(session: AsyncSession, scope: Scope, name: str, *, but: uuid.UUID | None) -> bool:
    stmt = select(Report.id).where(
        Report.workspace_id == scope.workspace_id, func.lower(Report.name) == func.lower(name)
    )
    if but is not None:
        stmt = stmt.where(Report.id != but)
    return (await session.execute(stmt)).first() is not None


async def _flush_or_taken(session: AsyncSession) -> None:
    """Flush; a unique violation on the name (a concurrent write) becomes a 409."""
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError as exc:
        if "uq_reports_workspace_id_lower_name" in str(exc.orig):
            raise ReportNameTakenError from exc
        raise


def _apply(report: Report, clean: Clean) -> None:
    report.name, report.days, report.asset = clean.name, clean.days, clean.asset
    report.source_id, report.schedule = clean.source_id, clean.schedule
    report.recipients, report.enabled = clean.recipients, clean.enabled


async def create_report(
    session: AsyncSession, scope: Scope, user_id: uuid.UUID, data: ReportData, *, now: datetime
) -> Report:
    """Validate and store a new report in the caller's transaction.

    Raises:
        ReportError (422), ReportNameTakenError (409).
    """
    clean = validate(data)
    await _source_or_error(session, scope, clean.source_id)
    if await _name_taken(session, scope, clean.name, but=None):
        raise ReportNameTakenError
    report = Report(
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        created_by=user_id,
        created_at=now,
        updated_at=now,
        next_run_at=suites.next_run(clean.schedule, clean.enabled, now),
    )
    _apply(report, clean)
    session.add(report)
    await _flush_or_taken(session)
    log.info("report.created", report_id=str(report.id), schedule=report.schedule)
    return report


def data_of(report: Report) -> ReportData:
    """The stored report as request data, to merge a change into."""
    return ReportData(
        name=report.name,
        days=report.days,
        asset=report.asset,
        source_id=None if report.source_id is None else str(report.source_id),
        schedule=report.schedule,
        recipients=list(report.recipients),
        enabled=report.enabled,
    )


async def change_report(
    session: AsyncSession, scope: Scope, report: Report, data: ReportData, *, now: datetime
) -> None:
    """Validate the whole report and store it; the next firing is set anew when the schedule
    or the switch changed.

    Raises:
        ReportError (422), ReportNameTakenError (409).
    """
    clean = validate(data)
    if clean.source_id != report.source_id:
        await _source_or_error(session, scope, clean.source_id)
    if await _name_taken(session, scope, clean.name, but=report.id):
        raise ReportNameTakenError
    rescheduled = (clean.schedule, clean.enabled) != (report.schedule, report.enabled)
    _apply(report, clean)
    if rescheduled:
        report.next_run_at = suites.next_run(report.schedule, report.enabled, now)
    report.updated_at = now
    await _flush_or_taken(session)


async def get_report(
    session: AsyncSession, scope: Scope, report_id: uuid.UUID, *, lock: bool = False
) -> Report | None:
    """The workspace's report, or None; with `lock` under a row lock: the transactions that
    delete the report (a share of it made at the same moment waits, spec 049) and that make
    an issue of it (pruning the oldest is only safe when two issues cannot both prune the
    same row) hold it."""
    stmt = select(Report).where(Report.id == report_id, Report.workspace_id == scope.workspace_id)
    if lock:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_reports(
    session: AsyncSession, scope: Scope, *, limit: int, cursor: str | None
) -> tuple[list[Report], str | None]:
    """Reports newest first; keyset pagination. Raises ValueError on a cursor that is none."""
    stmt = select(Report).where(Report.workspace_id == scope.workspace_id)
    if cursor is not None:
        ts, last_id = decode_keyset(cursor)
        stmt = stmt.where((Report.created_at < ts) | ((Report.created_at == ts) & (Report.id < last_id)))
    stmt = stmt.order_by(Report.created_at.desc(), Report.id.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    next_cursor = encode_keyset(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def newest_issues(
    session: AsyncSession, report_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, ReportIssue]:
    """Each report's newest issue, without its content."""
    if not report_ids:
        return {}
    stmt = (
        select(ReportIssue)
        .where(ReportIssue.report_id.in_(report_ids))
        .ext(distinct_on(ReportIssue.report_id))
        .order_by(ReportIssue.report_id, ReportIssue.created_at.desc(), ReportIssue.id.desc())
    )
    return {issue.report_id: issue for issue in (await session.execute(stmt)).scalars()}


async def source_names(session: AsyncSession, reports: Sequence[Report]) -> dict[uuid.UUID, str]:
    """The names of the sources the reports name."""
    ids = {r.source_id for r in reports if r.source_id is not None}
    if not ids:
        return {}
    rows = await session.execute(select(Source.id, Source.name).where(Source.id.in_(ids)))
    return {source_id: name for source_id, name in rows}


async def list_issues(
    session: AsyncSession, report: Report, *, limit: int, cursor: str | None
) -> tuple[list[ReportIssue], str | None]:
    """The report's issues newest first, without their content; keyset pagination."""
    stmt = select(ReportIssue).where(ReportIssue.report_id == report.id)
    if cursor is not None:
        ts, last_id = decode_keyset(cursor)
        stmt = stmt.where(
            (ReportIssue.created_at < ts) | ((ReportIssue.created_at == ts) & (ReportIssue.id < last_id))
        )
    stmt = stmt.order_by(ReportIssue.created_at.desc(), ReportIssue.id.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    next_cursor = encode_keyset(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return rows[:limit], next_cursor


async def get_issue(session: AsyncSession, report: Report, issue_id: uuid.UUID) -> ReportIssue | None:
    """One issue of the report with its content, or None."""
    stmt = (
        select(ReportIssue)
        .where(ReportIssue.id == issue_id, ReportIssue.report_id == report.id)
        .options(undefer(ReportIssue.content))
    )
    return (await session.execute(stmt)).scalar_one_or_none()


def report_to_dict(report: Report, source_name: str | None, newest: ReportIssue | None) -> dict[str, Any]:
    """A report as the API returns it, with its newest issue (without content)."""
    return {
        "id": str(report.id),
        "name": report.name,
        "days": report.days,
        "asset": report.asset,
        "source_id": None if report.source_id is None else str(report.source_id),
        "source_name": source_name,
        "schedule": report.schedule,
        "recipients": list(report.recipients),
        "enabled": report.enabled,
        "next_run_at": report.next_run_at,
        "created_at": report.created_at,
        "updated_at": report.updated_at,
        "last_issue": None if newest is None else issue_to_dict(newest),
    }


def issue_to_dict(issue: ReportIssue, *, content: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """An issue as the API returns it; with `content` only where it is asked for."""
    out: dict[str, Any] = {
        "id": str(issue.id),
        "report_id": str(issue.report_id),
        "trigger": issue.trigger,
        "window_start": issue.window_start.isoformat(),
        "window_end": issue.window_end.isoformat(),
        "mail_status": issue.mail_status,
        "mail_error": issue.mail_error,
        "mail_sent_at": issue.mail_sent_at,
        "created_at": issue.created_at,
    }
    if content is not None:
        out["content"] = content
    return out


def audit_details(report: Report) -> dict[str, Any]:
    """What the audit log keeps of a report."""
    return {
        "name": report.name,
        "days": report.days,
        "asset": report.asset,
        "source_id": None if report.source_id is None else str(report.source_id),
        "schedule": report.schedule,
        "recipients": list(report.recipients),
        "enabled": report.enabled,
    }


# Making an issue


def _json_ready(value: Any) -> Any:
    """`value` as JSON stores it: times as ISO text in UTC with a `Z`, as the API answers them."""
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date | uuid.UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {k: _json_ready(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_json_ready(v) for v in value]
    return value


def rank_rows(latest: Sequence[overview_service.Latest]) -> list[overview_service.Latest]:
    """The scored series, lowest overall score first (the series id decides a tie), cut to
    `MAX_ROWS`."""

    def key(row: overview_service.Latest) -> tuple[float, str]:
        return row.values.get(overview_service.OVERALL) or 0.0, str(row.series_id)

    return sorted(latest, key=key)[:MAX_ROWS]


async def _finding_counts(
    session: AsyncSession, scope: Scope, filters: overview_service.Filters, start: date, end: date
) -> tuple[dict[uuid.UUID, int], dict[uuid.UUID, int]]:
    """Per series of the filter: its unresolved findings now, and those first stored in the
    window."""
    conditions = overview_service.series_filter(scope, filters)

    def per_series(*where: Any) -> Any:
        return (
            select(Finding.series_id, func.count())
            .join(Series, Series.id == Finding.series_id)
            .where(Finding.workspace_id == scope.workspace_id, *conditions, *where)
            .group_by(Finding.series_id)
        )

    first = datetime(start.year, start.month, start.day, tzinfo=UTC)
    after = first + timedelta(days=(end - start).days + 1)
    unresolved = per_series(Finding.status.in_(UNRESOLVED_STATUSES))
    new = per_series(Finding.created_at >= first, Finding.created_at < after)
    return (
        {sid: int(n) for sid, n in await session.execute(unresolved)},
        {sid: int(n) for sid, n in await session.execute(new)},
    )


async def _series_rows(
    session: AsyncSession,
    scope: Scope,
    filters: overview_service.Filters,
    latest: Sequence[overview_service.Latest],
    start: date,
    end: date,
) -> dict[str, Any]:
    """`series` of a content: each scored series' newest day in the window, from `latest`."""
    listed = rank_rows(latest)
    described = {
        sid: (name, asset, unit, source)
        for sid, name, asset, unit, source in await session.execute(
            select(Series.id, Series.name, Series.asset_path, Series.unit, Source.name)
            .join(Source, Source.id == Series.source_id)
            .where(*overview_service.series_filter(scope, filters))
        )
    }
    unresolved, new = await _finding_counts(session, scope, filters, start, end)
    rows = []
    for row in listed:
        name, asset, unit, source = described.get(row.series_id, ("", None, None, None))
        rows.append(
            {
                "series_id": str(row.series_id),
                "name": name,
                "asset_path": asset,
                "unit": unit,
                "source": source,
                **{metric: row.values.get(metric) for metric in overview_service.METRICS},
                "open_findings": unresolved.get(row.series_id, 0),
                "new_findings": new.get(row.series_id, 0),
            }
        )
    return {"total": len(latest), "listed": len(rows), "rows": rows}


async def build_content(session: AsyncSession, report: Report, *, now: datetime) -> dict[str, Any]:
    """What an issue of the report made at `now` holds: the overview of the window that ends
    yesterday and one row per scored series."""
    scope = Scope(org_id=report.org_id, workspace_id=report.workspace_id)
    start, end = window_of(report.days, now)
    filters = overview_service.Filters(days=report.days, asset=report.asset, source=report.source_id)
    source = None
    if report.source_id is not None:
        name = await session.scalar(select(Source.name).where(Source.id == report.source_id))
        source = {"id": str(report.source_id), "name": name}
    workspace = await session.scalar(select(Workspace.name).where(Workspace.id == report.workspace_id))
    # Read once and used for both parts: a rescoring that commits while the issue is made
    # must not leave the summary and the series rows telling different scores.
    latest = await overview_service.latest_scores(session, scope, filters, start, end)
    return {
        "version": CONTENT_VERSION,
        "report": {"name": report.name, "days": report.days, "asset": report.asset, "source": source},
        "workspace": workspace,
        "generated_at": _json_ready(now.replace(microsecond=0)),
        "overview": _json_ready(
            await overview_service.overview(session, scope, filters, today=end, latest=latest)
        ),
        "series": await _series_rows(session, scope, filters, latest, start, end),
    }


async def _prune(session: AsyncSession, report_id: uuid.UUID) -> None:
    """Keep the report's newest `KEEP_ISSUES` issues."""
    old = (
        select(ReportIssue.id)
        .where(ReportIssue.report_id == report_id)
        .order_by(ReportIssue.created_at.desc(), ReportIssue.id.desc())
        .offset(KEEP_ISSUES)
    )
    await session.execute(delete(ReportIssue).where(ReportIssue.id.in_(old)))


async def defer_mail(session: AsyncSession, issue: ReportIssue) -> None:
    """Queue the issue's email in the caller's transaction."""
    args = {"issue_id": str(issue.id), "org_id": str(issue.org_id)}
    await session.execute(
        DEFER_JOB_SQL, {"queue": MAIL_QUEUE, "task": SEND_REPORT_TASK, "args": json.dumps(args)}
    )


async def create_issue(
    session: AsyncSession,
    report: Report,
    *,
    trigger: str,
    now: datetime,
    queue_mail: bool,
    defer: bool = True,
    created_by: uuid.UUID | None = None,
) -> ReportIssue:
    """Make an issue of the report now and store it in the caller's transaction; issues
    beyond the newest `KEEP_ISSUES` are deleted. With `queue_mail` its email is `queued`, and
    with `defer` the job that sends it is added to the transaction (a caller that sends in
    its own process passes False)."""
    content = await build_content(session, report, now=now)
    start, end = window_of(report.days, now)
    issue = ReportIssue(
        id=uuid.uuid4(),
        org_id=report.org_id,
        workspace_id=report.workspace_id,
        report_id=report.id,
        trigger=trigger,
        window_start=start,
        window_end=end,
        content=content,
        mail_status="queued" if queue_mail else "none",
        created_by=created_by,
        created_at=now,
    )
    session.add(issue)
    await session.flush()
    await _prune(session, report.id)
    if queue_mail and defer:
        await defer_mail(session, issue)
    log.info(
        "report.issue_created",
        report_id=str(report.id),
        issue_id=str(issue.id),
        trigger=trigger,
        n_series=content["series"]["total"],
        mail=issue.mail_status,
    )
    return issue


# The schedule


async def claim_due_reports(
    factory: async_sessionmaker[AsyncSession], now: datetime
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Reports whose schedule is due, with a ten-minute lease: (report, org)."""
    async with factory() as session, session.begin():
        rows = await session.execute(CLAIM_DUE_SQL, {"now": now})
        return [(r.report_id, r.org_id) for r in rows]


async def queue_report(
    factory: async_sessionmaker[AsyncSession], report_id: uuid.UUID, now: datetime
) -> bool:
    """Set a claimed report's next firing (the first after `now`, so downtime gives one issue
    and not one per missed firing) and queue its `generate_report` job, in one transaction.
    `factory` must be in the report's org. False when the report changed since the claim and
    has no schedule any more."""
    async with factory() as session, session.begin():
        report = await session.get(Report, report_id, with_for_update=True)
        if report is None:
            return False
        report.next_run_at = suites.next_run(report.schedule, report.enabled, now)
        if report.next_run_at is None:
            return False
        args = {"report_id": str(report.id), "org_id": str(report.org_id)}
        await session.execute(
            DEFER_JOB_SQL,
            {"queue": MAINTENANCE_QUEUE, "task": GENERATE_REPORT_TASK, "args": json.dumps(args)},
        )
    return True


async def fire_due_reports(factory: async_sessionmaker[AsyncSession], now: datetime) -> list[uuid.UUID]:
    """One scheduler tick: a `generate_report` job for every due report. Returns the reports."""
    queued = []
    for report_id, org_id in await claim_due_reports(factory, now):
        if await queue_report(for_org(factory, org_id), report_id, now):
            queued.append(report_id)
    return queued


async def generate_scheduled(
    factory: async_sessionmaker[AsyncSession], report_id: uuid.UUID, now: datetime
) -> uuid.UUID | None:
    """The `generate_report` job: store the schedule's issue of the report and, when it has
    recipients, queue its email. `factory` must be in the report's org.

    Safe to run twice: the report's row is locked while the issue is made, and the schedule
    makes one issue per window, so a second run for the same window finds the first one and
    stores nothing. (No queue lock is used for this: a job left "doing" by a dead worker
    would hold such a lock and stop the report's later firings.)
    Returns the new issue's id, or None when none was made: the report is gone or was
    switched off since it was claimed, or the window has its issue.
    """
    async with factory() as session, session.begin():
        report = await session.get(Report, report_id, with_for_update=True)
        if report is None or not report.enabled or report.schedule is None:
            return None
        _, end = window_of(report.days, now)
        made = await session.execute(
            select(ReportIssue.id)
            .where(
                ReportIssue.report_id == report.id,
                ReportIssue.trigger == "schedule",
                ReportIssue.window_end == end,
            )
            .limit(1)
        )
        if made.first() is not None:
            log.info("report.already_made", report_id=str(report.id), window_end=end.isoformat())
            return None
        issue = await create_issue(
            session, report, trigger="schedule", now=now, queue_mail=bool(report.recipients)
        )
        await audit.record(
            session,
            audit.Nobody(org_id=report.org_id),
            "report.issue_created",
            "report",
            report.id,
            workspace_id=report.workspace_id,
            details={
                "issue_id": str(issue.id),
                "trigger": "schedule",
                "mail_queued": issue.mail_status == "queued",
            },
        )
        return issue.id


# The email


def _headline(content: Mapping[str, Any]) -> dict[str, Any]:
    """The numbers the email's text tells."""
    overview = content.get("overview") or {}
    tiles = overview.get("tiles") or [{}]
    findings = overview.get("findings") or {}
    severities = list((findings.get("open") or {}).keys())
    return {
        "mean": tiles[0].get("mean"),
        "lowest": tiles[0].get("min"),
        "scored": (overview.get("series") or {}).get("scored", 0),
        "unresolved": dict(findings.get("open") or {}),
        "new": sum(int(day.get(s) or 0) for day in findings.get("days") or [] for s in severities),
    }


def mail_of(
    issue: ReportIssue, content: Mapping[str, Any], recipients: Sequence[str], public_url: str | None
) -> ReportMail:
    """The issue's email: the headline numbers, the PDF and, unless it is over
    `MAX_CSV_ATTACHMENT_BYTES`, the CSV."""
    report = content.get("report") or {}
    name = str(report.get("name") or "Quality report")
    csv_bytes = report_csv.render(content).encode()
    link = None
    if public_url:
        link = f"{public_url.rstrip('/')}/reports/{issue.report_id}/issues/{issue.id}"
    return ReportMail(
        to=list(recipients),
        report_name=name,
        workspace=str(content.get("workspace") or ""),
        window_start=issue.window_start.isoformat(),
        window_end=issue.window_end.isoformat(),
        headline=_headline(content),
        link=link,
        file_name=file_name(name, issue.window_end),
        pdf=report_pdf.render(content),
        csv=csv_bytes if len(csv_bytes) <= MAX_CSV_ATTACHMENT_BYTES else None,
    )


async def _finish_mail(
    factory: async_sessionmaker[AsyncSession],
    issue_id: uuid.UUID,
    status: str,
    error: str | None,
    sent_at: datetime | None = None,
) -> None:
    """Record what became of a queued email; an issue that is no longer `queued` is left."""
    async with factory() as session, session.begin():
        await session.execute(
            update(ReportIssue)
            .where(ReportIssue.id == issue_id, ReportIssue.mail_status == "queued")
            .values(
                mail_status=status,
                mail_error=None if error is None else error[:REPORT_MAIL_ERROR_MAX],
                mail_sent_at=sent_at,
            )
        )


async def deliver(
    factory: async_sessionmaker[AsyncSession],
    config: SmtpConfig | None,
    issue_id: uuid.UUID,
    *,
    public_url: str | None,
    final_attempt: bool,
) -> str | None:
    """The `send_report_email` job: send a queued issue to its report's recipients and record
    `sent`, `skipped` (mail is off, or the report has no recipients any more) or `failed`.
    `factory` must be in the issue's org. Returns the status, None when there was nothing to
    do: the issue is gone or its email is not `queued` (a job run again after it was sent).

    A refusal before the last attempt raises MailError so the queue retries; the last one is
    recorded as `failed` with the server's reply and not raised.
    """
    async with factory() as session, session.begin():
        row = (
            await session.execute(
                select(ReportIssue, Report.recipients)
                .join(Report, Report.id == ReportIssue.report_id)
                .where(ReportIssue.id == issue_id)
                .options(undefer(ReportIssue.content))
            )
        ).one_or_none()
        if row is None or row[0].mail_status != "queued":
            return None
        issue, recipients = row
        session.expunge(issue)
    if config is None or not recipients:
        reason = MAIL_OFF if config is None else NO_RECIPIENTS
        log.warning("report.mail_skipped", issue_id=str(issue_id), reason=reason)
        await _finish_mail(factory, issue_id, "skipped", reason)
        return "skipped"
    message = report_message(mail_of(issue, issue.content, recipients, public_url), config.sender)
    try:
        await send(config, message)
    except MailError as exc:
        if not final_attempt:
            log.warning("report.mail_retry", issue_id=str(issue_id), error=str(exc))
            raise
        log.error("report.mail_failed", issue_id=str(issue_id), error=str(exc))
        await _finish_mail(factory, issue_id, "failed", str(exc))
        return "failed"
    await _finish_mail(factory, issue_id, "sent", None, datetime.now(UTC))
    log.info("report.mail_sent", issue_id=str(issue_id), recipients=len(recipients))
    return "sent"
