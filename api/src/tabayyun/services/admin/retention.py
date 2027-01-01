"""Retention of the audit log (spec 094, ADR-0041): the daily purge.

The app role cannot delete from `audit_events`. The purge goes through the database function
`tabayyun_purge_audit_events` (migration 0046), which deletes one org's events older than a
cutoff and refuses a cutoff younger than 90 days. Both sides of that comparison are the
database's clock: the cutoff is computed there (`now() - retention`, in the statement that
calls the function), so a worker whose clock runs ahead cannot make a 90-day retention look
younger than the floor.

Each org is purged in one transaction in its own tenant context. The function writes the
`audit.purged` event that says how much went (the system as actor; `removed`, `older_than`,
`retention_days`) in the statement that removes the events: both commit or neither does,
and a caller cannot remove events without the event.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.db import for_org

log = structlog.get_logger()

# The action of the event the database function writes (migration 0046).
PURGED = "audit.purged"
ORGS_SQL = text("SELECT tabayyun_orgs_with_audit_before(now() - make_interval(days => :days))")
PURGE_SQL = text("SELECT tabayyun_purge_audit_events(:org, now() - make_interval(days => :days))")


@dataclass(frozen=True)
class Purged:
    """What one run of the purge did: orgs visited, events removed, orgs that failed."""

    orgs: int = 0
    removed: int = 0
    failed: int = 0


async def orgs_to_purge(factory: async_sessionmaker[AsyncSession], retention_days: int) -> list[uuid.UUID]:
    """The orgs with an event older than the retention. `factory` names no org: the database
    function crosses them."""
    async with factory() as session, session.begin():
        rows = (await session.execute(ORGS_SQL, {"days": retention_days})).scalars().all()
    return sorted(uuid.UUID(str(org)) for org in rows)


async def purge_org(factory: async_sessionmaker[AsyncSession], org_id: uuid.UUID, retention_days: int) -> int:
    """Remove `org_id`'s events older than `retention_days`, in one transaction in the org's
    context; the database function writes the `audit.purged` event when any went. Returns
    how many were removed."""
    async with for_org(factory, org_id)() as session, session.begin():
        removed = await session.execute(PURGE_SQL, {"org": org_id, "days": retention_days})
        return int(removed.scalar_one())


async def purge(factory: async_sessionmaker[AsyncSession], retention_days: int) -> Purged:
    """Purge every org that has something older than the retention; with `retention_days`
    0 nothing is asked of the database at all. An org that fails is logged and counted, and
    the others still run."""
    if retention_days <= 0:
        return Purged()
    orgs = await orgs_to_purge(factory, retention_days)
    removed = failed = 0
    for org in orgs:
        try:
            removed += await purge_org(factory, org, retention_days)
        except (SQLAlchemyError, OSError):
            failed += 1
            log.exception("audit.purge_failed", org_id=str(org))
    return Purged(orgs=len(orgs), removed=removed, failed=failed)
