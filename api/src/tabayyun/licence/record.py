"""The last licence state the api saw, kept in the database (spec 095).

A change of state or of licence id writes the log line `licence.state` and, in every org,
the audit event `licence.changed` with the system as actor. The database function
`tabayyun_record_licence_state` (migration 0047) compares with the row of `licence_state`
and writes both the row and the events, or neither; several api processes that see the same
change record it once.

The api asks at its start and whenever a request reads the licence (`GET /api/licence`,
which every signed-in page makes): a state changes when the file does and also when the
clock passes a boundary, and there is no timer in the api. Each process remembers what it
recorded last, so a request whose state is the recorded one costs a comparison and no query.
With licensing off nothing is recorded and nothing is asked.
"""

from __future__ import annotations

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.licence.file import rfc3339
from tabayyun.licence.state import Licensing, Status

log = structlog.get_logger()

CHANGED = "licence.changed"
RECORD_SQL = text("SELECT tabayyun_record_licence_state(:state, :licence_id, :key_id, :expires_at)")


async def note(factory: async_sessionmaker[AsyncSession], licensing: Licensing) -> Status:
    """Record the state now if this process has not recorded it yet; the state either way.

    A database that cannot be asked is logged and tried again at the next call: the state is
    served from the process's own reading, never from the table.
    """
    status = licensing.status()
    if not status.enforced:
        return status
    key = (status.state, status.licence_id)
    if licensing.recorded == key:
        return status
    licence = status.licence
    try:
        async with factory() as db, db.begin():
            changed = await db.scalar(
                RECORD_SQL,
                {
                    "state": status.state,
                    "licence_id": status.licence_id,
                    "key_id": None if licence is None else licence.key_id,
                    "expires_at": status.expires_at,
                },
            )
    except (SQLAlchemyError, OSError) as exc:
        lines = str(exc).strip().splitlines()
        log.warning(
            "licence.state_unrecorded", state=status.state, error=(lines or [type(exc).__name__])[0][:300]
        )
        return status
    licensing.recorded = key
    if changed:
        log.info(
            "licence.state",
            state=status.state,
            id=status.licence_id,
            expires_at=None if status.expires_at is None else rfc3339(status.expires_at),
            key_id=None if licence is None else licence.key_id,
        )
    return status
