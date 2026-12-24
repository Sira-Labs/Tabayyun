"""Threshold suggestions (spec 039, spec 086): the checks people contradict often enough on a
series, with the counts and, where one can be computed, the value that would loosen the check;
their dismissal, and accepting a value into its suite as a rule for the series.

Reading needs any role in the workspace; dismissing and accepting need its editor role. The
suggestions themselves are written by the `suggest_thresholds` job.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip
from tabayyun.authz import Principal, ReadScope, WriteScope, get_principal, get_session
from tabayyun.db.models import ThresholdSuggestion
from tabayyun.plugins.registry import Registry
from tabayyun.services import series as series_service
from tabayyun.services import suggestions as service
from tabayyun.services.admin import audit

router = APIRouter(prefix="/api", tags=["suggestions"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ActorDep = Annotated[Principal, Depends(get_principal)]


class Dismissal(BaseModel):
    """Body of `POST /api/threshold-suggestions/{id}/dismiss`."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=service.MAX_NOTE)


class Acceptance(BaseModel):
    """Body of `POST /api/threshold-suggestions/{id}/accept`: what the confirmation named, as
    the person saw it (the suite, the parameter, the current and the suggested value; all
    required, `current_value` may be null), and an optional note. Anything other than what
    the suggestion holds now is `stale`."""

    model_config = ConfigDict(extra="forbid")

    suite_id: uuid.UUID
    param: str = Field(max_length=256)
    current_value: Any
    suggested_value: Any
    note: str | None = Field(default=None, max_length=service.MAX_NOTE)


def _uuid_or_404(value: str) -> uuid.UUID:
    """A malformed id is simply not found."""
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="not found") from exc


async def _out(session: AsyncSession, suggestions: list[ThresholdSuggestion]) -> list[dict[str, Any]]:
    names = await service.names_for(session, suggestions)
    return [service.to_dict(s, names) for s in suggestions]


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


# What each refusal of an accept answers with; the detail is the error's code.
ACCEPT_STATUS = {
    service.NotOpenError: 409,
    service.SuiteGoneError: 409,
    service.StaleError: 409,
    service.NoValueError: 422,
    service.TooManyRulesError: 422,
    service.AmbiguousSeriesError: 422,
    service.RuleRefusedError: 422,
}


@router.get("/series/{series_id}/threshold-suggestions")
async def list_suggestions(
    series_id: str, session: SessionDep, scope: ReadScope, status: service.StatusFilter = "open"
) -> dict[str, Any]:
    """The series' suggestions, newest first: the open, the dismissed or the accepted ones,
    or `all`."""
    series = await series_service.get_series(session, scope, _uuid_or_404(series_id))
    if series is None:
        raise HTTPException(status_code=404, detail="series not found")
    return {"items": await _out(session, await service.list_for_series(session, series.id, status))}


@router.post("/threshold-suggestions/{suggestion_id}/dismiss")
async def dismiss_suggestion(
    suggestion_id: str,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: WriteScope,
    body: Dismissal | None = None,
) -> dict[str, Any]:
    """`open` → `dismissed`, with an optional note. 409 `not_open` when it is decided already."""
    suggestion = await service.get_suggestion(session, scope, _uuid_or_404(suggestion_id), lock=True)
    series = (
        None if suggestion is None else await series_service.get_series(session, scope, suggestion.series_id)
    )
    if suggestion is None or series is None:
        raise HTTPException(status_code=404, detail="not found")
    try:
        await service.dismiss(
            session, suggestion, user_id=principal.user_id, note=body.note if body else None
        )
    except service.NotOpenError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    await audit.record(
        session,
        _actor(request, principal),
        "threshold_suggestion.dismissed",
        "threshold_suggestion",
        suggestion.id,
        workspace_id=scope.workspace_id,
        details=service.audit_details(suggestion, series),
    )
    [out] = await _out(session, [suggestion])
    return out


@router.get("/threshold-suggestions")
async def list_workspace_suggestions(
    session: SessionDep,
    scope: ReadScope,
    status: service.StatusFilter = "open",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """The workspace's suggestions, newest first, each with its series' id and name; `status`
    keeps the open, the dismissed or the accepted ones, or `all`."""
    try:
        rows, next_cursor = await service.list_for_workspace(
            session, scope, status=status, limit=limit, cursor=cursor
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"items": await _out(session, rows), "next_cursor": next_cursor}


@router.post("/threshold-suggestions/{suggestion_id}/accept")
async def accept_suggestion(
    suggestion_id: str,
    request: Request,
    session: SessionDep,
    principal: ActorDep,
    scope: WriteScope,
    body: Acceptance,
) -> dict[str, Any]:
    """Write the suggested value into its suite as a rule for this one series; the suggestion
    becomes `accepted`. Nothing else changes: the next run of the suite uses the rule.

    The body names the suite, the parameter and the two values the person confirmed; nothing
    else is ever written, and nowhere else.

    409 `not_open`, `suite_gone` (the suite was deleted) or `stale` (the suggestion's suite,
    parameter or values are no longer the ones in the body, or the suite's value for the
    series is no longer the suggestion's current value); 422 `no_value`, `too_many_rules`,
    `ambiguous_series` (a rule by the series' external id would decide for other series too)
    or `rule_refused` (the suite's own validation refuses the changed checks).
    """
    suggestion = await service.get_suggestion(session, scope, _uuid_or_404(suggestion_id), lock=True)
    series = (
        None if suggestion is None else await series_service.get_series(session, scope, suggestion.series_id)
    )
    if suggestion is None or series is None:
        raise HTTPException(status_code=404, detail="not found")
    plugins: Registry = request.app.state.plugins
    try:
        done = await service.accept(
            session,
            scope,
            suggestion,
            series,
            seen_suite_id=body.suite_id,
            seen_param=body.param,
            seen_current=body.current_value,
            seen_suggested=body.suggested_value,
            user_id=principal.user_id,
            note=body.note,
            now=datetime.now(UTC),
            plugins=plugins,
        )
    except service.SuggestionError as exc:
        raise HTTPException(status_code=ACCEPT_STATUS[type(exc)], detail=exc.code) from exc
    actor = _actor(request, principal)
    await audit.record(
        session,
        actor,
        "threshold_suggestion.accepted",
        "threshold_suggestion",
        suggestion.id,
        workspace_id=scope.workspace_id,
        details=service.accepted_details(suggestion, series, done.suite),
    )
    await audit.record(
        session,
        actor,
        "suite.updated",
        "suite",
        done.suite.id,
        workspace_id=scope.workspace_id,
        details={**done.changed, "from": "threshold_suggestion"},
    )
    [out] = await _out(session, [suggestion])
    return out
