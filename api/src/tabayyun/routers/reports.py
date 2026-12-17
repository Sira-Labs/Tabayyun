"""Quality report endpoints (spec 048): reports, their issues, and an issue as PDF and CSV.
Deleting a report ends its shares (spec 049); reading one through a share is
`routers/share_view.py`, which hands out the same two files.

Reading needs any role in the workspace; changing a report or making an issue needs its
admin role, as alert rules do, because a report sends the workspace's numbers to addresses
outside it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip
from tabayyun.authz import ManageScope, Principal, ReadScope, Scope, get_principal, get_session
from tabayyun.db import for_org
from tabayyun.db.models import Report, ReportIssue
from tabayyun.mail import SmtpConfig
from tabayyun.services import report_csv, report_pdf, reports
from tabayyun.services import shares as shares_service
from tabayyun.services.admin import audit

router = APIRouter(prefix="/api/reports", tags=["reports"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]
FIELDS = ("name", "days", "asset", "source_id", "schedule", "recipients", "enabled")
# These fields have no "none": a null in a change is refused instead of meaning "unchanged".
NOT_NULL = ("name", "days", "recipients", "enabled")


class ReportCreate(BaseModel):
    """Body of `POST /api/reports`."""

    model_config = ConfigDict(extra="forbid")

    name: str
    days: int
    asset: str | None = None
    source_id: str | None = None
    schedule: str | None = None
    recipients: list[str] = []
    enabled: bool = True


class ReportPatch(BaseModel):
    """Body of `PATCH /api/reports/{id}`: any of the fields; a null `asset`, `source_id` or
    `schedule` removes it."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    days: int | None = None
    asset: str | None = None
    source_id: str | None = None
    schedule: str | None = None
    recipients: list[str] | None = None
    enabled: bool | None = None


class IssueCreate(BaseModel):
    """Body of `POST /api/reports/{id}/issues`."""

    model_config = ConfigDict(extra="forbid")

    send: bool = False


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _refused(exc: reports.ReportError) -> HTTPException:
    return HTTPException(status_code=422, detail=exc.errors)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="not found")


async def _report(session: AsyncSession, scope: Scope, report_id: str, *, lock: bool = False) -> Report:
    """The workspace's report, or 404 (also for a malformed id)."""
    try:
        parsed = uuid.UUID(report_id)
    except ValueError as exc:
        raise _not_found() from exc
    report = await reports.get_report(session, scope, parsed, lock=lock)
    if report is None:
        raise _not_found()
    return report


async def _issue(session: AsyncSession, scope: Scope, report_id: str, issue_id: str) -> ReportIssue:
    """An issue of the workspace's report with its content, or 404."""
    report = await _report(session, scope, report_id)
    try:
        parsed = uuid.UUID(issue_id)
    except ValueError as exc:
        raise _not_found() from exc
    issue = await reports.get_issue(session, report, parsed)
    if issue is None:
        raise _not_found()
    return issue


async def _out(session: AsyncSession, found: list[Report]) -> list[dict[str, Any]]:
    newest = await reports.newest_issues(session, [r.id for r in found])
    names = await reports.source_names(session, found)
    return [
        reports.report_to_dict(r, None if r.source_id is None else names.get(r.source_id), newest.get(r.id))
        for r in found
    ]


@router.get("")
async def list_reports(
    session: SessionDep,
    scope: ReadScope,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    """The workspace's reports, newest first, each with its newest issue."""
    try:
        found, next_cursor = await reports.list_reports(session, scope, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"items": await _out(session, found), "next_cursor": next_cursor}


@router.post("", status_code=201)
async def create_report(
    body: ReportCreate, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> dict[str, Any]:
    """Create a report. 422 with the wrong fields, 409 `name_taken`."""
    data = reports.ReportData(**body.model_dump())
    try:
        report = await reports.create_report(session, scope, principal.user_id, data, now=datetime.now(UTC))
    except reports.ReportError as exc:
        raise _refused(exc) from exc
    except reports.ReportNameTakenError as exc:
        raise HTTPException(status_code=409, detail="name_taken") from exc
    await audit.record(
        session,
        _actor(request, principal),
        "report.created",
        "report",
        report.id,
        workspace_id=scope.workspace_id,
        details=reports.audit_details(report),
    )
    return (await _out(session, [report]))[0]


@router.get("/{report_id}")
async def get_report(report_id: str, session: SessionDep, scope: ReadScope) -> dict[str, Any]:
    """One report with its newest issue."""
    return (await _out(session, [await _report(session, scope, report_id)]))[0]


@router.patch("/{report_id}")
async def patch_report(
    report_id: str,
    body: ReportPatch,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> dict[str, Any]:
    """Change the given fields of a report; the result is validated as a whole."""
    report = await _report(session, scope, report_id)
    before = reports.audit_details(report)
    given = body.model_fields_set
    missing = [
        {"field": f, "message": "must not be null"}
        for f in NOT_NULL
        if f in given and getattr(body, f) is None
    ]
    if missing:
        raise HTTPException(status_code=422, detail=missing)
    data = reports.data_of(report)
    for name in FIELDS:
        if name in given:
            setattr(data, name, getattr(body, name))
    try:
        await reports.change_report(session, scope, report, data, now=datetime.now(UTC))
    except reports.ReportError as exc:
        raise _refused(exc) from exc
    except reports.ReportNameTakenError as exc:
        raise HTTPException(status_code=409, detail="name_taken") from exc
    after = reports.audit_details(report)
    if after != before:
        await audit.record(
            session,
            _actor(request, principal),
            "report.updated",
            "report",
            report.id,
            workspace_id=scope.workspace_id,
            details=audit.change(before, after),
        )
    return (await _out(session, [report]))[0]


@router.delete("/{report_id}", status_code=204)
async def delete_report(
    report_id: str, request: Request, session: SessionDep, principal: ActorDep, scope: ManageScope
) -> Response:
    """Delete a report and its issues, and end its live shares in the same transaction
    (spec 049): a link to it is dead the moment the report is gone."""
    report = await _report(session, scope, report_id, lock=True)
    shares_ended = await shares_service.end_for_resource(
        session, scope, "report", report.id, now=datetime.now(UTC)
    )
    details = reports.audit_details(report) | {"shares_ended": shares_ended}
    await session.delete(report)
    await audit.record(
        session,
        _actor(request, principal),
        "report.deleted",
        "report",
        report.id,
        workspace_id=scope.workspace_id,
        details=details,
    )
    return Response(status_code=204)


@router.post("/{report_id}/issues", status_code=201)
async def create_issue(
    report_id: str,
    body: IssueCreate,
    request: Request,
    background: BackgroundTasks,
    session: SessionDep,
    principal: ActorDep,
    scope: ManageScope,
) -> dict[str, Any]:
    """Make an issue of the report now, in the request. With `send` its email is queued to
    the report's recipients (422 when it has none); the worker sends it, and with inline jobs
    this process does, after the response. The report's row is locked while the issue is
    made: pruning then cannot let two concurrent requests delete the same oldest issue."""
    report = await _report(session, scope, report_id, lock=True)
    if body.send and not report.recipients:
        raise HTTPException(
            status_code=422, detail=[{"field": "send", "message": "the report has no recipients"}]
        )
    state = request.app.state
    inline = state.settings.inline_jobs
    issue = await reports.create_issue(
        session,
        report,
        trigger="manual",
        now=datetime.now(UTC),
        queue_mail=body.send,
        defer=not inline,
        created_by=principal.user_id,
    )
    await audit.record(
        session,
        _actor(request, principal),
        "report.issue_created",
        "report",
        report.id,
        workspace_id=scope.workspace_id,
        details={"issue_id": str(issue.id), "trigger": "manual", "mail_queued": body.send},
    )
    out = reports.issue_to_dict(issue, content=issue.content)
    if body.send and inline:
        # The background task may run before the session dependency commits.
        await session.commit()
        background.add_task(
            reports.deliver,
            for_org(state.session_factory, scope.org_id),
            SmtpConfig.from_settings(state.settings),
            issue.id,
            public_url=state.settings.public_url,
            final_attempt=True,
        )
    return out


@router.get("/{report_id}/issues")
async def list_issues(
    report_id: str,
    session: SessionDep,
    scope: ReadScope,
    limit: Annotated[int, Query(ge=1, le=reports.KEEP_ISSUES)] = reports.KEEP_ISSUES,
    cursor: str | None = None,
) -> dict[str, Any]:
    """The report's issues, newest first, without their content."""
    report = await _report(session, scope, report_id)
    try:
        found, next_cursor = await reports.list_issues(session, report, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"items": [reports.issue_to_dict(i) for i in found], "next_cursor": next_cursor}


@router.get("/{report_id}/issues/{issue_id}")
async def get_issue(report_id: str, issue_id: str, session: SessionDep, scope: ReadScope) -> dict[str, Any]:
    """One issue with its content."""
    issue = await _issue(session, scope, report_id, issue_id)
    return reports.issue_to_dict(issue, content=issue.content)


def _download(body: bytes, media_type: str, issue: ReportIssue, extension: str) -> Response:
    """A file to save: named after the report as it was when the issue was made and the
    window's last day, and never kept by a cache."""
    name = reports.file_name(str((issue.content.get("report") or {}).get("name") or ""), issue.window_end)
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{name}.{extension}"',
            "Cache-Control": "no-store",
        },
    )


def csv_download(issue: ReportIssue) -> Response:
    """The issue's series as a CSV file; the share doors answer with it too (spec 049)."""
    return _download(report_csv.render(issue.content).encode(), "text/csv; charset=utf-8", issue, "csv")


def pdf_download(issue: ReportIssue) -> Response:
    """The issue's summary as a PDF file; the share doors answer with it too (spec 049)."""
    return _download(report_pdf.render(issue.content), "application/pdf", issue, "pdf")


@router.get("/{report_id}/issues/{issue_id}/series.csv")
async def issue_csv(report_id: str, issue_id: str, session: SessionDep, scope: ReadScope) -> Response:
    """The issue's series as CSV, one row per listed series."""
    return csv_download(await _issue(session, scope, report_id, issue_id))


@router.get("/{report_id}/issues/{issue_id}/report.pdf")
async def issue_pdf(report_id: str, issue_id: str, session: SessionDep, scope: ReadScope) -> Response:
    """The issue's summary as PDF, drawn from its stored content (ADR-0026)."""
    return pdf_download(await _issue(session, scope, report_id, issue_id))
