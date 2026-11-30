"""Threshold suggestions of a series (spec 039): the checks people contradict often enough on
it, with the counts, and their dismissal.

Reading needs any role in the workspace; dismissing needs its editor role. The suggestions
themselves are written by the `suggest_thresholds` job.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip
from tabayyun.authz import Principal, ReadScope, WriteScope, get_principal, get_session
from tabayyun.db.models import ThresholdSuggestion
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


def _uuid_or_404(value: str) -> uuid.UUID:
    """A malformed id is simply not found."""
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="not found") from exc


async def _out(session: AsyncSession, suggestions: list[ThresholdSuggestion]) -> list[dict[str, Any]]:
    names = await service.user_names(session, suggestions)
    return [service.to_dict(s, names) for s in suggestions]


@router.get("/series/{series_id}/threshold-suggestions")
async def list_suggestions(
    series_id: str, session: SessionDep, scope: ReadScope, status: service.StatusFilter = "open"
) -> dict[str, Any]:
    """The series' suggestions, newest first: the open ones, the dismissed ones or `all`."""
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
    """`open` → `dismissed`, with an optional note. 409 `not_open` when it is dismissed already."""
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
        audit.Actor(
            user_id=principal.user_id,
            org_id=principal.org_id,
            ip_address=client_ip(request),
            user_agent=request.headers.get("user-agent"),
        ),
        "threshold_suggestion.dismissed",
        "threshold_suggestion",
        suggestion.id,
        workspace_id=scope.workspace_id,
        details=service.audit_details(suggestion, series),
    )
    [out] = await _out(session, [suggestion])
    return out
