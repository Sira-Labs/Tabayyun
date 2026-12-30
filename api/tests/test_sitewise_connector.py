"""The `sitewise` connector against the fake SiteWise (spec 092): the contract, the signature of
every request, aliases and id pairs, `nextToken`, value types and the errors by name."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

import connector_contract as contract
from connector_fakes import DAY0_NS, EMPTY_WINDOW, SECOND_NS, WINDOW, policy, refusing_policy
from sitewise_fake import (
    ACCESS_KEY_ID,
    API_HOST,
    CONFIG,
    CREDENTIALS,
    DATA_HOST,
    ID_PAIR,
    PRESSURE,
    RUNNING,
    SECRET_ACCESS_KEY,
    SESSION_TOKEN,
    SPACED,
    STARTS,
    STATE,
    FakeSiteWise,
    net_policy,
)
from tabayyun import connectors
from tabayyun.connectors import AuthError, Connector, ConnectorError
from tabayyun.connectors.sitewise.config import SiteWiseConfig
from tabayyun.connectors.sitewise.connector import property_query

QUALITY = {"GOOD": "good", "UNCERTAIN": "uncertain", "BAD": "bad"}


def build(
    fake: FakeSiteWise, credentials: Any = CREDENTIALS, policy_: Any = None, **config: Any
) -> Connector:
    return connectors.build("sitewise", {**CONFIG, **config}, credentials, policy_ or net_policy(fake))


def history(fake: FakeSiteWise) -> list[httpx.Request]:
    return [r for r in fake.requests if r.url.path == "/properties/history"]


class SiteWiseHarness(contract.Harness):
    type = "sitewise"
    capabilities = frozenset({contract.NETWORK, contract.CREDENTIALS, contract.SEARCH, contract.PAGES})
    points = (PRESSURE, ID_PAIR, RUNNING, STARTS, SPACED)
    unknown_point = "/plant/pump9/pressure"
    window = WINDOW
    empty_window = EMPTY_WINDOW
    search_query = "/plant/pump1/"
    secrets = (ACCESS_KEY_ID, SECRET_ACCESS_KEY)
    config = CONFIG
    credentials = CREDENTIALS

    def __init__(self) -> None:
        self.fake = FakeSiteWise()

    def connector(self) -> Connector:
        return build(self.fake)

    def paged_connector(self) -> Connector:
        conn = build(self.fake)
        conn.page_rows = 500  # type: ignore[attr-defined]
        return conn

    def expected(self, point: str, start_ns: int, end_ns: int) -> list[contract.Row]:
        out: list[contract.Row] = []
        for item in self.fake.history[point]:
            ts = item["timestamp"]["timeInSeconds"] * SECOND_NS + item["timestamp"]["offsetInNanos"]
            if start_ns <= ts < end_ns:
                [value] = item["value"].values()
                out.append((ts, float(value), QUALITY[item["quality"]]))
        return out

    def data_requests(self) -> int:
        return self.fake.history_requests

    def requests(self) -> int:
        return len(self.fake.requests)

    def refused_connector(self) -> Connector:
        return build(self.fake, policy_=refusing_policy(self.fake.handler))

    def refuse_credentials(self) -> None:
        self.fake.fail = "invalid_signature"

    def unreachable(self) -> None:
        self.fake.down = True

    def server_error(self) -> None:
        self.fake.fail = "internal_failure"

    def throttle(self) -> None:
        self.fake.fail = "throttling"

    def malformed(self) -> None:
        self.fake.malformed = True


@pytest.mark.parametrize("check", contract.applicable(SiteWiseHarness), ids=contract.name)
def test_contract(check):
    harness = SiteWiseHarness()
    check(harness)
    # Every request of the contract carried a signature the fake could verify.
    assert harness.fake.problems == [] and harness.fake.refused == []


def test_every_point_of_the_contract_but_describe_applies():
    left_out = [c.__name__ for c in contract.CHECKS if c not in contract.applicable(SiteWiseHarness)]
    assert left_out == ["c09_describe_returns_one_description_per_point_in_order"]
    cls = connectors.get("sitewise")
    assert cls is not None and cls.supports("search")
    assert not cls.supports("describe") and not cls.supports("write")


# Config


def test_config_endpoints_and_refusals():
    cfg = SiteWiseConfig.model_validate({"region": "eu-central-1"})
    assert (cfg.api_endpoint, cfg.data_endpoint) == (f"https://{API_HOST}", f"https://{DATA_HOST}")
    assert cfg.requests_per_second == 10.0
    china = SiteWiseConfig.model_validate({"region": "cn-north-1"})
    assert china.data_endpoint == "https://data.iotsitewise.cn-north-1.amazonaws.com.cn"
    gov = SiteWiseConfig.model_validate({"region": "us-gov-west-1"})
    assert gov.api_endpoint == "https://api.iotsitewise.us-gov-west-1.amazonaws.com"
    vpc = SiteWiseConfig.model_validate(
        {
            "region": "eu-central-1",
            "data_endpoint_url": "https://vpce-0abc.data.iotsitewise.eu-central-1.vpce.amazonaws.com/",
        }
    )
    assert vpc.data_endpoint == "https://vpce-0abc.data.iotsitewise.eu-central-1.vpce.amazonaws.com"
    assert vpc.api_endpoint == f"https://{API_HOST}"
    for bad in (
        {"region": "eu-central-1.evil.example"},
        {"region": "EU-CENTRAL-1"},
        {"region": "eu"},
        {"region": "eu-central-1/"},
        {"region": "eu-central-1", "data_endpoint_url": "http://plain.example"},
        {"region": "eu-central-1", "api_endpoint_url": "https://user:pw@x.example"},
    ):
        with pytest.raises(ValidationError):
            SiteWiseConfig.model_validate(bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"access_key_id": "short", "secret_access_key": "x"},
        {"access_key_id": "AKIAIOSFODNN7EXAMPLE", "secret_access_key": "with space"},
        {"access_key_id": "AKIAIOSFODNN7EXAMPLE", "secret_access_key": "x", "session_token": "line\nbreak"},
        {"access_key_id": "AKIA/OSFODNN7EXAMPLE", "secret_access_key": "x"},
    ],
)
def test_credentials_that_cannot_be_a_key_are_refused(bad):
    cls = connectors.get("sitewise")
    assert cls is not None and cls.credentials_model is not None
    with pytest.raises(ValidationError):
        cls.credentials_model.model_validate(bad)


# Signature


def test_every_request_is_signed_for_its_endpoint_at_its_time():
    fake = FakeSiteWise()
    fake.now = datetime(2026, 9, 2, 8, 0, tzinfo=UTC)
    conn = build(fake)
    conn.now = lambda: datetime(2026, 9, 2, 8, 0, 30, tzinfo=UTC)  # type: ignore[attr-defined]
    assert asyncio.run(conn.check()) == {"region": "eu-central-1"}
    [ref] = contract.refs([SPACED])
    tables, failures = contract.collect(conn, [ref], WINDOW)
    assert failures == [] and sum(t.num_rows for t in tables[ref.series_id]) == 48
    listing, values = fake.requests
    assert (listing.headers["host"], listing.url.path, dict(listing.url.params)) == (
        API_HOST,
        "/timeseries/",
        {"maxResults": "1"},
    )
    assert (values.headers["host"], values.url.path) == (DATA_HOST, "/properties/history")
    for request in fake.requests:
        assert request.method == "GET" and request.headers["x-amz-date"] == "20260902T080030Z"
        assert request.headers["authorization"].startswith(
            f"AWS4-HMAC-SHA256 Credential={ACCESS_KEY_ID}/20260902/eu-central-1/iotsitewise/aws4_request, "
            "SignedHeaders=host;x-amz-date, Signature="
        )
        assert "x-amz-security-token" not in request.headers
        # The secret signs; it is never sent.
        assert SECRET_ACCESS_KEY not in str(request.url) + str(request.headers)
    # The alias went out percent-encoded, and the fake verified the signature over it.
    assert b"propertyAlias=%2Fsite%20b%2Ftank%202%2Flevel%20%25" in values.url.raw_path
    assert fake.refused == [] and fake.problems == []


def test_a_request_signed_at_another_time_is_refused_as_an_auth_error():
    fake = FakeSiteWise()
    fake.now = datetime(2026, 9, 2, 8, 0, tzinfo=UTC)
    conn = build(fake)
    conn.now = lambda: datetime(2026, 9, 2, 9, 0, tzinfo=UTC)  # type: ignore[attr-defined]
    with pytest.raises(AuthError, match=r"refused the credentials \(InvalidSignatureException\)"):
        asyncio.run(conn.check())
    assert fake.refused == ["invalid_signature"]


def test_a_session_token_is_sent_and_in_the_signature():
    fake = FakeSiteWise(session_token=SESSION_TOKEN)
    conn = build(fake, {**CREDENTIALS, "session_token": SESSION_TOKEN})
    asyncio.run(conn.check())
    [ref] = contract.refs([PRESSURE])
    tables, failures = contract.collect(conn, [ref], WINDOW)
    assert failures == [] and sum(t.num_rows for t in tables[ref.series_id]) == 1440
    assert fake.refused == []
    for request in fake.requests:
        assert request.headers["x-amz-security-token"] == SESSION_TOKEN
        assert "SignedHeaders=host;x-amz-date;x-amz-security-token," in request.headers["authorization"]
    # Without the token, or with another, the same key is refused.
    for credentials in (CREDENTIALS, {**CREDENTIALS, "session_token": "another-session-token"}):
        with pytest.raises(AuthError, match="UnrecognizedClientException") as raised:
            asyncio.run(build(fake, credentials).check())
        assert "another-session-token" not in str(raised.value)


def test_a_wrong_secret_is_an_invalid_signature_and_a_wrong_key_id_an_unrecognized_client():
    fake = FakeSiteWise()
    wrong_secret = {**CREDENTIALS, "secret_access_key": "not-the-secret-access-key"}
    with pytest.raises(AuthError, match="InvalidSignatureException") as raised:
        asyncio.run(build(fake, wrong_secret).check())
    assert raised.value.retryable is False
    with pytest.raises(AuthError, match="UnrecognizedClientException"):
        asyncio.run(build(fake, {**CREDENTIALS, "access_key_id": "WRONGKEYIDEXAMPLE"}).check())
    assert fake.refused == ["invalid_signature", "unrecognized_client"]


def test_no_credentials_is_an_auth_error_without_a_request():
    fake = FakeSiteWise()
    with pytest.raises(AuthError, match="no credentials"):
        asyncio.run(build(fake, None).check())
    assert fake.requests == []


def test_an_endpoint_override_is_the_host_that_is_called_and_signed():
    fake = FakeSiteWise()
    seen: list[httpx.Request] = []

    def vpc(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"TimeSeriesSummaries": []})

    host = "vpce-0abc.api.iotsitewise.eu-central-1.vpce.amazonaws.com"
    conn = build(fake, policy_=policy(vpc, [host]), api_endpoint_url=f"https://{host}")
    asyncio.run(conn.check())
    [request] = seen
    assert request.headers["host"] == host and fake.requests == []


# Errors


@pytest.mark.parametrize(
    ("error", "kind", "retryable", "message"),
    [
        ("access_denied", AuthError, False, r"refused the credentials \(AccessDeniedException\)"),
        ("expired_token", AuthError, False, r"refused the credentials \(ExpiredTokenException\)"),
        (
            "throttling",
            ConnectorError,
            True,
            "answered 429 ThrottlingException for the time series list: Rate exceeded",
        ),
        ("internal_failure", ConnectorError, True, "answered 500 InternalFailureException"),
        ("service_unavailable", ConnectorError, True, "answered 503 ServiceUnavailableException"),
        (
            "invalid_request",
            ConnectorError,
            False,
            "answered 400 InvalidRequestException for the time series list: 1 validation",
        ),
    ],
)
def test_errors_by_name(error, kind, retryable, message):
    fake = FakeSiteWise()
    fake.fail = error
    with pytest.raises(kind, match=message) as raised:
        asyncio.run(build(fake).check())
    assert raised.value.retryable is retryable
    # AWS names the caller's ARN in an access-denied answer; the message does not quote it.
    assert "arn:aws" not in str(raised.value)


@pytest.mark.parametrize(
    ("status", "headers", "body", "kind", "retryable"),
    [
        (
            400,
            {},
            {"__type": "com.amazonaws.iotsitewise#ThrottlingException", "message": "slow"},
            ConnectorError,
            True,
        ),
        (
            400,
            {"x-amzn-ErrorType": "ThrottlingException:http://internal.amazon.com/coral/"},
            {},
            ConnectorError,
            True,
        ),
        (403, {}, {"message": "Forbidden"}, AuthError, False),
        (401, {}, None, AuthError, False),
        (502, {}, None, ConnectorError, True),
        (418, {}, {"message": "odd"}, ConnectorError, False),
    ],
)
def test_the_error_name_comes_from_the_header_or_the_body(status, headers, body, kind, retryable):
    fake = FakeSiteWise()

    def answer(request: httpx.Request) -> httpx.Response:
        return (
            httpx.Response(status, headers=headers, json=body) if body is not None else httpx.Response(status)
        )

    with pytest.raises(kind) as raised:
        asyncio.run(build(fake, policy_=policy(answer, [API_HOST, DATA_HOST])).check())
    assert raised.value.retryable is retryable


# Fetch


def test_an_alias_and_an_id_pair_name_a_property():
    assert property_query(PRESSURE) == [("propertyAlias", PRESSURE)]
    assert property_query(ID_PAIR) == [
        ("assetId", "a1b2c3d4-5678-90ab-cdef-11111111aaaa"),
        ("propertyId", "a1b2c3d4-5678-90ab-cdef-22222222eeee"),
    ]
    # Anything that is not two UUIDs is an alias; an empty id or a control character names nothing.
    assert property_query("a1b2c3d4-5678-90ab-cdef-11111111aaaa/temp") == [
        ("propertyAlias", "a1b2c3d4-5678-90ab-cdef-11111111aaaa/temp")
    ]
    assert property_query("") is None and property_query("a\nb") is None and property_query("a\x7fb") is None
    # SiteWise's limit for an alias is 1000 characters.
    assert property_query("x" * 1000) == [("propertyAlias", "x" * 1000)]
    assert property_query("x" * 1001) is None
    fake = FakeSiteWise()
    refs = contract.refs([PRESSURE, ID_PAIR, ""])
    tables, failures = contract.collect(build(fake), refs, WINDOW)
    assert [(f.series_id, f.message) for f in failures] == [
        (refs[2].series_id, "neither a property alias nor assetId/propertyId")
    ]
    by_alias, by_ids = history(fake)
    assert by_alias.url.params["propertyAlias"] == PRESSURE and "assetId" not in by_alias.url.params
    assert (by_ids.url.params["assetId"], by_ids.url.params["propertyId"]) == tuple(ID_PAIR.split("/"))
    assert "propertyAlias" not in by_ids.url.params
    # offsetInNanos is part of the instant.
    assert tables[refs[1].series_id][0].column("ts")[0].as_py() == DAY0_NS + 250_000_000


def test_the_history_request():
    fake = FakeSiteWise()
    start, end = WINDOW[0] + 5 * SECOND_NS + 1, WINDOW[1] - 1
    contract.collect(build(fake), contract.refs([PRESSURE]), (start, end))
    [request] = history(fake)
    params = request.url.params
    # Seconds of Unix epoch time. The start is exclusive and the end inclusive: one second
    # before the second the window starts in, and the second its end falls in.
    assert params["startDate"] == str(WINDOW[0] // SECOND_NS + 4)
    assert params["endDate"] == str(WINDOW[1] // SECOND_NS)
    assert params["timeOrdering"] == "ASCENDING" and params["maxResults"] == "20000"
    # `qualities` takes one item; only without it does SiteWise answer all three.
    assert "qualities" not in params and "nextToken" not in params
    assert fake.problems == []


def test_the_fake_refuses_what_sitewise_refuses():
    """More than one quality, and dates that are not epoch seconds, are validation errors; one
    quality filters, and none returns every quality."""
    fake = FakeSiteWise()
    base = {"propertyAlias": PRESSURE, "startDate": str(DAY0_NS // SECOND_NS - 1), "endDate": "1788307200"}

    def ask(extra: list[tuple[str, str]], **replace: str) -> httpx.Response:
        return fake._history(httpx.QueryParams([*{**base, **replace}.items(), *extra]))  # noqa: SLF001

    assert ask([("qualities", "GOOD"), ("qualities", "BAD")]).status_code == 400
    assert ask([("qualities", "FINE")]).status_code == 400
    assert ask([], startDate="2026-09-01T00:00:00Z").status_code == 400
    assert ask([], endDate="soon").status_code == 400
    count = lambda r: len(r.json()["assetPropertyValueHistory"])  # noqa: E731
    assert count(ask([("maxResults", "20000")])) == 1440
    assert count(ask([("maxResults", "20000"), ("qualities", "GOOD")])) == 1438
    assert count(ask([("maxResults", "20000"), ("qualities", "BAD")])) == 1
    # Exclusive start, inclusive end.
    first = str(DAY0_NS // SECOND_NS)
    assert count(ask([], startDate=first, endDate=str(int(first) + 60))) == 1
    assert count(ask([], startDate=str(int(first) - 1), endDate=first)) == 1


def test_a_window_that_starts_and_ends_on_a_value_includes_the_first_and_not_the_last():
    fake = FakeSiteWise()
    [ref] = contract.refs([PRESSURE])
    window = (DAY0_NS + 60 * SECOND_NS, DAY0_NS + 180 * SECOND_NS)
    tables, _ = contract.collect(build(fake), [ref], window)
    assert [ts - DAY0_NS for ts, _, _ in contract.rows_of(tables[ref.series_id], window)] == [
        60 * SECOND_NS,
        120 * SECOND_NS,
    ]


def test_next_tokens_are_followed_and_survive_the_query_string():
    fake = FakeSiteWise()
    fake.max_page = 400
    [ref] = contract.refs([PRESSURE])
    tables, failures = contract.collect(build(fake), [ref], WINDOW)
    assert failures == [] and [t.num_rows for t in tables[ref.series_id]] == [400, 400, 400, 240]
    requests = history(fake)
    assert ["nextToken" in r.url.params for r in requests] == [False, True, True, True]
    # The tokens hold `+`, `/` and `=`; each came back as it was given, and was signed so.
    assert all(r.url.params["nextToken"].endswith("+/==") for r in requests[1:])
    assert len({r.url.params["nextToken"] for r in requests[1:]}) == 3
    assert fake.refused == [] and fake.problems == []


def test_boolean_and_integer_values_and_qualities():
    fake = FakeSiteWise()
    refs = contract.refs([RUNNING, STARTS, PRESSURE])
    tables, failures = contract.collect(build(fake), refs, WINDOW)
    assert failures == []
    running = contract.rows_of(tables[refs[0].series_id], WINDOW)
    assert {v for _, v, _ in running} == {0.0, 1.0} and len(running) == 144
    starts = contract.rows_of(tables[refs[1].series_id], WINDOW)
    assert all(v is not None and v == int(v) for _, v, _ in starts) and starts[0][1] == 100.0
    pressure = {
        (ts - DAY0_NS) // (60 * SECOND_NS): q
        for ts, _, q in contract.rows_of(tables[refs[2].series_id], WINDOW)
    }
    assert (pressure[0], pressure[100], pressure[200]) == ("good", "uncertain", "bad")


def test_a_string_property_and_an_unknown_one_are_point_failures():
    fake = FakeSiteWise()
    refs = contract.refs([STATE, PRESSURE, "/plant/pump9/pressure"])
    tables, failures = contract.collect(build(fake), refs, WINDOW)
    assert {f.series_id: f.message for f in failures} == {
        refs[0].series_id: f"a string property: {STATE}",
        refs[2].series_id: "/plant/pump9/pressure not found in SiteWise: Property alias not found.",
    }
    assert set(tables) == {refs[1].series_id}


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"assetPropertyValueHistory": "none"}, "answered without a value history"),
        ({}, "answered without a value history"),
        ({"assetPropertyValueHistory": [{"value": {"doubleValue": 1.0}}]}, "a value without a timestamp"),
        (
            {
                "assetPropertyValueHistory": [
                    {"value": {"doubleValue": 1.0}, "timestamp": {"timeInSeconds": "x"}}
                ]
            },
            "a value without a timestamp",
        ),
        (
            {
                "assetPropertyValueHistory": [
                    {"value": {"doubleValue": 1.0}, "timestamp": {"timeInSeconds": 20, "offsetInNanos": 0}},
                    {"value": {"doubleValue": 1.0}, "timestamp": {"timeInSeconds": 10, "offsetInNanos": 0}},
                ]
            },
            "out of time order",
        ),
    ],
)
def test_answers_that_make_no_sense_are_not_retryable(answer, message):
    fake = FakeSiteWise()

    def odd(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=answer)

    conn = build(fake, policy_=policy(odd, [API_HOST, DATA_HOST]))
    with pytest.raises(ConnectorError, match=message) as raised:
        contract.collect(conn, contract.refs([PRESSURE]), (0, 10**18))
    assert raised.value.retryable is False


def test_a_token_that_does_not_advance_ends_the_fetch():
    fake = FakeSiteWise()

    def stuck(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"assetPropertyValueHistory": [], "nextToken": "same"})

    conn = build(fake, policy_=policy(stuck, [API_HOST, DATA_HOST]))
    with pytest.raises(ConnectorError, match="a token that does not advance"):
        contract.collect(conn, contract.refs([PRESSURE]), WINDOW)


def test_a_value_without_a_number_is_a_null_and_an_unknown_quality_is_uncertain():
    fake = FakeSiteWise()
    second = DAY0_NS // SECOND_NS
    values = [
        {"value": {}, "timestamp": {"timeInSeconds": second, "offsetInNanos": 0}, "quality": "GOOD"},
        {"value": {"doubleValue": 2.0}, "timestamp": {"timeInSeconds": second + 1}, "quality": "ODD"},
        {"value": {"integerValue": 3}, "timestamp": {"timeInSeconds": second + 2, "offsetInNanos": 5}},
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"assetPropertyValueHistory": values})

    [ref] = contract.refs([PRESSURE])
    conn = build(fake, policy_=policy(answer, [API_HOST, DATA_HOST]))
    tables, _ = contract.collect(conn, [ref], WINDOW)
    assert [(ts - DAY0_NS, v, q) for ts, v, q in contract.rows_of(tables[ref.series_id], WINDOW)] == [
        (0, None, "bad"),
        (SECOND_NS, 2.0, "uncertain"),
        (2 * SECOND_NS + 5, 3.0, "good"),
    ]


def test_a_window_before_1970_asks_for_negative_seconds():
    fake = FakeSiteWise()
    contract.collect(build(fake), contract.refs([PRESSURE]), (-5 * SECOND_NS + 1, 1))
    [request] = history(fake)
    assert (request.url.params["startDate"], request.url.params["endDate"]) == ("-6", "1")
    assert fake.problems == []


# Search


def test_search_is_a_prefix_search_over_aliases():
    fake = FakeSiteWise()
    conn = build(fake)
    found = asyncio.run(conn.search(" /plant/pump1/ ", 10))
    # The string property is left out: there is nothing to check in it.
    assert [(p.external_id, p.name, p.description) for p in found] == [
        (PRESSURE, PRESSURE, "DOUBLE"),
        (RUNNING, RUNNING, "BOOLEAN"),
        (STARTS, STARTS, "INTEGER"),
    ]
    assert dict(fake.requests[-1].url.params) == {"maxResults": "10", "aliasPrefix": "/plant/pump1/"}
    # Not a search inside the alias.
    assert asyncio.run(conn.search("pump1", 10)) == []
    # An empty query lists everything, also a property without an alias, by its ids.
    everything = asyncio.run(conn.search("", 10))
    assert [p.external_id for p in everything] == [PRESSURE, RUNNING, STARTS, ID_PAIR, SPACED]
    assert "aliasPrefix" not in fake.requests[-1].url.params


def test_search_follows_next_tokens_up_to_the_limit():
    fake = FakeSiteWise()
    fake.list_page = 2
    conn = build(fake)
    found = asyncio.run(conn.search("", 4))
    assert [p.external_id for p in found] == [PRESSURE, RUNNING, STARTS, ID_PAIR]
    listing = [r for r in fake.requests if r.url.path == "/timeseries/"]
    # Page 1: two points. Page 2: one point and the string property. Page 3: one more.
    assert [r.url.params["maxResults"] for r in listing] == ["4", "2", "1"]
    assert ["nextToken" in r.url.params for r in listing] == [False, True, True]
    fake.requests.clear()
    assert len(asyncio.run(conn.search("", 500))) == 5
    assert fake.requests[0].url.params["maxResults"] == "250"
    assert fake.refused == []
