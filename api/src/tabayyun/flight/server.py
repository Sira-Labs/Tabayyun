"""The `pyarrow.flight` server of the Flight service (spec 091, ADR-0038).

Only this module and `flight.__main__` import `pyarrow.flight`. The server is synchronous:
gRPC runs each handler on a thread of its pool, and each handler runs the async code of
`flight.service` on the one loop of `flight.bridge` and waits for it.

Every call is authenticated before its handler runs: the middleware factory checks the
`authorization: Bearer <token>` header of the call against the database, on every call, and
refuses with `Unauthenticated`. So the methods this service does not offer (`list_flights`,
`do_put`, `do_exchange`, `do_action` and the rest) answer `Unimplemented` to a caller with a
token and `Unauthenticated` to one without; they are not overridden, and `FlightServerBase`
raises `NotImplementedError` for them, which Flight sends as `Unimplemented`.

pyarrow has no error class of its own for `NotFound` and `InvalidArgument`: it sends
`pyarrow.ArrowKeyError` and `pyarrow.ArrowInvalid` as those statuses, with the Python
traceback of the raise as the status detail. They are therefore raised here outside any
`except` block, so that the detail names this module's line and nothing of the cause.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Iterator
from typing import Any

import pyarrow as pa
import pyarrow.flight as fl
import structlog

from tabayyun.flight import tickets
from tabayyun.flight.bridge import LoopThread
from tabayyun.flight.service import UNAVAILABLE, Caller, Opened, Reader, RefusedError
from tabayyun.licence import Licensing

log = structlog.get_logger()

AUTH_MIDDLEWARE = "auth"
AUTH_HEADER = "authorization"
TOO_MANY_STREAMS = "too many streams, try again later"
LICENCE_FEATURE = "flight"
NOT_LICENSED = "licence_required: flight is not part of this installation's licence"


def _status(refused: RefusedError) -> Exception:
    """The exception pyarrow sends as the Flight status `refused` names."""
    status: Exception
    if refused.kind == "unauthenticated":
        status = fl.FlightUnauthenticatedError(str(refused))
    elif refused.kind == "not_found":
        status = pa.ArrowKeyError(str(refused))
    else:
        status = fl.FlightUnavailableError(str(refused))
    return status


class _CallerMiddleware(fl.ServerMiddleware):  # type: ignore[misc]  # pyarrow ships no types
    """Carries the authenticated caller of one call to its handler."""

    def __init__(self, caller: Caller) -> None:
        self.caller = caller


class _AuthFactory(fl.ServerMiddlewareFactory):  # type: ignore[misc]  # as above
    """Authenticates every call by its bearer token before the handler runs."""

    def __init__(self, bridge: LoopThread, reader: Reader) -> None:
        self._bridge = bridge
        self._reader = reader

    def start_call(self, info: Any, headers: dict[str, list[Any]]) -> _CallerMiddleware:
        """The caller of the call, or `Unauthenticated` (`Unavailable` when the database
        cannot be asked)."""
        values = next((v for k, v in headers.items() if k.lower() == AUTH_HEADER), None) or []
        header = values[0] if values else None
        if isinstance(header, bytes):
            header = header.decode("utf-8", errors="replace")
        refused: RefusedError | None = None
        caller: Caller | None = None
        try:
            caller = self._bridge.run(self._reader.authenticate(header))
        except RefusedError as exc:
            refused = exc
        if refused is not None or caller is None:
            raise _status(refused or RefusedError("unauthenticated", "invalid token"))
        return _CallerMiddleware(caller)


class _Stream:
    """The record batches of one `do_get`, read slice by slice as the client takes them.

    It holds the batches of one slice at most. The stream's slot is given back and
    `flight.get` is logged exactly once: at the end, at an error, or when the client went
    away: seen before the next slice is read (`context.is_cancelled()`), or at the latest
    when gRPC drops the stream (`__del__`)."""

    def __init__(
        self, server: SeriesFlightServer, caller: Caller, opened: Opened, layer: str, context: Any
    ) -> None:
        self._server = server
        self._context = context
        self._caller = caller
        self._opened = opened
        self._layer = layer
        self._slices: Iterator[tuple[int, int]] = tickets.slices(
            opened.ranges, opened.start_ns, opened.end_ns, server.slice_rows
        )
        self._pending: deque[pa.RecordBatch] = deque()
        self._rows = 0
        self._started = time.monotonic()
        self._closed = False

    def __iter__(self) -> _Stream:
        return self

    def __next__(self) -> pa.RecordBatch:
        try:
            while not self._pending:
                # Before each read: sparse data can make one call scan many empty slices,
                # and a client that is gone would hold its slot for all of them.
                if self._context.is_cancelled():
                    self.close("cancelled")
                    raise StopIteration
                found = next(self._slices, None)
                if found is None:
                    self.close("ok")
                    raise StopIteration
                rows = self._server.run(self._server.reader.read_slice(self._caller, self._opened, *found))
                if rows is not None and rows.num_rows > self._server.slice_rows:
                    # The coverage spreads a range's rows evenly; a dense burst holds more.
                    log.warning(
                        "flight.slice_larger",
                        series_id=str(self._opened.series.id),
                        rows=rows.num_rows,
                        slice_rows=self._server.slice_rows,
                    )
                self._pending.extend(tickets.batches_of(rows))
        except RefusedError as exc:
            self.close(exc.kind)
            raise _status(exc) from None
        except pa.ArrowException:
            self.close("error")
            raise
        batch = self._pending.popleft()
        self._rows += batch.num_rows
        return batch

    def close(self, outcome: str) -> None:
        """Give the slot back and write the call's line; only the first call does anything."""
        if self._closed:
            return
        self._closed = True
        self._pending.clear()
        self._server.release()
        opened = self._opened
        log.info(
            "flight.get",
            token_id=str(self._caller.token_id),
            series_id=str(opened.series.id),
            layer=self._layer,
            window={"from": opened.start_ns, "to": opened.end_ns},
            rows=self._rows,
            duration_ms=round((time.monotonic() - self._started) * 1000),
            outcome=outcome,
        )

    def __del__(self) -> None:
        self.close("cancelled")


class SeriesFlightServer(fl.FlightServerBase):  # type: ignore[misc]  # as above
    """Streams one series per `do_get` to a caller with an API token. It listens as soon as
    it is made; `serve()` blocks until `shutdown()` or a signal."""

    def __init__(
        self,
        location: str,
        *,
        bridge: LoopThread,
        reader: Reader,
        slice_rows: int,
        max_streams: int,
        tls_certificates: list[tuple[bytes, bytes]] | None = None,
        licence: Licensing | None = None,
    ) -> None:
        self.reader = reader
        # The process's licence (spec 095); None is licensing off.
        self._licence = licence
        self.slice_rows = slice_rows
        self._bridge = bridge
        self._slots = threading.BoundedSemaphore(max_streams)
        super().__init__(
            location,
            tls_certificates=tls_certificates,
            middleware={AUTH_MIDDLEWARE: _AuthFactory(bridge, reader)},
        )

    def run(self, coro: Any) -> Any:
        """Run a coroutine of the service on the loop and wait for it."""
        return self._bridge.run(coro)

    def release(self) -> None:
        """Give a stream's slot back."""
        self._slots.release()

    @staticmethod
    def _caller(context: Any) -> Caller:
        middleware = context.get_middleware(AUTH_MIDDLEWARE)
        if not isinstance(middleware, _CallerMiddleware):
            raise fl.FlightUnauthenticatedError("invalid token")
        return middleware.caller

    def get_flight_info(self, context: Any, descriptor: Any) -> Any:
        """The schema and the ticket of the whole extent of the series the descriptor's path
        names; the rows are not counted (`total_records` −1)."""
        caller = self._caller(context)
        problem: str | None = None
        series_id = None
        try:
            series_id = tickets.series_of_path(descriptor.path)
        except tickets.TicketError as exc:
            problem = str(exc)
        if problem is not None or series_id is None:
            raise pa.ArrowInvalid(problem)
        refused: RefusedError | None = None
        try:
            self.run(self.reader.find(caller, series_id))
        except RefusedError as exc:
            refused = exc
        if refused is not None:
            raise _status(refused)
        ticket = fl.Ticket(tickets.encode_ticket(tickets.Ticket(series_id=series_id)))
        # No location: the data is on the service the client is connected to.
        return fl.FlightInfo(tickets.SCHEMA, descriptor, [fl.FlightEndpoint(ticket, [])], -1, -1)

    def do_get(self, context: Any, ticket: Any) -> Any:
        """The samples of the ticket's window as record batches in time order."""
        caller = self._caller(context)
        if self._licence is not None and not self._licence.status().allows_feature(LICENCE_FEATURE):
            # Flight is not part of the licence (spec 095): refused as a caller without a
            # right to the stream is, and told why.
            log.info("flight.rejected", reason="licence", token_id=str(caller.token_id))
            raise fl.FlightUnauthenticatedError(NOT_LICENSED)
        problem: str | None = None
        wanted: tickets.Ticket | None = None
        try:
            wanted = tickets.parse_ticket(ticket.ticket)
        except tickets.TicketError as exc:
            problem = str(exc)
        if problem is not None or wanted is None:
            raise pa.ArrowInvalid(problem)
        if not self._slots.acquire(blocking=False):
            log.warning("flight.too_many_streams", token_id=str(caller.token_id))
            raise fl.FlightUnavailableError(TOO_MANY_STREAMS)
        refused: RefusedError | None = None
        opened: Opened | None = None
        try:
            opened = self.run(self.reader.open(caller, wanted))
        except RefusedError as exc:
            refused = exc
        finally:
            # Whatever ended the opening without a stream gives the slot back.
            if opened is None:
                self.release()
        if refused is not None or opened is None:
            raise _status(refused or RefusedError("unavailable", UNAVAILABLE))
        return fl.GeneratorStream(tickets.SCHEMA, _Stream(self, caller, opened, wanted.layer, context))
