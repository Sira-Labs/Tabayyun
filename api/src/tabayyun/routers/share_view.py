"""Reading through a share (spec 040, ADR-0020): two doors to the same read-only routes.

- `/api/share/{token}`: the link door, without login. It does not depend on `get_principal`
  (in dev mode that would be the bootstrap owner), opens no other route, and answers every
  refusal of a link with the same `404 share not found`.
- `/api/shared/{share_id}`: the grant door, for the share's user or a member of its team,
  signed in. `GET /api/shared-with-me` lists the caller's grants.

Both doors resolve the share in `authz/shares.py` and hand the routes a `Reader`: the org's
session and the `ShareAccess`. The routes compute their answer from the share's workspace
and stored scope with the services the workspace routes use, and take nothing from the
request except `width_px`, the chart's `from`/`to` (clamped into the scope's window), a
findings list's `cursor` and `limit`, and the id of an issue of a shared report (spec 049).
Nothing here writes, except the link's view count and its audit event on
`GET /api/share/{token}`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip, factory_of, settings_of
from tabayyun.authz import Principal, get_principal, get_session
from tabayyun.authz import shares as access
from tabayyun.db import for_org
from tabayyun.db.models import Report, ReportIssue, Series
from tabayyun.limits import RateLimitedError, limit
from tabayyun.routers.findings import FindingList, FindingOut
from tabayyun.routers.overview import today
from tabayyun.routers.reports import csv_download, pdf_download
from tabayyun.routers.series import (
    ChartOut,
    CorrectedScore,
    LatestScore,
    ProfileOut,
    chart_out,
    profile_out,
    series_out,
    size_or_422,
)
from tabayyun.routers.windows import version_or_422, window_or_422
from tabayyun.services import findings as findings_service
from tabayyun.services import layers, rate_limits, series_chart, share_secrets
from tabayyun.services import overview as overview_service
from tabayyun.services import reports as reports_service
from tabayyun.services import series as series_service
from tabayyun.services import shares as service
from tabayyun.services.admin import audit
from tabayyun.services.timeconv import datetime_to_ns, ns_to_datetime, ns_to_datetime_ceil

NOT_FOUND = "share not found"
PASSWORD_HEADER = "X-Tabayyun-Share-Password"  # noqa: S105  (the header's name, not a password)
# The longest password, percent-encoded: a character is at most four bytes of UTF-8, each
# byte three characters of the header.
PASSWORD_HEADER_MAX = share_secrets.PASSWORD_MAX * 12

# Every request of the link door counts against its client's address first (spec 040).
link_router = APIRouter(
    prefix="/api/share/{token}", tags=["shares"], dependencies=[Depends(limit("share.view", "ip"))]
)
# The grant door and the caller's grants; `create_app` requires a principal for both.
grant_router = APIRouter(prefix="/api", tags=["shares"])


@dataclass(frozen=True)
class Reader:
    """A resolved share and the session of its org, at the moment of the request."""

    session: AsyncSession
    share: access.ShareAccess
    now: datetime

    @property
    def window(self) -> tuple[int, int] | None:
        """The scope's window, resolved now."""
        return self.share.window_at(datetime_to_ns(self.now))


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=NOT_FOUND)


async def _count(request: Request, bucket: str, key: str) -> None:
    """Count one request in `bucket`; 429 over its limit."""
    clock: Callable[[], datetime] = getattr(request.app.state, "clock", rate_limits.utc_now)
    rule = rate_limits.RULES[bucket]
    decision = await rate_limits.hit(factory_of(request), rule, key, clock())
    if not decision.allowed:
        raise RateLimitedError(bucket, decision.retry_after, html=False)


async def _password_gate(request: Request, share_id: uuid.UUID, stored: str, presented: str | None) -> None:
    """The password of a link: 401 `password_required` or `password_wrong`, counted per share
    and address. Every attempt is counted before the password is looked at and the right one
    is taken back, so attempts made at once cannot pass the limit together; over the limit
    it is a 429 whatever was presented, so a limited client cannot keep guessing."""
    limited = settings_of(request).rate_limits
    clock: Callable[[], datetime] = getattr(request.app.state, "clock", rate_limits.utc_now)
    rule = rate_limits.RULES["share.password"]
    key = f"{share_id}:{client_ip(request) or 'unknown'}"
    counted_at = clock()
    if limited:
        reserved = await rate_limits.hit(factory_of(request), rule, key, counted_at)
        if not reserved.allowed:
            raise RateLimitedError(rule.bucket, reserved.retry_after, html=False)
    try:
        await access.check_password(stored, presented)
    except (access.PasswordRequiredError, access.PasswordWrongError) as exc:
        required = isinstance(exc, access.PasswordRequiredError)
        detail = "password_required" if required else "password_wrong"
        raise HTTPException(status_code=401, detail=detail) from exc
    if limited:
        await rate_limits.refund(factory_of(request), rule, key, counted_at)


async def link_reader(
    request: Request,
    token: str,
    password: Annotated[str | None, Header(alias=PASSWORD_HEADER, max_length=PASSWORD_HEADER_MAX)] = None,
) -> AsyncIterator[Reader]:
    """The reader of a link, in this order: the token's shape; its keyed hash looked up
    without a tenant context; the share read in its org's session and checked (live, links
    switched on, resource there), each failure the same 404; then the share's rate limit and
    its password.

    The counters live in their own short transactions, and a password takes a moment to
    check: the org's session is closed while they run, so that a request never holds one
    database connection while it waits for another. The route's own session then checks the
    share again, in the transaction that reads through it.
    """
    settings = settings_of(request)
    now = datetime.now(UTC)
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    try:
        ref = await access.find_link(factory_of(request), secret or None, token)
        in_org = for_org(factory_of(request), ref.org_id)
        async with in_org() as session, session.begin():
            share, password_hash = await access.resolve_link(session, ref, now=now)
    except access.ShareNotFoundError as exc:
        raise _not_found() from exc
    if settings.rate_limits:
        await _count(request, "share.token", str(share.share_id))
    if password_hash is not None:
        await _password_gate(request, share.share_id, password_hash, password)
    async with in_org() as session, session.begin():
        # The limit and the password took time: a link that ran out meanwhile is over.
        now = datetime.now(UTC)
        try:
            share, current_hash = await access.resolve_link(session, ref, now=now)
        except access.ShareNotFoundError as exc:
            raise _not_found() from exc
        if current_hash != password_hash:
            # The password was set or changed while this request waited: what was checked
            # above is not the link's password any more.
            detail = "password_required" if not password else "password_wrong"
            raise HTTPException(status_code=401, detail=detail)
        yield Reader(session=session, share=share, now=now)


async def grant_reader(
    share_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    principal: Annotated[Principal, Depends(get_principal)],
) -> Reader:
    """The reader of a grant: the signed-in caller must be its user or in its team; 404
    otherwise, also for a link's id."""
    now = datetime.now(UTC)
    try:
        share = await access.resolve_grant(session, principal, uuid.UUID(share_id), now=now)
    except (ValueError, access.ShareNotFoundError) as exc:
        raise _not_found() from exc
    return Reader(session=session, share=share, now=now)


LinkReader = Annotated[Reader, Depends(link_reader)]
GrantReader = Annotated[Reader, Depends(grant_reader)]
WidthPx = Annotated[int, Query(ge=100, le=4000)]
PageLimit = Annotated[int, Query(ge=1, le=500)]
Today = Annotated[date, Depends(today)]


# What a reader gets: one implementation for both doors


class WindowOut(BaseModel):
    """`[from_ns, to_ns)`, ns since the epoch."""

    from_ns: int
    to_ns: int


class ShareSummary(BaseModel):
    """What a share shows, for the page that opens it."""

    resource_type: str
    resource_name: str | None
    scope: dict[str, Any]
    role: str
    expires_at: datetime | None
    workspace: str
    # The scope's window at the moment of the request; null when nothing limits.
    window: WindowOut | None


class SharedItem(BaseModel):
    """A grant of the caller in `GET /api/shared-with-me`."""

    id: str
    resource_type: str
    resource_name: str | None
    workspace: str
    scope: dict[str, Any]
    role: str
    expires_at: datetime | None
    via: Literal["user", "team"]
    team: str | None = None


class SharedList(BaseModel):
    items: list[SharedItem]


# What a series' summary says about things other than the series, or in free form.
# The asset type (spec 089) is the workspace's own configuration, like the source.
NOT_SHARED_OF_A_SERIES = frozenset({"source_id", "metadata", "asset_type"})
# What a finding says about people, runs and triage notes rather than about the data.
NOT_SHARED_OF_A_FINDING = {"assignee": None, "status_reason": None, "first_run_id": None, "last_run_id": None}


class SharedSeriesOut(BaseModel):
    """A series as a share shows it: `GET /api/series/{id}` without the id of its source,
    without its free-form metadata and without its asset type, which were not what was
    shared."""

    id: str
    external_id: str
    name: str
    unit: str | None
    kind: str
    latest_score: LatestScore | None
    corrected_score: CorrectedScore | None
    open_findings: int
    last_run_at: datetime | None
    expected_interval_ns: int | None
    physical_min: float | None
    physical_max: float | None
    operational_min: float | None
    operational_max: float | None
    resolution: float | None
    non_negative: bool | None
    asset_path: str | None
    n_runs: int
    created_at: datetime
    updated_at: datetime


class SharedIssueRef(BaseModel):
    """An issue of a shared report in the list: which days it covers and when it was made.
    What made it, who asked for it and what became of its email were not shared."""

    id: str
    window_start: date
    window_end: date
    generated_at: datetime


class SharedReportOut(BaseModel):
    """A report as a share shows it (spec 049): its name, window and filters, and the issues
    it keeps, newest first. Its recipients, its schedule and whether it is switched on are
    the workspace's business and are left out."""

    name: str
    days: int
    asset: str | None
    # The name of the source the report is narrowed to, or null.
    source: str | None
    issues: list[SharedIssueRef]


class SharedIssueOut(SharedIssueRef):
    """An issue of a shared report with its numbers, as they were stored (spec 048)."""

    content: dict[str, Any]


def _window_out(window: tuple[int, int] | None) -> WindowOut | None:
    return None if window is None else WindowOut(from_ns=window[0], to_ns=window[1])


async def _summary(reader: Reader) -> ShareSummary:
    resource_name, workspace = await service.names_of(reader.session, reader.share)
    return ShareSummary(
        resource_type=reader.share.resource_type,
        resource_name=resource_name,
        scope=access.scope_to_json(reader.share.scope),
        role=reader.share.role,
        expires_at=reader.share.expires_at,
        workspace=workspace,
        window=_window_out(reader.window),
    )


def _scope_of(reader: Reader, kind: type[Any]) -> Any:
    """The share's scope when the route is one of its resource type; 404 otherwise."""
    if not isinstance(reader.share.scope, kind):
        raise HTTPException(status_code=404, detail="not found")
    return reader.share.scope


async def _shared_series(reader: Reader) -> tuple[Series, access.SeriesScope]:
    """The series of a series share, read in the share's workspace."""
    scope: access.SeriesScope = _scope_of(reader, access.SeriesScope)
    series = (
        None
        if reader.share.resource_id is None
        else await series_service.get_series(
            reader.session, reader.share.reader_scope, reader.share.resource_id
        )
    )
    if series is None:
        raise _not_found()
    return series, scope


def _layer(scope: access.SeriesScope) -> layers.LayerRef:
    """The layer a series share reads: raw, or the latest corrected layer."""
    return layers.parse_layer(layers.LATEST_NAME if scope.layer == "corrected" else None)


async def _series(reader: Reader) -> SharedSeriesOut:
    series, _ = await _shared_series(reader)
    stats = await series_service.series_stats(reader.session, [series.id])
    whole = series_out(series, stats[series.id])
    return SharedSeriesOut(**whole.model_dump(exclude=set(NOT_SHARED_OF_A_SERIES)))


async def _chart(
    reader: Reader, request: Request, from_: str | None, to: str | None, width_px: int
) -> ChartOut:
    """The chart on the scope's layer. A requested window is clamped into the scope's (422
    `outside_scope` when no part of it is inside); without one, the scope's window where the
    series has data, the latest week of it when that is large."""
    series, scope = await _shared_series(reader)
    ref = _layer(scope)
    requested = window_or_422(from_, to)
    allowed = reader.window
    read_version, _ = await version_or_422(reader.session, series, ref)
    ext = await series_chart.extent(reader.session, series.id)
    held = None if ext is None else access.window_inside((ext.start_ns, ext.end_ns), allowed)
    if requested is not None:
        try:
            window: tuple[int, int] | None = access.clamp_window(requested, allowed)
        except access.OutsideScopeError as exc:
            raise HTTPException(status_code=422, detail="outside_scope") from exc
    elif ext is None or held is None:
        window = None
    elif series_chart.estimate_rows(ext, *held) <= series_chart.DEFAULT_WHOLE_ROWS:
        window = held
    else:
        window = access.trailing(held, series_chart.DEFAULT_RECENT_NS)
    size_or_422(request, ext, window)
    # The extent is named only as far as the scope's window reaches.
    return await chart_out(request, reader.session, series, ref, window, held, read_version, width_px)


async def _profile(reader: Reader, request: Request) -> ProfileOut:
    """The profile on the scope's layer of the trailing 28 days of what the scope's window
    holds of the series."""
    series, scope = await _shared_series(reader)
    ref = _layer(scope)
    read_version, _ = await version_or_422(reader.session, series, ref)
    ext = await series_chart.extent(reader.session, series.id)
    held = None if ext is None else access.window_inside((ext.start_ns, ext.end_ns), reader.window)
    window = None if held is None else access.trailing(held, series_chart.PROFILE_WINDOW_NS)
    size_or_422(request, ext, window)
    return await profile_out(request, reader.session, series, ref, window, read_version)


def _findings_filter(reader: Reader) -> findings_service.FindingFilter:
    """The filter of the share's findings list: of a series share, the series' findings of
    every status; of a findings share, exactly its stored filter. Both are limited to the
    findings whose window overlaps the scope's."""
    window = reader.window
    since = None if window is None else ns_to_datetime(window[0])
    until = None if window is None else ns_to_datetime_ceil(window[1])
    scope = reader.share.scope
    if isinstance(scope, access.SeriesScope):
        if reader.share.resource_id is None:
            raise _not_found()
        return findings_service.FindingFilter(
            series_id=reader.share.resource_id, statuses=None, since=since, until=until
        )
    stored: access.StoredFilter = _scope_of(reader, access.FindingsScope).filter
    return findings_service.FindingFilter(
        series_id=stored.series_id,
        check_id=stored.check_id,
        severities=stored.severities,
        statuses=stored.statuses,
        asset=stored.asset,
        source_id=stored.source,
        since=since,
        until=until,
    )


async def _findings(reader: Reader, cursor: str | None, limit_: int) -> FindingList:
    """One page of the share's findings, newest window first. Who a finding is assigned to, the
    note of its triage and the runs that found it are not part of what was shared and are
    left out."""
    filters = _findings_filter(reader)
    try:
        rows, next_cursor = await findings_service.list_findings(
            reader.session, reader.share.reader_scope, filters=filters, limit=limit_, cursor=cursor
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    context = await findings_service.context_of(reader.session, rows)
    items = [
        FindingOut.model_validate(findings_service.finding_to_dict(row, context) | NOT_SHARED_OF_A_FINDING)
        for row in rows
    ]
    return FindingList(items=items, next_cursor=next_cursor)


async def _overview(reader: Reader, on: date) -> dict[str, Any]:
    scope: access.OverviewScope = _scope_of(reader, access.OverviewScope)
    filters = overview_service.Filters(days=scope.days, asset=scope.asset, source=scope.source)
    return await overview_service.overview(reader.session, reader.share.reader_scope, filters, today=on)


async def _shared_report(reader: Reader) -> Report:
    """The report of a report share, read in the share's workspace; a route of another
    resource type is 404."""
    _scope_of(reader, access.ReportScope)
    report = (
        None
        if reader.share.resource_id is None
        else await reports_service.get_report(
            reader.session, reader.share.reader_scope, reader.share.resource_id
        )
    )
    if report is None:
        raise _not_found()
    return report


def _issue_ref(issue: ReportIssue) -> dict[str, Any]:
    return {
        "id": str(issue.id),
        "window_start": issue.window_start,
        "window_end": issue.window_end,
        "generated_at": issue.created_at,
    }


async def _report(reader: Reader) -> SharedReportOut:
    """The shared report and the issues it keeps at this moment, newest first."""
    report = await _shared_report(reader)
    names = await reports_service.source_names(reader.session, [report])
    issues, _ = await reports_service.list_issues(
        reader.session, report, limit=reports_service.KEEP_ISSUES, cursor=None
    )
    return SharedReportOut(
        name=report.name,
        days=report.days,
        asset=report.asset,
        source=None if report.source_id is None else names.get(report.source_id),
        issues=[SharedIssueRef(**_issue_ref(issue)) for issue in issues],
    )


async def _report_issue(reader: Reader, issue_id: str) -> ReportIssue:
    """An issue of the shared report with its content. An id that is none, an unknown one
    and an issue of another report are the door's 404: the id is all a reader may name."""
    report = await _shared_report(reader)
    try:
        parsed = uuid.UUID(issue_id)
    except ValueError as exc:
        raise _not_found() from exc
    issue = await reports_service.get_issue(reader.session, report, parsed)
    if issue is None:
        raise _not_found()
    return issue


async def _issue(reader: Reader, issue_id: str) -> SharedIssueOut:
    issue = await _report_issue(reader, issue_id)
    return SharedIssueOut(**_issue_ref(issue), content=issue.content)


# The link door


@link_router.get("", response_model=ShareSummary)
async def view_link(reader: LinkReader, request: Request) -> ShareSummary:
    """What the link shows. This call is the view: it adds one to the link's count and writes
    the audit event `share.viewed`; the link's other routes write nothing."""
    summary = await _summary(reader)
    viewer = audit.Nobody(
        org_id=reader.share.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    await service.record_view(reader.session, reader.share, viewer, now=reader.now)
    return summary


@link_router.get("/series", response_model=SharedSeriesOut)
async def link_series(reader: LinkReader) -> SharedSeriesOut:
    """The shared series: its summary without its source and free-form metadata."""
    return await _series(reader)


@link_router.get("/chart", response_model=ChartOut, response_model_exclude_unset=True)
async def link_chart(
    reader: LinkReader,
    request: Request,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    width_px: WidthPx = 1200,
) -> ChartOut:
    """The shared series' chart on the scope's layer, inside the scope's window."""
    return await _chart(reader, request, from_, to, width_px)


@link_router.get("/profile", response_model=ProfileOut, response_model_exclude_unset=True)
async def link_profile(reader: LinkReader, request: Request) -> ProfileOut:
    """The shared series' profile on the scope's layer, inside the scope's window."""
    return await _profile(reader, request)


@link_router.get("/findings", response_model=FindingList)
async def link_findings(reader: LinkReader, cursor: str | None = None, limit: PageLimit = 50) -> FindingList:
    """The findings the share shows; no filter parameter is read."""
    return await _findings(reader, cursor, limit)


@link_router.get("/overview")
async def link_overview(reader: LinkReader, on: Today) -> dict[str, Any]:
    """The workspace overview with the share's parameters."""
    return await _overview(reader, on)


@link_router.get("/report", response_model=SharedReportOut)
async def link_report(reader: LinkReader) -> SharedReportOut:
    """The shared report and its issues, newest first."""
    return await _report(reader)


@link_router.get("/report/issues/{issue_id}", response_model=SharedIssueOut)
async def link_report_issue(reader: LinkReader, issue_id: str) -> SharedIssueOut:
    """One issue of the shared report with its numbers."""
    return await _issue(reader, issue_id)


@link_router.get("/report/issues/{issue_id}/series.csv")
async def link_report_csv(reader: LinkReader, issue_id: str) -> Response:
    """The issue's series as CSV: the file of the reports API."""
    return csv_download(await _report_issue(reader, issue_id))


@link_router.get("/report/issues/{issue_id}/report.pdf")
async def link_report_pdf(reader: LinkReader, issue_id: str) -> Response:
    """The issue's summary as PDF: the file of the reports API."""
    return pdf_download(await _report_issue(reader, issue_id))


# The grant door


@grant_router.get("/shared-with-me", response_model=SharedList, response_model_exclude_none=True)
async def shared_with_me(
    session: Annotated[AsyncSession, Depends(get_session)],
    principal: Annotated[Principal, Depends(get_principal)],
) -> SharedList:
    """The caller's live grants, directly or through a team, newest first. It lists what the
    grant door opens; it is not a way into a workspace."""
    found = await service.shared_with(session, principal, now=datetime.now(UTC))
    return SharedList(
        items=[
            SharedItem(
                id=str(item.share.id),
                resource_type=item.share.resource_type,
                resource_name=item.resource_name,
                workspace=item.workspace,
                scope=item.share.scope,
                role=item.share.role,
                expires_at=item.share.expires_at,
                via=item.via,
                team=item.team,
            )
            for item in found
        ]
    )


@grant_router.get("/shared/{share_id}", response_model=ShareSummary)
async def view_grant(reader: GrantReader) -> ShareSummary:
    """What the grant shows."""
    return await _summary(reader)


@grant_router.get("/shared/{share_id}/series", response_model=SharedSeriesOut)
async def grant_series(reader: GrantReader) -> SharedSeriesOut:
    """The shared series: its summary without its source and free-form metadata."""
    return await _series(reader)


@grant_router.get("/shared/{share_id}/chart", response_model=ChartOut, response_model_exclude_unset=True)
async def grant_chart(
    reader: GrantReader,
    request: Request,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    width_px: WidthPx = 1200,
) -> ChartOut:
    """The shared series' chart on the scope's layer, inside the scope's window."""
    return await _chart(reader, request, from_, to, width_px)


@grant_router.get("/shared/{share_id}/profile", response_model=ProfileOut, response_model_exclude_unset=True)
async def grant_profile(reader: GrantReader, request: Request) -> ProfileOut:
    """The shared series' profile on the scope's layer, inside the scope's window."""
    return await _profile(reader, request)


@grant_router.get("/shared/{share_id}/findings", response_model=FindingList)
async def grant_findings(
    reader: GrantReader, cursor: str | None = None, limit: PageLimit = 50
) -> FindingList:
    """The findings the share shows; no filter parameter is read."""
    return await _findings(reader, cursor, limit)


@grant_router.get("/shared/{share_id}/overview")
async def grant_overview(reader: GrantReader, on: Today) -> dict[str, Any]:
    """The workspace overview with the share's parameters."""
    return await _overview(reader, on)


@grant_router.get("/shared/{share_id}/report", response_model=SharedReportOut)
async def grant_report(reader: GrantReader) -> SharedReportOut:
    """The shared report and its issues, newest first."""
    return await _report(reader)


@grant_router.get("/shared/{share_id}/report/issues/{issue_id}", response_model=SharedIssueOut)
async def grant_report_issue(reader: GrantReader, issue_id: str) -> SharedIssueOut:
    """One issue of the shared report with its numbers."""
    return await _issue(reader, issue_id)


@grant_router.get("/shared/{share_id}/report/issues/{issue_id}/series.csv")
async def grant_report_csv(reader: GrantReader, issue_id: str) -> Response:
    """The issue's series as CSV: the file of the reports API."""
    return csv_download(await _report_issue(reader, issue_id))


@grant_router.get("/shared/{share_id}/report/issues/{issue_id}/report.pdf")
async def grant_report_pdf(reader: GrantReader, issue_id: str) -> Response:
    """The issue's summary as PDF: the file of the reports API."""
    return pdf_download(await _report_issue(reader, issue_id))
