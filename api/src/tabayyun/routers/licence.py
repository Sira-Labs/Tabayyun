"""The licence as every signed-in user sees it (spec 095): the state and the warning.

`GET /api/licence` answers any signed-in person, with the optional features that are off;
it is not open to API tokens (it has no
`require()`, so `token_gate` refuses one). It names no customer and no limit: those are the
admin's (`GET /api/admin/licence`, `routers/admin.py`). Neither answer holds the licence's
text or its signature.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Request
from pydantic import BaseModel

from tabayyun.licence import Status
from tabayyun.licence import record as licence_record
from tabayyun.licence.enforce import licensing_of
from tabayyun.licence.state import OFF

router = APIRouter(prefix="/api/licence", tags=["licence"])


class LicenceOut(BaseModel):
    """The licence's state: `off` when the install has no public key configured."""

    state: str
    expires_at: datetime | None
    days_left: int | None
    warning: str | None
    # The optional features that are off now (empty with licensing off): a page says so
    # instead of offering what the api would refuse. No limit and no customer.
    unlicensed_features: list[str]

    @classmethod
    def of(cls, status: Status) -> LicenceOut:
        return cls(
            state=status.state,
            expires_at=status.expires_at,
            days_left=status.days_left,
            warning=status.warning,
            unlicensed_features=status.unlicensed_features,
        )


async def current_status(request: Request) -> Status:
    """The state now; a state this process has not recorded yet is recorded first
    (`licence.record`), which with licensing off, or an unchanged state, asks nothing."""
    licensing = licensing_of(request)
    if licensing is None or not licensing.on:
        return OFF
    return await licence_record.note(request.app.state.session_factory, licensing)


@router.get("", response_model=LicenceOut)
async def get_licence(request: Request) -> LicenceOut:
    """The state, the end of the period, the days left and the warning to show (null in the
    states `off` and `valid`)."""
    return LicenceOut.of(await current_status(request))
