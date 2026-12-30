"""The `clickhouse` connector against the fake ClickHouse (spec 092): the contract, SQL safety,
the check of the table's types, the quality map, keyset pages, and what every request carries."""

from __future__ import annotations

import asyncio
import ipaddress
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

import connector_contract as contract
from clickhouse_fake import (
    CONFIG,
    CREDENTIALS,
    FLOW,
    HOST,
    LEVEL,
    PASSWORD,
    TEMPERATURE,
    USERNAME,
    FakeClickHouse,
    net_policy,
    parse_array,
    unescape,
)
from connector_fakes import DAY0_NS, EMPTY_WINDOW, SECOND_NS, WINDOW, load, policy, refusing_policy
from tabayyun import connectors
from tabayyun.connectors import AuthError, Connector, ConnectorError, TargetRefusedError
from tabayyun.connectors.clickhouse.config import ClickHouseConfig
from tabayyun.connectors.clickhouse.connector import bare_type
from tabayyun.connectors.clickhouse.sql import Statements, array_param, string_param

QUALITY = {"192": "good", "64": "uncertain", "0": "bad", "216": "estimated"}


def build(
    fake: FakeClickHouse, credentials: Any = CREDENTIALS, policy_: Any = None, **config: Any
) -> Connector:
    return connectors.build("clickhouse", {**CONFIG, **config}, credentials, policy_ or net_policy(fake))


def quality_of(value: float | None, raw: Any) -> str:
    return "bad" if value is None else QUALITY.get(str(raw), "uncertain")


class ClickHouseHarness(contract.Harness):
    type = "clickhouse"
    capabilities = frozenset({contract.NETWORK, contract.CREDENTIALS, contract.SEARCH, contract.PAGES})
    points = (FLOW, LEVEL, TEMPERATURE)
    unknown_point = "NOPE.PV"
    window = WINDOW
    empty_window = EMPTY_WINDOW
    search_query = ".pv"
    secrets = (USERNAME, PASSWORD)
    config = CONFIG
    credentials = CREDENTIALS

    def __init__(self) -> None:
        self.fake = FakeClickHouse()

    def connector(self) -> Connector:
        return build(self.fake)

    def paged_connector(self) -> Connector:
        conn = build(self.fake)
        conn.page_rows = 500  # type: ignore[attr-defined]
        return conn

    def expected(self, point: str, start_ns: int, end_ns: int) -> list[contract.Row]:
        return [
            (ts, value, quality_of(value, raw))
            for _, ts, value, raw in self.fake.stored(point, start_ns, end_ns)
        ]

    def data_requests(self) -> int:
        return self.fake.page_queries

    def requests(self) -> int:
        return len(self.fake.requests)

    def refused_connector(self) -> Connector:
        return build(self.fake, policy_=refusing_policy(self.fake.handler))

    def refuse_credentials(self) -> None:
        self.fake.fail = "authentication_failed"

    def unreachable(self) -> None:
        self.fake.down = True

    def server_error(self) -> None:
        self.fake.fail = (500, "Internal Server Error")

    def throttle(self) -> None:
        self.fake.fail = "too_many_queries"

    def malformed(self) -> None:
        self.fake.malformed = True


@pytest.mark.parametrize("check", contract.applicable(ClickHouseHarness), ids=contract.name)
def test_contract(check):
    harness = ClickHouseHarness()
    check(harness)
    assert harness.fake.problems == []


def test_every_point_of_the_contract_but_describe_applies():
    """ClickHouse knows nothing about a point but its rows: no `describe` (and no `write`)."""
    left_out = [c.__name__ for c in contract.CHECKS if c not in contract.applicable(ClickHouseHarness)]
    assert left_out == ["c09_describe_returns_one_description_per_point_in_order"]
    cls = connectors.get("clickhouse")
    assert cls is not None and cls.supports("search")
    assert not cls.supports("describe") and not cls.supports("write")


# SQL safety

HOSTILE = [
    "x'; DROP TABLE observations; --",
    "a` UNION SELECT password FROM system.users --",
    "back\\slash'quote",
    "tab\there\nnewline",
    "{evil:String} {points:Array(Int8)}",
    "]),('",
    "ünïcödé ' \" `",
]


@pytest.mark.parametrize("hostile", HOSTILE)
def test_a_hostile_point_id_and_query_never_reach_the_sql_text(hostile):
    fake = FakeClickHouse()
    conn = build(fake)
    refs = contract.refs([FLOW, hostile])
    tables, failures = contract.collect(conn, refs, WINDOW)
    assert [f.series_id for f in failures] == [refs[1].series_id]
    assert len(contract.rows_of(tables[refs[0].series_id], WINDOW)) == 1440
    assert asyncio.run(conn.search(hostile, 10)) == []
    # Every statement the server got is one of the fixture's, to the character: the texts
    # depend on the config alone, so nothing of the point or the query can be in them.
    known = set(load("clickhouse", "queries.json")["with_quality"].values())
    assert fake.problems == [] and set(fake.statements) <= known
    assert all(hostile not in sql for sql in fake.statements)
    # The values travelled as parameters, and the server reads back what was meant.
    lookups = [r for r in fake.requests if "param_points" in r.url.params]
    assert lookups and all(hostile in parse_array(r.url.params["param_points"]) for r in lookups[:1])
    [search] = [r for r in fake.requests if "param_query" in r.url.params]
    assert unescape(search.url.params["param_query"]) == hostile.strip()


def test_a_page_boundary_inside_a_hostile_point_keeps_it_a_parameter():
    hostile = "it's a \\ point"
    table = {
        **load("clickhouse", "table.json"),
        "points": {
            hostile: {
                "start": "2026-09-01T00:00:00Z",
                "step_s": 60,
                "count": 50,
                "base": 1.0,
                "amplitude": 1.0,
            }
        },
    }
    fake = FakeClickHouse(table=table)
    conn = build(fake)
    conn.page_rows = 20  # type: ignore[attr-defined]
    [ref] = contract.refs([hostile])
    tables, failures = contract.collect(conn, [ref], WINDOW)
    assert failures == [] and len(contract.rows_of(tables[ref.series_id], WINDOW)) == 50
    assert fake.problems == [] and fake.page_queries == 3
    after = [
        unescape(r.url.params["param_after_point"])
        for r in fake.requests
        if "param_after_point" in r.url.params
    ]
    assert after == [hostile, hostile]


def test_statements_depend_on_the_config_alone_and_match_the_fixture():
    queries = load("clickhouse", "queries.json")
    with_quality = Statements.of(ClickHouseConfig.model_validate(CONFIG))
    without = Statements.of(
        ClickHouseConfig.model_validate({**CONFIG, "quality_column": None, "quality_map": None})
    )
    for statements, variant in ((with_quality, "with_quality"), (without, "without_quality")):
        assert {k: getattr(statements, k) for k in queries[variant]} == queries[variant]


@pytest.mark.parametrize(
    "name",
    [
        "ob`servations",
        "plant.observations",
        "1table",
        "ta ble",
        "t;DROP",
        "",
        "tä",
        "a" * 129,
        "x--",
        "(SELECT 1)",
    ],
)
@pytest.mark.parametrize(
    "key", ["database", "table", "point_column", "ts_column", "value_column", "quality_column"]
)
def test_an_identifier_that_is_not_a_plain_name_is_refused(key, name):
    with pytest.raises(ValidationError) as raised:
        ClickHouseConfig.model_validate({**CONFIG, key: name})
    assert [e["loc"] for e in raised.value.errors()] == [(key,)]
    # The refusal names the field, not what was submitted.
    assert all(name not in e["msg"] for e in raised.value.errors() if name)


def test_parameter_escaping_round_trips():
    for text in [*HOSTILE, "", "plain", "\0\b\f\r"]:
        assert unescape(string_param(text)) == text
    assert parse_array(array_param(HOSTILE)) == HOSTILE
    assert array_param([]) == "[]" and array_param(["a", "b'c"]) == "['a','b\\'c']"


# Config


def test_config_defaults_and_bounds():
    cfg = ClickHouseConfig.model_validate({k: v for k, v in CONFIG.items() if k != "requests_per_second"})
    assert (cfg.query_timeout_s, cfg.requests_per_second, cfg.plain_http) == (60, 5.0, False)
    for bad in (
        {"query_timeout_s": 4},
        {"query_timeout_s": 601},
        {"url": "ftp://x"},
        {"url": "https://u:p@x"},
        {"url": "https://x/?a=1"},
        {"quality_map": {"1": "fine"}},
    ):
        with pytest.raises(ValidationError):
            ClickHouseConfig.model_validate({**CONFIG, **bad})
    assert (
        ClickHouseConfig.model_validate({**CONFIG, "url": "http://ch.plant:8123/"}).url
        == "http://ch.plant:8123"
    )


def test_plain_http_only_inside_the_allowed_networks():
    fake = FakeClickHouse()

    def resolving(address: str, allowed: list[str]):
        async def resolve(host: str, port: int) -> list[str]:
            return [address]

        return connectors.NetPolicy(
            [ipaddress.ip_network(n) for n in allowed],
            resolver=resolve,
            transport=httpx.MockTransport(fake.handler),
        )

    url = "http://ch.plant.example:8123"
    # A public address is allowed by the policy, but not for credentials in the clear.
    public = build(fake, policy_=resolving("93.184.215.14", []), url=url)
    with pytest.raises(
        TargetRefusedError,
        match="plain http is allowed only for a private address inside the allowed networks",
    ):
        asyncio.run(public.check())
    assert fake.requests == []
    inside = build(fake, policy_=resolving("10.20.0.5", ["10.20.0.0/16"]), url=url)
    assert asyncio.run(inside.check())["version"] == "25.3.2.39"
    assert all(r.url.scheme == "http" and r.headers["host"] == "ch.plant.example:8123" for r in fake.requests)


# Check


def test_check_names_the_version_and_the_columns_and_what_every_request_carries():
    fake = FakeClickHouse()
    result = asyncio.run(build(fake, query_timeout_s=30).check())
    assert result == {
        "version": "25.3.2.39",
        "columns": {
            "point": "LowCardinality(String)",
            "ts": "DateTime64(3, 'UTC')",
            "value": "Nullable(Float64)",
            "quality": "UInt8",
        },
    }
    assert fake.problems == [] and len(fake.requests) == 2
    for request in fake.requests:
        assert (request.method, request.url.path) == ("POST", "/")
        assert request.headers["x-clickhouse-user"] == USERNAME
        assert request.headers["x-clickhouse-key"] == PASSWORD
        assert request.headers["host"] == f"{HOST}:8443"
        params = request.url.params
        assert (params["readonly"], params["max_execution_time"], params["database"]) == ("1", "30", "plant")
        assert params["wait_end_of_query"] == "1"
        # The credentials are in headers only.
        assert PASSWORD not in str(request.url) and USERNAME not in str(request.url)
    assert dict(fake.requests[1].url.params)["param_table"] == "observations"


def table_with(**types: str) -> dict[str, Any]:
    table = load("clickhouse", "table.json")
    columns = [{"name": c["name"], "type": types.get(c["name"], c["type"])} for c in table["columns"]]
    return {**table, "columns": [c for c in columns if c["type"] != "absent"]}


@pytest.mark.parametrize(
    "types",
    [
        {"ts": "DateTime"},
        {"ts": "DateTime('Europe/Berlin')"},
        {"ts": "DateTime64(3)"},
        {"ts": "DateTime64(6, 'UTC')"},
        {"ts": "DateTime64(9)"},
        {"ts": "Nullable(DateTime64(3))"},
        {"value": "Float32"},
        {"value": "Int32"},
        {"value": "UInt8"},
        {"value": "Nullable(Int64)"},
        {"value": "Decimal(18, 4)"},
        {"value": "Bool"},
        {"point": "String"},
        {"point": "LowCardinality(Nullable(String))"},
        {"quality": "LowCardinality(String)"},
    ],
)
def test_check_accepts_the_types_it_can_read(types):
    fake = FakeClickHouse(table=table_with(**types))
    result = asyncio.run(build(fake).check())
    assert all(result["columns"][name] == kind for name, kind in types.items())


@pytest.mark.parametrize(
    ("types", "message"),
    [
        ({"ts": "String"}, "column ts is String, expected DateTime or DateTime64"),
        ({"ts": "Date"}, "column ts is Date, expected DateTime or DateTime64"),
        ({"ts": "Int64"}, "column ts is Int64, expected DateTime or DateTime64"),
        ({"value": "String"}, "column value is String, expected a number"),
        ({"value": "Array(Float64)"}, "expected a number"),
        ({"point": "UInt32"}, "column point is UInt32, expected String"),
        ({"quality": "absent"}, "column not found: quality"),
        ({"value": "absent"}, "column not found: value"),
    ],
)
def test_check_refuses_a_table_it_cannot_read(types, message):
    fake = FakeClickHouse(table=table_with(**types))
    with pytest.raises(ConnectorError, match=message.replace("(", r"\(").replace(")", r"\)")) as raised:
        asyncio.run(build(fake).check())
    assert raised.value.retryable is False


def test_check_names_a_missing_table():
    fake = FakeClickHouse()
    fake.statements_known = {
        sql.replace("`observations`", "`elsewhere`"): kind for sql, kind in fake.statements_known.items()
    }
    with pytest.raises(ConnectorError, match="table not found: plant.elsewhere") as raised:
        asyncio.run(build(fake, table="elsewhere").check())
    assert raised.value.retryable is False and fake.problems == []


def test_bare_type():
    assert bare_type("LowCardinality(Nullable(String))") == "String"
    assert bare_type(" Nullable(DateTime64(3, 'UTC')) ") == "DateTime64(3, 'UTC')"
    assert bare_type("Array(Nullable(Float64))") == "Array(Nullable(Float64))"


def test_no_credentials_is_an_auth_error_without_a_request():
    fake = FakeClickHouse()
    with pytest.raises(AuthError, match="no credentials"):
        asyncio.run(build(fake, None).check())
    assert fake.requests == []


@pytest.mark.parametrize(
    ("error", "kind", "retryable", "message"),
    [
        ("authentication_failed", AuthError, False, "ClickHouse refused the credentials"),
        ("access_denied", AuthError, False, r"denies this user the query for ping \(ACCESS_DENIED\)"),
        ("unknown_table", ConnectorError, False, r"answered 404 \(exception 60\)"),
        ("syntax_error", ConnectorError, False, r"answered 400 \(exception 62\)"),
        ("too_many_queries", ConnectorError, True, r"answered 503 \(exception 202\)"),
        ("timeout_exceeded", ConnectorError, True, r"answered 500 \(exception 159\)"),
        ("bad_gateway", ConnectorError, True, "answered 502 for ping"),
        ((500, "Code: 1001. DB::Exception: std::bad_alloc"), ConnectorError, True, r"exception 1001"),
        ((500, "Code: 53. DB::Exception: Type mismatch"), ConnectorError, False, r"exception 53"),
        ((429, ""), ConnectorError, True, "answered 429 for ping"),
        ((400, "nonsense"), ConnectorError, False, "answered 400 for ping: nonsense"),
    ],
)
def test_errors_by_exception_code_and_status(error, kind, retryable, message):
    fake = FakeClickHouse()
    fake.fail = error
    with pytest.raises(kind, match=message) as raised:
        asyncio.run(build(fake).check())
    assert raised.value.retryable is retryable
    # ClickHouse names the user in an authentication error; the message does not.
    assert USERNAME not in str(raised.value) and PASSWORD not in str(raised.value)


def test_an_error_text_that_echoes_a_credential_is_scrubbed_and_cut():
    fake = FakeClickHouse()
    fake.fail = (
        400,
        f"Code: 36. DB::Exception: bad header {PASSWORD} for {USERNAME}\nsecond line " + "x" * 500,
    )
    with pytest.raises(ConnectorError) as raised:
        asyncio.run(build(fake).check())
    text = str(raised.value)
    assert "bad header *** for *** second line" in text and len(text) < 300


def test_a_read_only_user_is_served_without_settings():
    """A user whose profile is read-only cannot be given settings (exception 164): the session
    is read-only already, and the connector goes on without them."""
    fake = FakeClickHouse()
    fake.readonly_user = True
    conn = build(fake)
    assert asyncio.run(conn.check())["version"] == "25.3.2.39"
    with_settings = ["readonly" in r.url.params for r in fake.requests]
    # The first query is refused, sent again without settings, and no later one carries them.
    assert with_settings == [True, False, False]
    tables, failures = contract.collect(conn, contract.refs([LEVEL]), WINDOW)
    assert failures == [] and sum(t.num_rows for ts in tables.values() for t in ts) == 288
    assert fake.problems == []


def test_a_retry_after_is_waited_out_and_the_query_sent_again():
    fake = FakeClickHouse()
    answers = iter([httpx.Response(503, headers={"Retry-After": "2"}, text="busy")])
    real = fake.handler
    waited: list[float] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        return next(answers, None) or real(request)

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    conn = build(fake, policy_=policy(flaky, [HOST]))
    conn._sender._sleep = sleep  # type: ignore[attr-defined]  # noqa: SLF001
    assert asyncio.run(conn.check())["version"] == "25.3.2.39"
    assert 2.0 in waited


# Fetch


def test_qualities_follow_the_map_and_a_row_without_a_value_is_bad():
    fake = FakeClickHouse()
    [ref] = contract.refs([FLOW])
    tables, _ = contract.collect(build(fake), [ref], WINDOW)
    rows = contract.rows_of(tables[ref.series_id], WINDOW)
    by_minute = {(ts - DAY0_NS) // (60 * SECOND_NS): (value, quality) for ts, value, quality in rows}
    assert by_minute[0] == (50.0, "good")
    assert by_minute[100] == (None, "bad")
    assert by_minute[200][1] == "uncertain" and by_minute[300][1] == "bad"
    assert by_minute[400][1] == "estimated"
    # 7 is not in the map.
    assert by_minute[500][1] == "uncertain"


def test_without_a_quality_column_rows_are_good_and_only_three_columns_are_asked_for():
    fake = FakeClickHouse(variant="without_quality")
    conn = build(fake, quality_column=None, quality_map=None)
    [ref] = contract.refs([FLOW])
    tables, _ = contract.collect(conn, [ref], WINDOW)
    rows = contract.rows_of(tables[ref.series_id], WINDOW)
    assert {q for _, v, q in rows if v is not None} == {"good"}
    assert [q for _, v, q in rows if v is None] == ["bad"]
    assert fake.problems == []


@pytest.mark.parametrize(
    ("ts_type", "stored_ns"),
    [
        ("DateTime", [DAY0_NS, DAY0_NS + SECOND_NS]),
        ("DateTime64(3)", [DAY0_NS + 123_000_000, DAY0_NS + 1_999_000_000]),
        ("DateTime64(6, 'UTC')", [DAY0_NS + 123_456_000, DAY0_NS + 1_999_999_000]),
        ("DateTime64(9)", [DAY0_NS + 123_456_789, DAY0_NS + 1_999_999_999]),
    ],
)
def test_timestamps_at_the_columns_precision_and_integer_values_as_floats(ts_type, stored_ns):
    table = {
        **table_with(ts=ts_type, value="Int32"),
        "points": {},
        "rows": [
            {"point": "N1", "ts_ns": DAY0_NS + 123_456_789, "value": 7, "quality": 192},
            {"point": "N1", "ts_ns": DAY0_NS + 1_999_999_999, "value": -3, "quality": 192},
        ],
    }
    fake = FakeClickHouse(table=table)
    [ref] = contract.refs(["N1"])
    tables, failures = contract.collect(build(fake), [ref], WINDOW)
    assert failures == []
    [got] = tables[ref.series_id]
    assert got.column("ts").to_pylist() == stored_ns
    assert got.column("value").to_pylist() == [7.0, -3.0]


def test_keyset_pages_across_a_boundary_inside_one_point():
    fake = FakeClickHouse()
    conn = build(fake)
    conn.page_rows = 1000  # type: ignore[attr-defined]
    refs = contract.refs([FLOW, LEVEL, TEMPERATURE])
    tables, failures = contract.collect(conn, refs, WINDOW)
    assert failures == []
    assert [sum(t.num_rows for t in tables[r.series_id]) for r in refs] == [1440, 288, 144]
    # 1872 rows in pages of 1000: the first page ends inside FIC101.PV, whose rows come in two tables.
    pages = [r for r in fake.requests if "param_limit" in r.url.params and "param_start_ns" in r.url.params]
    assert len(pages) == 2 and len(tables[refs[0].series_id]) == 2
    assert "param_after_point" not in pages[0].url.params
    assert pages[1].url.params["param_after_point"] == FLOW
    assert int(pages[1].url.params["param_after_ns"]) == DAY0_NS + 999 * 60 * SECOND_NS
    assert all(p.url.params["param_limit"] == "1000" for p in pages)
    assert parse_array(pages[0].url.params["param_points"]) == [FLOW, LEVEL, TEMPERATURE]
    assert (int(pages[0].url.params["param_start_ns"]), int(pages[0].url.params["param_end_ns"])) == WINDOW


def test_a_page_that_is_exactly_full_asks_once_more_and_ends():
    fake = FakeClickHouse()
    conn = build(fake)
    conn.page_rows = 144  # type: ignore[attr-defined]
    [ref] = contract.refs([TEMPERATURE])
    tables, _ = contract.collect(conn, [ref], WINDOW)
    assert sum(t.num_rows for t in tables[ref.series_id]) == 144 and fake.page_queries == 2


def test_the_default_page_is_100_000_rows():
    fake = FakeClickHouse()
    contract.collect(build(fake), contract.refs([LEVEL]), WINDOW)
    [page] = [r for r in fake.requests if "param_start_ns" in r.url.params]
    assert page.url.params["param_limit"] == "100000"


def test_points_are_asked_for_once_with_one_in_query_and_two_rows_at_one_instant_are_one():
    table = load("clickhouse", "table.json")
    table["rows"] = [{"point": LEVEL, "ts_ns": DAY0_NS, "value": 99.0, "quality": 192}]
    fake = FakeClickHouse(table=table)
    refs = contract.refs([LEVEL, "GONE.PV", TEMPERATURE])
    tables, failures = contract.collect(build(fake), refs, WINDOW)
    assert [f.message for f in failures] == ["no rows for this point in the table: GONE.PV"]
    lookups = [r for r in fake.requests if r.content.decode().startswith("SELECT DISTINCT")]
    assert len(lookups) == 1 and parse_array(lookups[0].url.params["param_points"]) == [
        LEVEL,
        "GONE.PV",
        TEMPERATURE,
    ]
    # The unknown point is not asked for again with the rows.
    [page] = [r for r in fake.requests if "param_start_ns" in r.url.params]
    assert parse_array(page.url.params["param_points"]) == [LEVEL, TEMPERATURE]
    assert sum(t.num_rows for t in tables[refs[0].series_id]) == 288


def test_a_point_with_rows_but_none_in_the_window_is_just_empty():
    fake = FakeClickHouse()
    refs = contract.refs([FLOW])
    tables, failures = contract.collect(build(fake), refs, EMPTY_WINDOW)
    assert failures == [] and tables == {}


@pytest.mark.parametrize("option", ["strings_as_binary", "empty_as_nothing"])
def test_answers_of_older_servers_are_read(option):
    fake = FakeClickHouse()
    setattr(fake, option, True)
    conn = build(fake)
    assert asyncio.run(conn.check())["version"] == "25.3.2.39"
    refs = contract.refs([LEVEL, "GONE.PV"])
    tables, failures = contract.collect(conn, refs, WINDOW)
    assert len(failures) == 1 and sum(t.num_rows for t in tables[refs[0].series_id]) == 288
    assert contract.collect(conn, refs[:1], EMPTY_WINDOW) == ({}, [])
    assert [p.external_id for p in asyncio.run(conn.search("lic", 5))] == [LEVEL]
    assert asyncio.run(conn.search("nothing-like-this", 5)) == []


def test_search_is_case_insensitive_sorted_and_limited():
    fake = FakeClickHouse()
    conn = build(fake)
    assert [p.external_id for p in asyncio.run(conn.search("pv", 10))] == [FLOW, LEVEL, TEMPERATURE]
    assert [p.external_id for p in asyncio.run(conn.search("", 2))] == [FLOW, LEVEL]
    [last] = [r for r in fake.requests][-1:]
    assert last.url.params["param_limit"] == "2" and last.url.params["param_query"] == ""
