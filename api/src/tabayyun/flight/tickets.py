"""What a Flight client sends and gets (spec 091): the ticket of `do_get`, the descriptor of
`get_flight_info`, the schema of the stream, and the slices of time a window is read in.

Pure: no database, no cache and no `pyarrow.flight`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Literal, Protocol

import pyarrow as pa

from tabayyun.services.timeconv import CORE_NS_MAX, CORE_NS_MIN

# The stream: the cache's own three columns of a series, in time order.
SCHEMA = pa.schema([("ts", pa.timestamp("ns", tz="UTC")), ("value", pa.float64()), ("quality", pa.uint8())])
# The most rows of one record batch of the stream.
MAX_BATCH_ROWS = 65_536
# A ticket is four short fields; anything longer is not one.
MAX_TICKET_BYTES = 1024
RAW = "raw"
CORRECTED = "corrected"
LAYERS = (RAW, CORRECTED)
_FIELDS = frozenset({"series_id", "from", "to", "layer"})

Layer = Literal["raw", "corrected"]


def is_empty(start_ns: int, end_ns: int) -> bool:
    """Whether the window `[start_ns, end_ns)` holds no instant. The core's end of time is the
    one end that is included (`timeconv.CORE_NS_MAX`: as a range end it has no end, so a
    sample at `i64::MAX` belongs to the window): `from == to == CORE_NS_MAX` is that one
    instant, while equal ends anywhere else are empty."""
    if start_ns == end_ns == CORE_NS_MAX:
        return False
    return start_ns >= end_ns


class TicketError(ValueError):
    """A ticket or descriptor that is refused; the message is the client's `InvalidArgument`."""


@dataclass(frozen=True)
class Ticket:
    """One `do_get`: a series, the window `[start_ns, end_ns)` (either end None: that end of
    the series' extent) and the layer: `raw`, or `corrected` for the current corrected layer."""

    series_id: uuid.UUID
    start_ns: int | None = None
    end_ns: int | None = None
    layer: Layer = "raw"


def _series_id(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise TicketError("series_id must be a UUID string")
    try:
        return uuid.UUID(value)
    except ValueError:
        raise TicketError("series_id must be a UUID string") from None


def _ns(found: dict[str, Any], name: str) -> int | None:
    value = found.get(name)
    if value is None:
        return None
    # A JSON true is an int to Python; it is no timestamp.
    if isinstance(value, bool) or not isinstance(value, int):
        raise TicketError(f"{name} must be an integer of nanoseconds since the epoch")
    if not CORE_NS_MIN <= value <= CORE_NS_MAX:
        raise TicketError(f"{name} is outside the 64-bit nanosecond range")
    return value


def parse_ticket(raw: bytes) -> Ticket:
    """The ticket of a `do_get`: JSON `{"series_id": "<uuid>", "from": <ns>, "to": <ns>,
    "layer": "raw"}`, where only `series_id` is required.

    Raises:
        TicketError: not this JSON, a field of another type or name, or `from >= to`.
    """
    if len(raw) > MAX_TICKET_BYTES:
        raise TicketError("the ticket is too long")
    try:
        found = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TicketError("the ticket must be a JSON object") from None
    if not isinstance(found, dict):
        raise TicketError("the ticket must be a JSON object")
    unknown = sorted(set(found) - _FIELDS)
    if unknown:
        raise TicketError(f"unknown field in the ticket: {unknown[0][:40]}")
    if "series_id" not in found:
        raise TicketError("series_id is required")
    layer = found.get("layer", RAW)
    if layer not in LAYERS:
        raise TicketError("layer must be raw or corrected")
    start_ns, end_ns = _ns(found, "from"), _ns(found, "to")
    if start_ns is not None and end_ns is not None and is_empty(start_ns, end_ns):
        raise TicketError("to must be later than from")
    return Ticket(series_id=_series_id(found["series_id"]), start_ns=start_ns, end_ns=end_ns, layer=layer)


def encode_ticket(ticket: Ticket) -> bytes:
    """The bytes `parse_ticket` reads back as `ticket`; an end that is None is left out."""
    out: dict[str, Any] = {"series_id": str(ticket.series_id)}
    if ticket.start_ns is not None:
        out["from"] = ticket.start_ns
    if ticket.end_ns is not None:
        out["to"] = ticket.end_ns
    out["layer"] = ticket.layer
    return json.dumps(out, separators=(",", ":")).encode()


def series_of_path(path: Sequence[bytes | str] | None) -> uuid.UUID:
    """The series a `get_flight_info` descriptor names: a path of one element, its id.

    Raises:
        TicketError: no path (a command descriptor), another length, or no UUID.
    """
    if path is None or len(path) != 1:
        raise TicketError("the descriptor must be a path of one element, the series id")
    element = path[0]
    try:
        text = element.decode("utf-8") if isinstance(element, bytes) else element
    except UnicodeDecodeError:
        raise TicketError("series_id must be a UUID string") from None
    return _series_id(text)


class Covered(Protocol):
    """One recorded write of a series (`series_chart.CoverageRange`): a range and its rows."""

    @property
    def start_ns(self) -> int: ...
    @property
    def end_ns(self) -> int: ...
    @property
    def rows(self) -> int: ...


def slices(
    ranges: Sequence[Covered], start_ns: int, end_ns: int, slice_rows: int
) -> Iterator[tuple[int, int]]:
    """Cut `[start_ns, end_ns)` into consecutive slices of time that each hold at most
    `slice_rows` rows by the coverage: every range's rows are taken as evenly spread over
    it, and overlapping ranges add up (as `series_chart.estimate_rows` counts them, which
    errs high). The slices are in time order, touch, and together are the window exactly.
    Nothing for an empty window (`is_empty`: the window that is only the core's end of time
    is one slice). Lazy: a long window is not planned before it is read.

    Raises:
        ValueError: `slice_rows` is less than 1.
    """
    if slice_rows < 1:
        raise ValueError("slice_rows must be at least 1")
    if is_empty(start_ns, end_ns):
        return
    if start_ns == end_ns:
        yield start_ns, end_ns
        return
    spans = [r for r in ranges if r.end_ns > r.start_ns and r.rows > 0]
    inside = {p for r in spans for p in (r.start_ns, r.end_ns) if start_ns < p < end_ns}
    points = sorted({start_ns, end_ns, *inside})
    cut = start_ns
    budget = float(slice_rows)
    for lo, hi in pairwise(points):
        # Rows per nanosecond between two neighbouring ends of ranges: constant there.
        density = sum(r.rows / (r.end_ns - r.start_ns) for r in spans if r.start_ns <= lo and r.end_ns >= hi)
        at = lo
        while density > 0 and (hi - at) * density > budget:
            at = min(hi, at + max(1, int(budget / density)))
            if at > cut:
                yield cut, at
                cut = at
            budget = float(slice_rows)
        budget -= (hi - at) * density
    if cut < end_ns:
        yield cut, end_ns


def batches_of(rows: pa.RecordBatch | None) -> list[pa.RecordBatch]:
    """The rows of one slice as the stream's record batches: the three columns of `SCHEMA`
    in the order they came, at most `MAX_BATCH_ROWS` rows each. Nothing for no rows.

    Raises:
        pyarrow.ArrowException: a column is missing or cannot be cast to the schema.
    """
    if rows is None or rows.num_rows == 0:
        return []
    table = pa.Table.from_batches([rows.select(SCHEMA.names)]).cast(SCHEMA)
    out: list[pa.RecordBatch] = table.combine_chunks().to_batches(max_chunksize=MAX_BATCH_ROWS)
    return out
