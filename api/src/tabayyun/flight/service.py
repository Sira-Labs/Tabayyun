"""What a Flight call does against the database and the cache (spec 091, ADR-0038).

Async and without `pyarrow.flight`: the server (`flight.server`) runs these coroutines on
the service's one event loop (`flight.bridge`) and turns a `RefusedError` into the Flight status
it names.

The token is the REST API's (spec 087): `auth.api_tokens.authenticate` looks it up, and
`authz.authorize` holds the service account to the token's workspace and to reading, so a
revoked, expired or disabled token, and one whose account has no role left, are refused as
there. A series is found in the token's workspace only. Rows are read as the chart route
reads them (`series_chart.read_window`; for the corrected layer `corrections.read_composed`
on the series' highest approved version), one slice of time at a time.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

import pyarrow as pa
import structlog
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun.auth import api_tokens
from tabayyun.authz.policy import ForbiddenError, NotVisibleError, authorize
from tabayyun.authz.roles import Action
from tabayyun.authz.scope import Principal, TokenGrant
from tabayyun.db import for_org
from tabayyun.db.models import Series
from tabayyun.flight.tickets import CORRECTED, Ticket, is_empty
from tabayyun.services import corrections, layers, series_chart
from tabayyun.services.cache import CacheError, RunCache
from tabayyun.services.timeconv import to_core_ns

log = structlog.get_logger()

Kind = Literal["unauthenticated", "not_found", "unavailable"]
# What a client is told, whatever the reason was: the log has the reason.
INVALID_TOKEN = "invalid token"  # noqa: S105  (a message, not a credential)
NOT_FOUND = "series not found"
CACHE_UNAVAILABLE = "cache unavailable"
UNAVAILABLE = "service unavailable"


class RefusedError(Exception):
    """A call that is not served: `kind` names the Flight status, `str()` is the client's text."""

    def __init__(self, kind: Kind, message: str) -> None:
        super().__init__(message)
        self.kind: Kind = kind


@contextmanager
def _database() -> Iterator[None]:
    """Turns an error of the database or of the network under it into `unavailable`: the
    client may try again, and the error's own text (statements, hosts) stays in the log."""
    try:
        yield
    except (SQLAlchemyError, OSError) as exc:
        lines = str(exc).strip().splitlines()
        log.warning("flight.database_error", error=(lines[0] if lines else type(exc).__name__)[:300])
        raise RefusedError("unavailable", UNAVAILABLE) from None


@dataclass(frozen=True)
class Caller:
    """Who a call acts for: a valid token's service account, in the token's workspace."""

    token_id: uuid.UUID
    user_id: uuid.UUID
    org_id: uuid.UUID
    workspace_id: uuid.UUID
    role: str

    @property
    def principal(self) -> Principal:
        """The principal `authorize()` decides on: the account, held to the token's grant."""
        grant = TokenGrant(token_id=self.token_id, workspace_id=self.workspace_id, role=self.role)
        return Principal(user_id=self.user_id, org_id=self.org_id, grant=grant)


@dataclass(frozen=True)
class Opened:
    """A stream that may start: the series, the window `[start_ns, end_ns)` (empty when the
    cache holds nothing of the series), the version of the corrected layer to read (None:
    the raw rows), the approved corrections of that version that touch the window, as they
    were when the stream opened, and the series' coverage, from which the slices are cut."""

    series: Series
    start_ns: int
    end_ns: int
    version: int | None
    ranges: tuple[series_chart.CoverageRange, ...]
    layers: tuple[corrections.Layered, ...] = ()

    @property
    def empty(self) -> bool:
        """Whether the window holds no instant (`tickets.is_empty`)."""
        return is_empty(self.start_ns, self.end_ns)


class Reader:
    """The service's database and cache: one per process, used on the bridge's loop."""

    def __init__(
        self, factory: async_sessionmaker[AsyncSession], cache: RunCache, secret: str | None
    ) -> None:
        self._factory = factory
        self._cache = cache
        self._secret = secret

    async def authenticate(self, header: str | None) -> Caller:
        """The caller of a call with this `authorization` header.

        Raises:
            RefusedError: `unauthenticated` for no header, another scheme than `Bearer`, and every
                token the REST API refuses; the log line says which, the client is not told.
                `unavailable` when the database cannot be asked.
        """
        presented = api_tokens.bearer_value(header)
        if presented is None:
            log.info("flight.rejected", reason="no_token")
            raise RefusedError("unauthenticated", INVALID_TOKEN)
        with _database():
            async with self._factory() as db, db.begin():
                outcome = await api_tokens.authenticate(db, self._secret, presented)
        found = outcome.auth
        if found is None:
            token_id = None if outcome.token_id is None else str(outcome.token_id)
            log.info("flight.rejected", reason=f"token_{outcome.reason}", token_id=token_id)
            raise RefusedError("unauthenticated", INVALID_TOKEN)
        return Caller(
            token_id=found.token_id,
            user_id=found.user_id,
            org_id=found.org_id,
            workspace_id=found.workspace_id,
            role=found.role,
        )

    async def _series(self, session: AsyncSession, caller: Caller, series_id: uuid.UUID) -> Series:
        """The series in the caller's workspace, after `authorize()` allowed reading there."""
        try:
            await authorize(session, caller.principal, Action.READ, caller.workspace_id)
        except (NotVisibleError, ForbiddenError) as exc:
            # The token is valid but its account may not read (any more): refused as a token.
            log.info("flight.rejected", reason=type(exc).__name__, token_id=str(caller.token_id))
            raise RefusedError("unauthenticated", INVALID_TOKEN) from None
        series = await session.scalar(
            select(Series).where(Series.id == series_id, Series.workspace_id == caller.workspace_id)
        )
        if series is None:
            raise RefusedError("not_found", NOT_FOUND)
        return series

    async def find(self, caller: Caller, series_id: uuid.UUID) -> Series:
        """The series, for `get_flight_info`.

        Raises:
            RefusedError: `not_found` for an unknown series and one of another workspace;
                `unauthenticated` when the token's account may not read; `unavailable` when
                the database cannot be asked.
        """
        with _database():
            async with for_org(self._factory, caller.org_id)() as session, session.begin():
                return await self._series(session, caller, series_id)

    async def open(self, caller: Caller, ticket: Ticket) -> Opened:
        """What a `do_get` with `ticket` streams. An end the ticket leaves out is that end of
        the series' extent, which is the raw layer's coverage for every layer, as for charts.

        Raises:
            RefusedError: as `find`.
        """
        version: int | None = None
        overlays: list[corrections.Layered] = []
        start_ns = end_ns = 0
        with _database():
            async with for_org(self._factory, caller.org_id)() as session, session.begin():
                series = await self._series(session, caller, ticket.series_id)
                extent = await series_chart.extent(session, series.id)
                if extent is not None:
                    start_ns = to_core_ns(extent.start_ns if ticket.start_ns is None else ticket.start_ns)
                    end_ns = to_core_ns(extent.end_ns if ticket.end_ns is None else ticket.end_ns)
                if ticket.layer == CORRECTED:
                    version, _mark = await layers.resolve(
                        session, series.id, layers.parse_layer(layers.LATEST_NAME)
                    )
                if version is not None and extent is not None:
                    # Once, in the transaction that found the version: every slice is built
                    # from this list, so an approval that comes while the stream runs changes
                    # none of its slices.
                    overlays = await corrections.approved_layers(
                        session, series.id, version, start_ns, end_ns
                    )
        return Opened(
            series=series,
            start_ns=start_ns,
            end_ns=end_ns,
            version=version,
            ranges=() if extent is None else extent.ranges,
            layers=tuple(overlays),
        )

    async def read_slice(
        self, caller: Caller, opened: Opened, start_ns: int, end_ns: int
    ) -> pa.RecordBatch | None:
        """The rows of `[start_ns, end_ns)` of the opened stream's layer, None without rows.

        Raises:
            RefusedError: `unavailable` when the store or the database cannot be read.
        """
        series = opened.series
        try:
            if opened.version is None:
                return await series_chart.read_window(self._cache, series, start_ns, end_ns)
            # The corrections the stream opened with, those that touch this slice (the
            # condition of `corrections.approved_layers`): no query per slice.
            overlays = [
                layer for layer in opened.layers if layer.start_ns < end_ns and layer.end_ns > start_ns
            ]
            return await corrections.read_composed(self._cache, series, overlays, start_ns, end_ns)
        except CacheError as exc:
            # The store's own message goes to the log only: it names hosts and buckets.
            log.warning("flight.cache_read_failed", series_id=str(series.id), error=str(exc))
            raise RefusedError("unavailable", CACHE_UNAVAILABLE) from None
