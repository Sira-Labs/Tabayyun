"""The contract every connector has to pass (spec 092).

Each point of the contract is a function that takes a *harness*: how to build the connector
against its fake system, which points exist and which one does not, and how to make the
system refuse the credentials, fail, throttle or answer nonsense. A test module per connector
subclasses `Harness` and runs `applicable(harness class)`:

    @pytest.mark.parametrize("check", contract.applicable(MyHarness), ids=contract.name)
    def test_contract(check):
        check(MyHarness())

A harness names its `capabilities`; a point of the contract that needs one the connector
does not have is not in `applicable` (the synthetic connector has no system to fail and no
credentials). A connector to an external system has all of them, and its module asserts so.

The numbers in the function names are the points of the spec's list.
"""

from __future__ import annotations

import asyncio
import math
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from typing import Any, ClassVar

import pyarrow as pa
import pytest
from pydantic import ValidationError

from tabayyun.connectors import (
    BATCH_SCHEMA,
    QUALITIES,
    AuthError,
    Connector,
    ConnectorError,
    FetchedBatch,
    Limits,
    PointDescription,
    PointFailure,
    PointRef,
    RemotePoint,
    TargetRefusedError,
)

# (ts in ns, value or None for null, quality)
Row = tuple[int, float | None, str]
NETWORK, CREDENTIALS, SEARCH, DESCRIBE, PAGES = "network", "credentials", "search", "describe", "pages"
ALL = frozenset({NETWORK, CREDENTIALS, SEARCH, DESCRIBE, PAGES})


class Harness(ABC):
    """One connector, its fake system and what the system holds. A new one per check."""

    type: ClassVar[str]
    capabilities: ClassVar[frozenset[str]]
    # Points with observations in `window`, the first of which has more than one page of them
    # for `paged_connector`; and a point the system does not know.
    points: ClassVar[tuple[str, ...]]
    unknown_point: ClassVar[str]
    window: ClassVar[tuple[int, int]]
    empty_window: ClassVar[tuple[int, int]]
    search_query: ClassVar[str] = ""
    # Every credential value: none may appear in an error or a `repr`.
    secrets: ClassVar[tuple[str, ...]] = ()
    config: ClassVar[dict[str, Any]]
    credentials: ClassVar[dict[str, Any] | None] = None

    @abstractmethod
    def connector(self) -> Connector:
        """The connector against the healthy system."""

    @abstractmethod
    def expected(self, point: str, start_ns: int, end_ns: int) -> list[Row]:
        """What the system holds for `point` in `[start_ns, end_ns)`, in time order."""

    def paged_connector(self) -> Connector:
        """The connector with a page smaller than the first point's observations."""
        raise NotImplementedError

    def data_requests(self) -> int:
        """How many requests for observations the system has answered."""
        raise NotImplementedError

    def requests(self) -> int:
        """How many requests the system has got at all."""
        raise NotImplementedError

    def refused_connector(self) -> Connector:
        """The connector with a config whose host the network policy refuses."""
        raise NotImplementedError

    def refuse_credentials(self) -> None:
        """From now on the system refuses the credentials."""
        raise NotImplementedError

    def unreachable(self) -> None:
        """From now on the system cannot be reached."""
        raise NotImplementedError

    def server_error(self) -> None:
        """From now on the system answers with a server error."""
        raise NotImplementedError

    def throttle(self) -> None:
        """From now on the system answers that it is asked too often."""
        raise NotImplementedError

    def malformed(self) -> None:
        """From now on the system answers a success that is not in its format."""
        raise NotImplementedError


Check = Callable[[Harness], None]
CHECKS: list[Check] = []
_NEEDS: dict[str, frozenset[str]] = {}


def contract(*needs: str) -> Callable[[Check], Check]:
    """Register a point of the contract and the capabilities it needs."""

    def register(check: Check) -> Check:
        CHECKS.append(check)
        _NEEDS[check.__name__] = frozenset(needs)
        return check

    return register


def applicable(harness: type[Harness]) -> list[Check]:
    """The points of the contract a harness's capabilities allow."""
    return [c for c in CHECKS if _NEEDS[c.__name__] <= harness.capabilities]


def name(check: Check) -> str:
    """A check's test id."""
    return check.__name__


# Helpers


def refs(points: Sequence[str]) -> list[PointRef]:
    """A series per point, with ids that do not depend on the run."""
    return [PointRef(uuid.uuid5(uuid.NAMESPACE_URL, f"tabayyun-contract:{p}"), p) for p in points]


def collect(
    conn: Connector, points: Sequence[PointRef], window: tuple[int, int]
) -> tuple[dict[uuid.UUID, list[pa.Table]], list[PointFailure]]:
    """Everything one fetch call yields: the tables per series in order, and the failures."""

    async def go() -> list[FetchedBatch | PointFailure]:
        return [item async for item in conn.fetch(points, *window)]

    tables: dict[uuid.UUID, list[pa.Table]] = {}
    failures: list[PointFailure] = []
    for item in asyncio.run(go()):
        if isinstance(item, PointFailure):
            failures.append(item)
        else:
            assert isinstance(item, FetchedBatch)
            tables.setdefault(item.series_id, []).append(item.table)
    return tables, failures


def rows_of(tables: Sequence[pa.Table], window: tuple[int, int]) -> list[Row]:
    """The rows of one series' tables, each table and row held against the contract."""
    out: list[Row] = []
    last: int | None = None
    for table in tables:
        assert table.schema.equals(BATCH_SCHEMA), table.schema
        columns = (table.column(n).to_pylist() for n in ("ts", "value", "quality"))
        for ts, value, quality in zip(*columns, strict=True):
            assert window[0] <= ts < window[1], f"{ts} outside the window"
            assert last is None or ts > last, f"{ts} after {last}: not in time order, or twice"
            last = ts
            assert quality in QUALITIES, quality
            assert value is None or not math.isinf(value), "an infinite value"
            out.append((ts, None if value is None or math.isnan(value) else value, quality))
    return out


def same_rows(got: list[Row], want: list[Row]) -> None:
    """`got` is `want`: the same timestamps and qualities, the values to float precision."""
    assert [(r[0], r[2]) for r in got] == [(r[0], r[2]) for r in want]
    for (_, a, _), (_, b, _) in zip(got, want, strict=True):
        assert (a is None) == (b is None)
        assert a is None or b is None or a == pytest.approx(b, rel=1e-12, abs=1e-12)


def no_secret(h: Harness, text: str) -> None:
    """`text` holds no credential value."""
    for secret in h.secrets:
        assert secret not in text, "a credential value in a message or a repr"


def failing(h: Harness, conn: Connector, error: type[ConnectorError], *, retryable: bool) -> None:
    """`check` and `fetch` both raise `error` with `retryable`, without a credential in it."""
    for call in (conn.check, lambda: _drain(conn, refs(h.points[:1]), h.window)):
        with pytest.raises(error) as raised:
            asyncio.run(call())
        assert raised.value.retryable is retryable, str(raised.value)
        no_secret(h, str(raised.value))
        no_secret(h, repr(raised.value))


async def _drain(conn: Connector, points: Sequence[PointRef], window: tuple[int, int]) -> None:
    async for _ in conn.fetch(points, *window):
        pass


# 1. check


@contract()
def c01_check_succeeds_against_a_healthy_system(h: Harness) -> None:
    result = asyncio.run(h.connector().check())
    assert result is None or isinstance(result, dict)
    no_secret(h, repr(result))


@contract(NETWORK, CREDENTIALS)
def c01_refused_credentials_are_an_auth_error(h: Harness) -> None:
    conn = h.connector()
    h.refuse_credentials()
    failing(h, conn, AuthError, retryable=False)


@contract(NETWORK)
def c01_an_unreachable_system_is_retryable(h: Harness) -> None:
    conn = h.connector()
    h.unreachable()
    failing(h, conn, ConnectorError, retryable=True)


# 2. fetch


@contract()
def c02_fetch_yields_the_systems_rows_in_the_batch_schema(h: Harness) -> None:
    points = refs(h.points)
    tables, failures = collect(h.connector(), points, h.window)
    assert failures == []
    assert set(tables) == {p.series_id for p in points}
    for point in points:
        want = h.expected(point.external_id, *h.window)
        assert want, "the harness's window must hold observations of every point"
        same_rows(rows_of(tables[point.series_id], h.window), want)


@contract()
def c02_a_window_inside_the_data_keeps_its_bounds(h: Harness) -> None:
    """Start included, end excluded, also when neither falls on an observation's second."""
    start, end = h.window
    span = end - start
    window = (start + span // 3 + 1, start + 2 * span // 3 + 1)
    point = refs(h.points[:1])[0]
    tables, failures = collect(h.connector(), [point], window)
    assert failures == []
    same_rows(rows_of(tables.get(point.series_id, []), window), h.expected(point.external_id, *window))


# 3. empty window


@contract()
def c03_a_window_without_observations_yields_nothing(h: Harness) -> None:
    points = refs(h.points)
    tables, failures = collect(h.connector(), points, h.empty_window)
    assert failures == []
    assert sum(t.num_rows for ts in tables.values() for t in ts) == 0


# 4. unknown point


@contract()
def c04_an_unknown_point_is_one_failure_and_the_others_are_read(h: Harness) -> None:
    known = refs(h.points)
    [unknown] = refs([h.unknown_point])
    asked = [known[0], unknown, *known[1:]]
    tables, failures = collect(h.connector(), asked, h.window)
    assert [f.series_id for f in failures] == [unknown.series_id]
    assert failures[0].message
    no_secret(h, failures[0].message)
    assert unknown.series_id not in tables
    for point in known:
        same_rows(rows_of(tables[point.series_id], h.window), h.expected(point.external_id, *h.window))


# 5. errors


@contract(NETWORK)
def c05_a_server_error_is_retryable(h: Harness) -> None:
    conn = h.connector()
    h.server_error()
    failing(h, conn, ConnectorError, retryable=True)


@contract(NETWORK)
def c05_a_throttling_answer_is_retryable(h: Harness) -> None:
    conn = h.connector()
    h.throttle()
    failing(h, conn, ConnectorError, retryable=True)


@contract(NETWORK)
def c05_a_malformed_answer_is_not_retryable(h: Harness) -> None:
    conn = h.connector()
    h.malformed()
    failing(h, conn, ConnectorError, retryable=False)


# 6. pagination


@contract(PAGES)
def c06_more_than_one_page_is_read_completely(h: Harness) -> None:
    conn = h.paged_connector()
    point = refs(h.points[:1])[0]
    before = h.data_requests()
    tables, failures = collect(conn, [point], h.window)
    assert failures == []
    assert h.data_requests() - before > 1, "the harness's page must be smaller than the point's rows"
    same_rows(rows_of(tables[point.series_id], h.window), h.expected(point.external_id, *h.window))


@contract(PAGES)
def c06_pages_of_several_points_are_read_completely(h: Harness) -> None:
    conn = h.paged_connector()
    points = refs(h.points)
    tables, failures = collect(conn, points, h.window)
    assert failures == []
    for point in points:
        same_rows(rows_of(tables[point.series_id], h.window), h.expected(point.external_id, *h.window))


# 7. limits


@contract()
def c07_limits_are_within_the_configs(h: Harness) -> None:
    conn = h.connector()
    limits, config = conn.limits(), Limits.of(conn.config)
    assert 1 <= limits.max_points <= config.max_points
    assert 0 < limits.max_span_ns <= config.max_span_ns
    assert 0 < limits.requests_per_second <= config.requests_per_second
    assert limits.within(config) == limits


# 8. network policy


@contract(NETWORK)
def c08_a_refused_host_is_not_called(h: Harness) -> None:
    conn = h.refused_connector()
    failing(h, conn, TargetRefusedError, retryable=False)
    assert h.requests() == 0


# 9. search and describe


@contract(SEARCH)
def c09_search_returns_at_most_limit_points(h: Harness) -> None:
    conn = h.connector()
    found = asyncio.run(conn.search(h.search_query, 100))
    assert len(found) >= 2, "the harness's query must match at least two points"
    assert all(isinstance(p, RemotePoint) and p.external_id and p.name for p in found)
    assert len({p.external_id for p in found}) == len(found)
    one = asyncio.run(conn.search(h.search_query, 1))
    assert [p.external_id for p in one] == [found[0].external_id]


@contract(DESCRIBE)
def c09_describe_returns_one_description_per_point_in_order(h: Harness) -> None:
    asked = [*refs(h.points), *refs([h.unknown_point])]
    asked = [asked[-1], *asked[:-1]]
    described = asyncio.run(h.connector().describe(asked))
    assert all(isinstance(d, PointDescription) for d in described)
    assert [d.series_id for d in described] == [p.series_id for p in asked]
    assert described[0].metadata is None and described[0].error
    assert all(d.metadata is not None and d.error is None for d in described[1:])


# 10. config and credentials


@contract()
def c10_the_config_refuses_unknown_keys(h: Harness) -> None:
    model = h.connector().config_model
    model.model_validate(h.config)
    with pytest.raises(ValidationError) as raised:
        model.model_validate({**h.config, "no_such_key": 1})
    assert [e["type"] for e in raised.value.errors()] == ["extra_forbidden"]


@contract(CREDENTIALS)
def c10_the_credentials_refuse_unknown_keys_and_stay_out_of_repr(h: Harness) -> None:
    conn = h.connector()
    model = conn.credentials_model
    assert model is not None and h.credentials is not None and h.secrets
    with pytest.raises(ValidationError) as raised:
        model.model_validate({**h.credentials, "no_such_key": 1})
    # The error of a refused body names the key, never a submitted value.
    assert [e["type"] for e in raised.value.errors()] == ["extra_forbidden"]
    for text in (repr(conn), str(conn), repr(conn.config), repr(conn.credentials), str(conn.credentials)):
        no_secret(h, text)
