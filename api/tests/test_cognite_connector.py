"""The `cognite` connector against the fake CDF project (spec 092): the contract, the token and
its renewal, cursors per item, status codes, `Retry-After`, search and describe."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

import connector_contract as contract
from cognite_fake import (
    CDF_HOST,
    CLIENT_ID,
    CLIENT_SECRET,
    CONFIG,
    CREDENTIALS,
    FLOW,
    IDP_HOST,
    LEVEL,
    ROOT,
    RUNNING,
    STATE,
    TOKEN_URL,
    FakeCognite,
    net_policy,
    severity,
)
from connector_fakes import DAY0_NS, EMPTY_WINDOW, PUBLIC_IP, SECOND_NS, WINDOW, policy, refusing_policy
from tabayyun import connectors
from tabayyun.connectors import AuthError, Connector, ConnectorError, NetPolicy, TargetRefusedError
from tabayyun.connectors.cognite.config import CogniteConfig
from tabayyun.connectors.cognite.connector import quality_of

MS_NS = 1_000_000
QUALITY = ("good", "uncertain", "bad")


def build(fake: FakeCognite, credentials: Any = CREDENTIALS, policy_: Any = None, **config: Any) -> Connector:
    return connectors.build("cognite", {**CONFIG, **config}, credentials, policy_ or net_policy(fake))


def data_bodies(fake: FakeCognite) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in fake.requests if r.url.path.endswith("/timeseries/data/list")]


class CogniteHarness(contract.Harness):
    type = "cognite"
    capabilities = contract.ALL
    points = (FLOW, LEVEL, RUNNING)
    unknown_point = "plant:NOPE.PV"
    window = WINDOW
    empty_window = EMPTY_WINDOW
    search_query = "1"
    secrets = (CLIENT_ID, CLIENT_SECRET, "fake-token-1", "fake-token-2")
    config = CONFIG
    credentials = CREDENTIALS

    def __init__(self) -> None:
        self.fake = FakeCognite()

    def connector(self) -> Connector:
        return build(self.fake)

    def paged_connector(self) -> Connector:
        conn = build(self.fake)
        conn.page_rows = 500  # type: ignore[attr-defined]
        return conn

    def expected(self, point: str, start_ns: int, end_ns: int) -> list[contract.Row]:
        out: list[contract.Row] = []
        for p in self.fake.datapoints[point]:
            ts = p["timestamp"] * MS_NS
            if start_ns <= ts < end_ns:
                value = p.get("value")
                out.append((ts, value, "bad" if value is None else QUALITY[severity(p.get("status"))]))
        return out

    def data_requests(self) -> int:
        return self.fake.data_requests

    def requests(self) -> int:
        return len(self.fake.requests)

    def refused_connector(self) -> Connector:
        return build(self.fake, policy_=refusing_policy(self.fake.handler))

    def refuse_credentials(self) -> None:
        self.fake.token_fail = "invalid_client"
        self.fake.revoke()

    def unreachable(self) -> None:
        self.fake.down = True

    def server_error(self) -> None:
        self.fake.fail = "service_unavailable"

    def throttle(self) -> None:
        self.fake.fail = "too_many_requests"

    def malformed(self) -> None:
        self.fake.malformed = True


@pytest.mark.parametrize("check", contract.applicable(CogniteHarness), ids=contract.name)
def test_contract(check):
    harness = CogniteHarness()
    check(harness)
    assert harness.fake.problems == []


def test_every_point_of_the_contract_applies():
    assert contract.applicable(CogniteHarness) == contract.CHECKS
    cls = connectors.get("cognite")
    assert (
        cls is not None and cls.supports("search") and cls.supports("describe") and not cls.supports("write")
    )


# Config


def test_config_defaults_and_refusals():
    cfg = CogniteConfig.model_validate(CONFIG)
    assert cfg.effective_scopes == [f"https://{CDF_HOST}/.default"]
    custom = CogniteConfig.model_validate({**CONFIG, "scopes": ["api://cdf/.default", "extra"]})
    assert custom.effective_scopes == ["api://cdf/.default", "extra"]
    for bad in (
        {"base_url": "http://api.cognitedata.com"},
        {"base_url": "https://api.cognitedata.com/api/v1"},
        {"token_url": "http://login.example.com/token"},
        {"token_url": "https://user:pw@login.example.com/token"},
        {"project": "plant a"},
        {"project": "../other"},
        {"project": ""},
        {"scopes": []},
        {"scopes": ["two words"]},
    ):
        with pytest.raises(ValidationError):
            CogniteConfig.model_validate({**CONFIG, **bad})


# Token


def test_the_token_is_fetched_once_and_sent_as_a_bearer():
    fake = FakeCognite()
    conn = build(fake)
    assert asyncio.run(conn.check()) == {"project": "plant-a"}
    asyncio.run(conn.check())
    token_request, first, second = fake.requests
    assert token_request.headers["host"] == IDP_HOST and str(token_request.url).endswith("/oauth2/v2.0/token")
    form = httpx.QueryParams(token_request.content.decode())
    assert dict(form) == {
        "grant_type": "client_credentials",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "scope": f"https://{CDF_HOST}/.default",
    }
    # The secret goes to the identity provider only, in the body only.
    assert CLIENT_SECRET not in str(token_request.url) and "authorization" not in token_request.headers
    for request in (first, second):
        assert (
            request.headers["host"] == CDF_HOST and request.headers["authorization"] == "Bearer fake-token-1"
        )
        assert (request.url.path, request.url.params["limit"]) == (f"{ROOT}/timeseries", "1")
        assert CLIENT_SECRET not in request.content.decode() + str(request.url) + str(request.headers)
    assert fake.tokens_issued == 1 and fake.problems == []


def test_a_token_is_renewed_shortly_before_it_expires():
    fake = FakeCognite()
    conn = build(fake)
    now = [1000.0]
    conn._tokens._clock = lambda: now[0]  # type: ignore[attr-defined]  # noqa: SLF001
    asyncio.run(conn.check())
    now[0] += 3599 - 61
    asyncio.run(conn.check())
    assert fake.tokens_issued == 1
    now[0] += 2  # inside the last minute of the token's life
    asyncio.run(conn.check())
    assert fake.tokens_issued == 2
    assert [r.headers["authorization"] for r in fake.requests if r.headers["host"] == CDF_HOST] == [
        "Bearer fake-token-1",
        "Bearer fake-token-1",
        "Bearer fake-token-2",
    ]


@pytest.mark.parametrize("expires_in", [None, "soon", -5, True])
def test_a_token_without_a_lifetime_counts_for_five_minutes(expires_in):
    fake = FakeCognite()
    fake.expires_in = expires_in
    conn = build(fake)
    now = [0.0]
    conn._tokens._clock = lambda: now[0]  # type: ignore[attr-defined]  # noqa: SLF001
    asyncio.run(conn.check())
    now[0] = 239.0
    asyncio.run(conn.check())
    assert fake.tokens_issued == 1
    now[0] = 241.0
    asyncio.run(conn.check())
    assert fake.tokens_issued == 2


def test_a_401_after_expiry_gets_a_new_token_and_the_request_again():
    fake = FakeCognite()
    conn = build(fake)
    asyncio.run(conn.check())
    fake.revoke()
    [ref] = contract.refs([LEVEL])
    tables, failures = contract.collect(conn, [ref], WINDOW)
    assert failures == [] and sum(t.num_rows for t in tables[ref.series_id]) == 288
    assert fake.tokens_issued == 2
    data = [r for r in fake.requests if r.url.path.endswith("/data/list")]
    assert [r.headers["authorization"] for r in data] == ["Bearer fake-token-1", "Bearer fake-token-2"]


def test_a_second_401_is_an_auth_error():
    fake = FakeCognite()
    fake.fail = "unauthorized"
    conn = build(fake)
    with pytest.raises(AuthError, match="Cognite Data Fusion refused the token") as raised:
        asyncio.run(conn.check())
    assert raised.value.retryable is False
    # Two tokens were tried, each once.
    assert fake.tokens_issued == 2 and len([r for r in fake.requests if r.headers["host"] == CDF_HOST]) == 2
    assert "fake-token" not in str(raised.value)


def test_a_refused_client_names_the_oauth_error_and_nothing_else():
    fake = FakeCognite()
    fake.token_fail = "invalid_client"
    with pytest.raises(AuthError) as raised:
        asyncio.run(build(fake).check())
    assert str(raised.value) == "the identity provider refused the client credentials (invalid_client)"
    assert all(r.headers["host"] == IDP_HOST for r in fake.requests)


@pytest.mark.parametrize(("status", "retryable"), [(429, True), (500, True), (503, True)])
def test_a_token_endpoint_that_fails_is_retryable(status, retryable):
    fake = FakeCognite()
    fake.errors["idp_down"] = {"status": status, "body": {"error": "temporarily_unavailable"}}
    fake.token_fail = "idp_down"
    with pytest.raises(ConnectorError, match=f"the identity provider answered {status}") as raised:
        asyncio.run(build(fake).check())
    assert raised.value.retryable is retryable and not isinstance(raised.value, AuthError)


@pytest.mark.parametrize(
    "body", [{"token_type": "Bearer"}, {"access_token": "two words"}, {"access_token": 5}, []]
)
def test_a_token_answer_without_a_usable_token_is_not_retryable(body):
    fake = FakeCognite()
    fake.errors["odd"] = {"status": 200, "body": body}
    fake.token_fail = "odd"
    with pytest.raises(ConnectorError, match="answered without an access token") as raised:
        asyncio.run(build(fake).check())
    assert raised.value.retryable is False


def test_the_token_endpoint_is_under_the_network_policy_too():
    """CDF's host is allowed and the identity provider's is not: no token request, no CDF request."""
    fake = FakeCognite()

    async def resolve(host: str, port: int) -> list[str]:
        return [PUBLIC_IP] if host == CDF_HOST else ["10.0.0.7"]

    conn = build(fake, policy_=NetPolicy(resolver=resolve, transport=httpx.MockTransport(fake.handler)))
    with pytest.raises(TargetRefusedError, match=f"target not allowed: {IDP_HOST}"):
        asyncio.run(conn.check())
    assert fake.requests == []
    assert TOKEN_URL.startswith(f"https://{IDP_HOST}/")


def test_no_credentials_is_an_auth_error_without_a_request():
    fake = FakeCognite()
    with pytest.raises(AuthError, match="no credentials"):
        asyncio.run(build(fake, None).check())
    assert fake.requests == []


# Errors


@pytest.mark.parametrize(
    ("error", "kind", "retryable", "message"),
    [
        ("forbidden", AuthError, False, "Cognite Data Fusion denies this client the time series list"),
        (
            "too_many_requests",
            ConnectorError,
            True,
            "answered 429 for the time series list: Too many requests",
        ),
        ("service_unavailable", ConnectorError, True, "answered 503"),
        ("bad_request", ConnectorError, False, "answered 400 for the time series list: Sum of limits"),
    ],
)
def test_errors_by_status(error, kind, retryable, message):
    fake = FakeCognite()
    fake.fail = error
    with pytest.raises(kind, match=message) as raised:
        asyncio.run(build(fake).check())
    assert raised.value.retryable is retryable


def test_a_short_retry_after_is_waited_out_and_a_long_one_is_left_to_the_engine():
    fake = FakeCognite()
    answers: list[httpx.Response] = []
    waited: list[float] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == CDF_HOST and answers:
            fake.requests.append(request)
            return answers.pop(0)
        return fake.handler(request)

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    def throttled(retry_after: str) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": retry_after},
            json={"error": {"code": 429, "message": "Too many requests"}},
        )

    conn = build(fake, policy_=policy(flaky, [CDF_HOST, IDP_HOST]))
    conn._sender._sleep = sleep  # type: ignore[attr-defined]  # noqa: SLF001
    conn._sender._pacer._sleep = sleep  # type: ignore[attr-defined]  # noqa: SLF001
    # Twice "come back in 3 seconds": waited out, and the third attempt succeeds.
    answers[:] = [throttled("3"), throttled("3")]
    assert asyncio.run(conn.check()) == {"project": "plant-a"}
    assert waited.count(3.0) == 2
    # A third in a row is not waited for.
    waited.clear()
    answers[:] = [throttled("3"), throttled("3"), throttled("3")]
    with pytest.raises(ConnectorError, match="answered 429") as raised:
        asyncio.run(conn.check())
    assert raised.value.retryable is True and waited.count(3.0) == 2
    # "Come back in ten minutes" is the engine's to wait for.
    waited.clear()
    answers[:] = [throttled("600")]
    with pytest.raises(ConnectorError, match="answered 429"):
        asyncio.run(conn.check())
    assert 600.0 not in waited and answers == []


# Fetch


def test_the_datapoints_request():
    fake = FakeCognite()
    refs = contract.refs([FLOW, LEVEL])
    contract.collect(build(fake), refs, (WINDOW[0] + 1, WINDOW[1] - 1))
    [body] = data_bodies(fake)
    options = {"includeStatus": True, "ignoreBadDataPoints": False, "treatUncertainAsBad": False}
    assert body == {
        # The status options are fields of each item, not of the request.
        "items": [{"externalId": FLOW, **options}, {"externalId": LEVEL, **options}],
        # Whole milliseconds that enclose the window; the rows outside it are dropped.
        "start": WINDOW[0] // MS_NS,
        "end": WINDOW[1] // MS_NS,
        "limit": 50_000,
        "ignoreUnknownIds": True,
    }


def test_the_fake_loses_bad_and_uncertain_datapoints_without_the_status_options():
    """What CDF's defaults do, and why every item carries the three options: without them a
    request gets neither a status nor the bad and uncertain datapoints."""
    fake = FakeCognite()
    window = {"start": WINDOW[0] // MS_NS, "end": WINDOW[1] // MS_NS, "limit": 100_000}

    def ask(item: dict[str, Any], **top: Any) -> list[dict[str, Any]]:
        answer = fake._data({"items": [{"externalId": FLOW, **item}], **window, **top})  # noqa: SLF001
        [series] = answer.json()["items"]
        return series["datapoints"]

    plain = ask({})
    # Of 1440: 200 and 300 are bad, 100 and 500 uncertain (counted as bad by default).
    assert len(plain) == 1436 and not any("status" in p for p in plain)
    assert len(ask({"ignoreBadDataPoints": False})) == 1440
    kept = ask({"includeStatus": True, "ignoreBadDataPoints": False})
    assert sorted(p["status"]["symbol"] for p in kept if "status" in p) == ["Bad"] * 3 + [
        "BadSensorFailure",
        "GoodClamped",
    ]
    full = ask({"includeStatus": True, "ignoreBadDataPoints": False, "treatUncertainAsBad": False})
    assert sum(p.get("status", {}).get("symbol", "").startswith("Uncertain") for p in full) == 2
    # A top-level value is the default of an item that has none; the item's own wins.
    assert len(ask({}, ignoreBadDataPoints=False)) == 1440
    assert len(ask({"ignoreBadDataPoints": True}, ignoreBadDataPoints=False)) == 1436


def test_continuation_requests_carry_the_status_options_too():
    fake = FakeCognite()
    fake.max_page = 200
    [ref] = contract.refs([FLOW])
    tables, _ = contract.collect(build(fake), [ref], WINDOW)
    bodies = data_bodies(fake)
    assert len(bodies) == 8
    for body in bodies:
        assert not {"includeStatus", "ignoreBadDataPoints", "treatUncertainAsBad"} & set(body)
        [item] = body["items"]
        assert (item["includeStatus"], item["ignoreBadDataPoints"], item["treatUncertainAsBad"]) == (
            True,
            False,
            False,
        )
    # Every page kept its bad and uncertain datapoints: 100 and 500 uncertain, 200 and 300 bad.
    rows = contract.rows_of(tables[ref.series_id], WINDOW)
    assert len(rows) == 1440
    assert [q for _, _, q in rows].count("uncertain") == 2 and [q for _, _, q in rows].count("bad") == 2


def test_one_item_gets_the_whole_limit_and_101_points_go_in_two_requests():
    fake = FakeCognite()
    contract.collect(build(fake), contract.refs([FLOW]), WINDOW)
    assert data_bodies(fake)[0]["limit"] == 100_000
    assert build(fake, max_points=500).limits().max_points == 100
    fake = FakeCognite()
    refs = contract.refs([FLOW, *[f"plant:unknown-{n}" for n in range(100)]])
    tables, failures = contract.collect(build(fake), refs, WINDOW)
    # 100 items share the limit (1000 each): the flow's 1440 datapoints need a second page,
    # which goes out with the one point the first request had no room for.
    bodies = data_bodies(fake)
    assert [(len(b["items"]), b["limit"]) for b in bodies] == [(100, 1000), (2, 50_000)]
    assert "cursor" in bodies[1]["items"][0] and "cursor" not in bodies[1]["items"][1]
    assert len(failures) == 100 and sum(t.num_rows for t in tables[refs[0].series_id]) == 1440
    assert fake.problems == []


def test_cursors_are_followed_per_item():
    fake = FakeCognite()
    fake.max_page = 200
    refs = contract.refs([FLOW, LEVEL, RUNNING])
    tables, failures = contract.collect(build(fake), refs, WINDOW)
    assert failures == []
    assert [sum(t.num_rows for t in tables[r.series_id]) for r in refs] == [1440, 288, 144]
    bodies = data_bodies(fake)
    # 1440 = 8 pages for the flow, 288 = 2 for the level, 144 = 1 for the pump.
    assert [[i["externalId"] for i in b["items"]] for b in bodies] == [
        [FLOW, LEVEL, RUNNING],
        [FLOW, LEVEL],
        *[[FLOW]] * 6,
    ]
    assert all("cursor" not in i for i in bodies[0]["items"])
    assert all("cursor" in i for b in bodies[1:] for i in b["items"])
    # The limit is shared by the items of a request.
    assert [b["limit"] for b in bodies] == [33_333, 50_000, *[100_000] * 6]
    assert len(tables[refs[0].series_id]) == 8


def test_status_codes_become_qualities():
    fake = FakeCognite()
    [ref] = contract.refs([FLOW])
    tables, _ = contract.collect(build(fake), [ref], WINDOW)
    rows = contract.rows_of(tables[ref.series_id], WINDOW)
    by_minute = {(ts - DAY0_NS) // (60 * SECOND_NS): (value, quality) for ts, value, quality in rows}
    assert by_minute[0] == (50.0, "good")
    assert by_minute[100][1] == "uncertain"
    assert by_minute[200][1] == "bad" and by_minute[200][0] is not None
    # A bad datapoint without a value is a null.
    assert by_minute[300] == (None, "bad")
    # GoodClamped is good; a status with a symbol only goes by the symbol's beginning.
    assert by_minute[400][1] == "good" and by_minute[500][1] == "uncertain"
    assert len(rows) == 1440


@pytest.mark.parametrize(
    ("status", "quality"),
    [
        (None, "good"),
        ({"code": 0, "symbol": "Good"}, "good"),
        ({"code": 0x40000000}, "uncertain"),
        ({"code": 0x80000000}, "bad"),
        ({"code": 0xC0000000}, "bad"),
        ({"symbol": "BadNotConnected"}, "bad"),
        ({"symbol": "Good"}, "good"),
        ({"symbol": "Odd"}, "uncertain"),
        ({"code": "x"}, "uncertain"),
        ({"code": True}, "uncertain"),
        ("Bad", "uncertain"),
    ],
)
def test_quality_of(status, quality):
    assert quality_of(status) == quality


def test_values_that_are_no_numbers_are_nulls():
    fake = FakeCognite()
    start = WINDOW[0] // MS_NS
    fake.datapoints[LEVEL] = [
        {"timestamp": start, "value": 1},
        {"timestamp": start + 1, "value": "NaN", "status": {"code": 0x80000000, "symbol": "Bad"}},
        {"timestamp": start + 2, "value": None},
        {"timestamp": start + 3, "value": True},
        {"timestamp": start + 3, "value": 9.0},
        {"timestamp": start + 4, "value": 2.5},
    ]
    [ref] = contract.refs([LEVEL])
    tables, _ = contract.collect(build(fake), [ref], WINDOW)
    rows = contract.rows_of(tables[ref.series_id], WINDOW)
    assert [(ts - WINDOW[0], v, q) for ts, v, q in rows] == [
        (0, 1.0, "good"),
        (1 * MS_NS, None, "bad"),
        (2 * MS_NS, None, "bad"),
        # Two datapoints at one timestamp: the first is kept.
        (3 * MS_NS, None, "bad"),
        (4 * MS_NS, 2.5, "good"),
    ]


def test_a_string_time_series_and_an_unusable_id_are_point_failures():
    fake = FakeCognite()
    refs = contract.refs([STATE, LEVEL, "", "x" * 256])
    tables, failures = contract.collect(build(fake), refs, WINDOW)
    assert {f.series_id: f.message for f in failures} == {
        refs[0].series_id: f"a string time series: {STATE}",
        refs[2].series_id: "not a CDF external id",
        refs[3].series_id: "not a CDF external id",
    }
    assert set(tables) == {refs[1].series_id}
    assert [i["externalId"] for i in data_bodies(fake)[0]["items"]] == [STATE, LEVEL]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"items": [{"externalId": "another", "datapoints": []}]}, "a time series that was not asked for"),
        ({"items": [{"externalId": LEVEL}]}, "answered without datapoints"),
        ({"items": [{"externalId": LEVEL, "datapoints": [{"value": 1}]}]}, "a datapoint without a timestamp"),
        (
            {"items": [{"externalId": LEVEL, "datapoints": [], "nextCursor": "abc"}]},
            "a cursor that does not advance",
        ),
        ({"items": "none"}, "answered datapoints without items"),
        (
            {"items": [{"externalId": LEVEL, "datapoints": [{"timestamp": 2}, {"timestamp": 1}]}]},
            "out of time order",
        ),
    ],
)
def test_answers_that_make_no_sense_are_not_retryable(answer, message):
    fake = FakeCognite()

    def odd(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/data/list"):
            return httpx.Response(200, json=answer)
        return fake.handler(request)

    conn = build(fake, policy_=policy(odd, [CDF_HOST, IDP_HOST]))
    with pytest.raises(ConnectorError, match=message) as raised:
        contract.collect(conn, contract.refs([LEVEL]), (0, 10**18))
    assert raised.value.retryable is False


# Search and describe


def test_search_lists_numeric_time_series_with_an_external_id():
    fake = FakeCognite()
    conn = build(fake)
    found = asyncio.run(conn.search(" PMP301 ", 10))
    # The string time series and the one without an external id are left out.
    assert [(p.external_id, p.name, p.unit, p.description) for p in found] == [
        (RUNNING, "PMP301 running", None, None)
    ]
    [request] = [r for r in fake.requests if r.url.path.endswith("/timeseries/search")]
    assert json.loads(request.content) == {"search": {"query": "PMP301"}, "limit": 10}
    flow = asyncio.run(conn.search("inlet", 10))
    assert [(p.external_id, p.unit, p.description) for p in flow] == [(FLOW, "m3/h", "Inlet flow of unit 1")]
    # An empty query lists; the limit is CDF's 1000 at most.
    everything = asyncio.run(conn.search("", 5000))
    assert [p.external_id for p in everything] == [FLOW, LEVEL, RUNNING]
    assert fake.requests[-1].method == "GET" and fake.requests[-1].url.params["limit"] == "1000"


def test_describe_reads_unit_description_asset_and_metadata():
    fake = FakeCognite()
    refs = contract.refs([FLOW, RUNNING, "plant:NOPE.PV", LEVEL])
    described = asyncio.run(build(fake).describe(refs))
    flow, running, unknown, level = described
    assert (flow.metadata.unit, flow.metadata.description) == ("m3/h", "Inlet flow of unit 1")
    assert flow.metadata.extra == {
        "asset_id": 6191827428964450,
        "metadata": {"site": "Plant A", "source": "historian"},
    }
    assert running.metadata.unit is None and running.metadata.extra == {
        "asset_id": 6191827428964451,
        "metadata": {},
    }
    assert (unknown.metadata, unknown.error) == (None, "not found in CDF: plant:NOPE.PV")
    assert level.metadata.extra == {}
    [request] = [r for r in fake.requests if r.url.path.endswith("/timeseries/byids")]
    assert json.loads(request.content) == {
        "items": [{"externalId": e} for e in (FLOW, RUNNING, "plant:NOPE.PV", LEVEL)],
        "ignoreUnknownIds": True,
    }
