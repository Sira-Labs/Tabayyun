"""What the HTTP connectors of spec 092 share: `Retry-After`, error excerpts, the sender's
mapping of transport failures, the row collector, and plain http inside allowed networks only."""

from __future__ import annotations

import asyncio
import ipaddress
import math
import ssl
from datetime import UTC, datetime

import httpx
import pytest

from tabayyun.connectors import BATCH_SCHEMA, ConnectorError, NetPolicy, TargetRefusedError
from tabayyun.connectors.http import MAX_MESSAGE, Sender, excerpt, retry_after_s
from tabayyun.connectors.rows import SeriesRows

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("5", 5.0),
        (" 0.5 ", 0.5),
        ("-3", 0.0),
        ("Tue, 01 Sep 2026 12:00:20 GMT", 20.0),
        ("Tue, 01 Sep 2026 11:00:00 GMT", 0.0),
        ("soon", None),
        ("", None),
    ],
)
def test_retry_after(header, seconds):
    response = httpx.Response(429, headers={"Retry-After": header} if header else {})
    assert retry_after_s(response, now=NOW) == seconds


def test_excerpt_is_one_line_without_credentials_and_cut():
    text = "first line\n\tsecond   line with hunter22 and svc_user " + "x" * 500
    out = excerpt(text, ("hunter22", "svc_user", "abc"))
    assert out.startswith("first line second line with *** and *** x") and len(out) == MAX_MESSAGE
    # A value too short to be told from ordinary text is not replaced.
    assert excerpt("abc and abcd", ("abc",)) == "abc and abcd"


def sender_against(handler, **kwargs):
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://system.example")
    sender = Sender("The system", 1000, sleep=sleep)

    async def go() -> httpx.Response:
        async with client:
            return await sender.send(client, lambda: client.build_request("GET", "/x"), what="the thing")

    return go, waited


@pytest.mark.parametrize(
    ("error", "retryable", "message"),
    [
        (httpx.ReadTimeout("slow"), True, "The system timed out on the thing"),
        (httpx.ConnectError("refused"), True, r"cannot reach The system \(ConnectError\)"),
        (httpx.RemoteProtocolError("cut"), True, r"cannot reach The system \(RemoteProtocolError\)"),
        (
            httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed"),
            False,
            "TLS certificate of The system",
        ),
    ],
)
def test_transport_failures_become_connector_errors(error, retryable, message):
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    go, _ = sender_against(handler)
    with pytest.raises(ConnectorError, match=message) as raised:
        asyncio.run(go())
    assert raised.value.retryable is retryable


def test_a_certificate_error_in_the_cause_chain_is_found():
    def handler(request: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLCertVerificationError("unable to get local issuer certificate")
        except ssl.SSLCertVerificationError as exc:
            raise httpx.ConnectError("handshake failed") from exc

    go, _ = sender_against(handler)
    with pytest.raises(ConnectorError, match="TLS certificate") as raised:
        asyncio.run(go())
    assert raised.value.retryable is False


def test_the_sender_waits_for_a_short_retry_after_at_most_twice_and_builds_each_request_anew():
    built: list[int] = []
    statuses = iter([503, 429, 503, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        built.append(int(request.headers["x-attempt"]))
        return httpx.Response(next(statuses), headers={"Retry-After": "1"})

    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    async def go() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://s.example"
        ) as client:
            attempts = iter(range(1, 10))
            sender = Sender("S", 1000, sleep=sleep)
            return await sender.send(
                client,
                lambda: client.build_request("GET", "/", headers={"x-attempt": str(next(attempts))}),
                what="x",
            )

    response = asyncio.run(go())
    # Two waits, then the third answer goes back as it is.
    assert response.status_code == 503 and built == [1, 2, 3] and waited.count(1.0) == 2


@pytest.mark.parametrize(("status", "header"), [(503, "31"), (404, "1"), (200, "1"), (429, "")])
def test_the_sender_does_not_wait_for_a_long_retry_after_or_another_status(status, header):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"Retry-After": header} if header else {})

    go, waited = sender_against(handler)
    assert asyncio.run(go()).status_code == status
    assert all(w < 1 for w in waited)


# Rows


def test_rows_keep_the_window_the_order_and_one_row_per_instant():
    rows = SeriesRows(10, 20)
    for ts, value, quality in [
        (9, 1.0, "good"),
        (10, 1.0, "good"),
        (12, None, "good"),
        (12, 5.0, "good"),
        (13, math.inf, "uncertain"),
        (14, math.nan, "good"),
        (15, 2.5, "estimated"),
        (20, 3.0, "good"),
    ]:
        rows.add(ts, value, quality)
    table = rows.take()
    assert table is not None and table.schema.equals(BATCH_SCHEMA)
    assert table.column("ts").to_pylist() == [10, 12, 13, 14, 15]
    values = table.column("value").to_pylist()
    assert values[0] == 1.0 and values[4] == 2.5 and all(math.isnan(v) for v in values[1:4])
    assert table.column("quality").to_pylist() == ["good", "bad", "bad", "bad", "estimated"]
    assert rows.take() is None
    # The order holds across takes: a later page cannot go back, nor repeat the last instant.
    rows.add(15, 9.0, "good")
    assert rows.take() is None
    with pytest.raises(ConnectorError, match="out of time order") as raised:
        rows.add(14, 1.0, "good")
    assert raised.value.retryable is False


# Plain http


def policy_for(address: str, allowed: list[str], seen: list[httpx.Request]) -> NetPolicy:
    async def resolve(host: str, port: int) -> list[str]:
        return [address]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    return NetPolicy(
        [ipaddress.ip_network(n) for n in allowed], resolver=resolve, transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize(
    ("address", "allowed", "listed"),
    [
        ("10.20.0.5", ["10.20.0.0/16"], True),
        ("10.21.0.5", ["10.20.0.0/16"], False),
        ("93.184.215.14", [], False),
        ("93.184.215.14", ["93.184.215.0/24"], True),
        ("127.0.0.1", ["127.0.0.0/8"], False),
        ("169.254.169.254", ["169.254.0.0/16"], False),
        ("::ffff:10.20.0.5", ["10.20.0.0/16"], True),
        ("fd00::5", ["fd00::/8"], True),
    ],
)
def test_listed_is_an_address_the_install_named(address, allowed, listed):
    assert policy_for(address, allowed, []).listed(address) is listed


def test_a_listed_only_client_refuses_a_public_address_and_an_ordinary_one_does_not():
    seen: list[httpx.Request] = []

    async def go() -> None:
        public = policy_for("93.184.215.14", [], seen)
        with pytest.raises(
            TargetRefusedError, match="plain http is allowed only inside the allowed networks: ch"
        ):
            await public.http_client("http://ch:8123", listed_only=True)
        async with await public.http_client("https://ch:8443") as client:
            await client.get("/")
        inside = policy_for("10.20.0.5", ["10.20.0.0/16"], seen)
        async with await inside.http_client("http://ch:8123", listed_only=True) as client:
            await client.get("/")

        # A host with one address inside and one outside is refused whole.
        async def both(host: str, port: int) -> list[str]:
            return ["10.20.0.5", "93.184.215.14"]

        mixed = NetPolicy([ipaddress.ip_network("10.20.0.0/16")], resolver=both)
        with pytest.raises(TargetRefusedError):
            await mixed.http_client("http://ch:8123", listed_only=True)

    asyncio.run(go())
    assert [(r.url.scheme, r.url.host) for r in seen] == [("https", "93.184.215.14"), ("http", "10.20.0.5")]
