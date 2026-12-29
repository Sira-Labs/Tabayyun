"""The Arrow Flight service end to end (spec 091, ADR-0038): a server on a local port over
the test database and a cache folder, a `pyarrow.flight` client with an API token.

Tokens are issued through the service the management API uses, under a secret made up here;
certificates for the TLS test are generated when it runs. No assertion message holds a token.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pyarrow as pa
import pyarrow.flight as fl
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from structlog.testing import capture_logs

from admin_support import ORG_B, WORKSPACE_B
from db.test_corrections_api import ESTIMATED, H0, HOUR, HOURS, MISSING, RAW, Lab
from tabayyun.auth.api_tokens import new_api_token
from tabayyun.authz.scope import Scope
from tabayyun.db import make_engine, make_session_factory, migrate
from tabayyun.db.models import BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, Series
from tabayyun.flight import tickets
from tabayyun.flight.bridge import LoopThread
from tabayyun.flight.server import TOO_MANY_STREAMS, SeriesFlightServer
from tabayyun.flight.service import Reader
from tabayyun.services import api_tokens as token_service
from tabayyun.services import series_chart
from tabayyun.services.admin.audit import Actor
from tabayyun.services.api_tokens import TokenPolicy
from tabayyun.services.timeconv import datetime_to_ns
from tenancy import app_settings, app_url, org_session

# Made up for these tests; nothing else is signed or hashed with it.
SECRET = "flight-test-session-secret-" + uuid.uuid4().hex
POLICY = TokenPolicy(secret=SECRET, default_days=90, max_days=366)
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
Rows = list[tuple[int, float | None, int]]


def rows_of(table: pa.Table) -> Rows:
    """`(hour, value, quality)` of a stream, in the order it came."""
    ts = table.column("ts").cast(pa.int64()).to_pylist()
    values = [None if v is None or v != v else v for v in table.column("value").to_pylist()]
    return list(zip([(t - H0) // HOUR for t in ts], values, table.column("quality").to_pylist(), strict=True))


def options(token: str | None) -> fl.FlightCallOptions:
    headers = [] if token is None else [(b"authorization", f"Bearer {token}".encode())]
    return fl.FlightCallOptions(headers=headers, timeout=60)


def ticket(series_id: str, **fields: Any) -> fl.Ticket:
    return fl.Ticket(json.dumps({"series_id": series_id} | fields).encode())


@dataclass
class Service:
    """A Flight server over the lab's database and cache, and a client connected to it."""

    lab: Lab
    engine: Any
    bridge: LoopThread
    reader: Reader
    server: SeriesFlightServer
    client: fl.FlightClient
    token: str

    def get(self, token: str | None = None, **fields: Any) -> pa.Table:
        """The stream of the lab's series for a ticket with `fields`."""
        sent = self.token if token is None else token
        return self.client.do_get(ticket(self.lab.sid, **fields), options(sent)).read_all()

    @contextmanager
    def serving(self, **limits: Any) -> Iterator[tuple[SeriesFlightServer, fl.FlightClient]]:
        """Another server on the same reader with other limits, and its client."""
        given = {"reader": self.reader, "slice_rows": 1_000_000, "max_streams": 8} | limits
        server = SeriesFlightServer("grpc://127.0.0.1:0", bridge=self.bridge, **given)
        client = fl.connect(f"grpc://127.0.0.1:{server.port}")
        try:
            yield server, client
        finally:
            client.close()
            server.shutdown()


async def issue(
    lab: Lab, name: str, role: str = "viewer", workspace: uuid.UUID = DEFAULT_WORKSPACE_ID
) -> Any:
    """A service account with `role` in the workspace and a token of it: the issued token."""
    scope = Scope(org_id=DEFAULT_ORG_ID, workspace_id=workspace)
    actor = Actor(user_id=BOOTSTRAP_USER_ID, org_id=DEFAULT_ORG_ID)
    async with org_session(lab.app) as session, session.begin():
        account = await token_service.create_account(session, scope, actor, name, role)
        return await token_service.create_token(
            session, scope, actor, account.row.user_id, POLICY, name="job"
        )


@pytest.fixture
async def service(db_url, admin_env, tmp_path) -> AsyncIterator[Service]:
    lab = Lab(admin_env, tmp_path)
    async with lab.client() as owner:
        lab.sid = await lab.upload(owner)
    issued = await issue(lab, "flight reader")
    # The service's own engine, used on its own loop only, as in `python -m tabayyun.flight`.
    bridge = LoopThread()
    bridge.start()
    engine = make_engine(app_settings(db_url))
    reader = Reader(make_session_factory(engine), lab.app.state.run_cache, SECRET)
    server = SeriesFlightServer(
        "grpc://127.0.0.1:0", bridge=bridge, reader=reader, slice_rows=1_000_000, max_streams=8
    )
    client = fl.connect(f"grpc://127.0.0.1:{server.port}")
    try:
        yield Service(lab, engine, bridge, reader, server, client, issued.token)
    finally:
        client.close()
        server.shutdown()
        bridge.run(engine.dispose())
        bridge.stop()


async def chart_read(lab: Lab, start_ns: int, end_ns: int) -> Rows:
    """The rows the chart route's raw read returns for the window."""
    async with org_session(lab.app) as session:
        series = await session.get(Series, uuid.UUID(lab.sid))
    batch = await series_chart.read_window(lab.app.state.run_cache, series, start_ns, end_ns)
    return [] if batch is None else rows_of(pa.Table.from_batches([batch.select(["ts", "value", "quality"])]))


async def test_the_whole_extent_is_what_the_chart_route_reads(service):
    lab = service.lab
    table = service.get()
    assert table.schema == tickets.SCHEMA
    whole = await chart_read(lab, H0 - HOUR, H0 + (HOURS + 1) * HOUR)
    assert rows_of(table) == whole == RAW
    # In time order.
    stamps = table.column("ts").cast(pa.int64()).to_pylist()
    assert stamps == sorted(stamps) and len(stamps) == len(RAW)
    assert rows_of(service.get(layer="raw")) == RAW


async def test_flight_info_names_the_schema_and_the_ticket_of_the_whole_extent(service):
    lab = service.lab
    descriptor = fl.FlightDescriptor.for_path(lab.sid)
    info = service.client.get_flight_info(descriptor, options(service.token))
    assert info.schema == tickets.SCHEMA and info.total_records == -1
    [endpoint] = info.endpoints
    assert endpoint.locations == []
    assert json.loads(endpoint.ticket.ticket) == {"series_id": lab.sid, "layer": "raw"}
    assert rows_of(service.client.do_get(endpoint.ticket, options(service.token)).read_all()) == RAW
    # A descriptor that is no path of one series id, and a series that is not the caller's.
    for bad in (
        fl.FlightDescriptor.for_path(lab.sid, "extra"),
        fl.FlightDescriptor.for_path("not-a-uuid"),
        fl.FlightDescriptor.for_command(b"select 1"),
    ):
        with pytest.raises(pa.ArrowInvalid):
            service.client.get_flight_info(bad, options(service.token))
    with pytest.raises(pa.ArrowKeyError, match="series not found"):
        service.client.get_flight_info(
            fl.FlightDescriptor.for_path(str(uuid.uuid4())), options(service.token)
        )
    with pytest.raises(fl.FlightUnauthenticatedError):
        service.client.get_flight_info(descriptor, options(None))


async def test_a_window(service):
    lab = service.lab
    start, end = H0 + 5 * HOUR, H0 + 20 * HOUR
    window = [r for r in RAW if 5 <= r[0] < 20]
    assert rows_of(service.get(**{"from": start, "to": end})) == window == await chart_read(lab, start, end)
    # One end alone: the other is that end of the series' extent.
    assert rows_of(service.get(**{"from": start})) == [r for r in RAW if r[0] >= 5]
    assert rows_of(service.get(to=end)) == [r for r in RAW if r[0] < 20]
    # A window that reaches beyond the extent reads what there is.
    assert rows_of(service.get(**{"from": H0 - 10 * HOUR, "to": H0 + 400 * HOUR})) == RAW


async def test_an_empty_window_is_the_schema_and_no_batch(service):
    for fields in (
        {"from": H0 + MISSING[0] * HOUR, "to": H0 + (MISSING[-1] + 1) * HOUR},
        {"from": H0 + 500 * HOUR, "to": H0 + 600 * HOUR},
        # From after the extent's end to its end: no instant is left.
        {"from": H0 + 500 * HOUR},
    ):
        reader = service.client.do_get(ticket(service.lab.sid, **fields), options(service.token))
        assert reader.schema == tickets.SCHEMA
        assert [chunk.data for chunk in reader] == []
    # A series the cache holds nothing of.
    other = uuid.uuid4()
    source = service.lab.env.scalar(
        "SELECT source_id FROM series WHERE id = :id", id=uuid.UUID(service.lab.sid)
    )
    service.lab.env.sql(
        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
        "VALUES (:id, :o, :w, :s, 'empty', 'empty')",
        id=other,
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        s=source,
    )
    table = service.client.do_get(ticket(str(other)), options(service.token)).read_all()
    assert table.schema == tickets.SCHEMA and table.num_rows == 0


async def test_the_corrected_layer(service):
    lab = service.lab
    # Without an approved correction the corrected layer is the raw rows.
    assert rows_of(service.get(layer="corrected")) == RAW
    async with lab.client() as c:
        made = await lab.propose(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        assert (await c.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
    filled = sorted(RAW + [(h, float(h), ESTIMATED) for h in MISSING])
    assert rows_of(service.get(layer="corrected")) == filled == await lab.layer("latest")
    # Raw is the default and unchanged; a window of the corrected layer is cut like any other.
    assert rows_of(service.get()) == RAW
    part = service.get(layer="corrected", **{"from": H0 + 9 * HOUR, "to": H0 + 12 * HOUR})
    assert rows_of(part) == [(9, 9.0, 0), (10, 10.0, ESTIMATED), (11, 11.0, ESTIMATED)]
    # In slices of time the overlay is laid slice by slice, with the same result.
    with service.serving(slice_rows=7) as (_server, client):
        sliced = client.do_get(ticket(lab.sid, layer="corrected"), options(service.token)).read_all()
        assert rows_of(sliced) == filled


def _opened_ranges(service: Service) -> tuple[series_chart.CoverageRange, ...]:
    """The coverage of the lab's series, as the service reads it."""
    rows = service.lab.env.sql(
        "SELECT range_start, range_end, rows, written_at FROM coverage "
        "WHERE series_id = :id AND layer = 'raw'",
        id=uuid.UUID(service.lab.sid),
    )
    return tuple(
        series_chart.CoverageRange(
            datetime_to_ns(r.range_start), datetime_to_ns(r.range_end), r.rows, r.written_at
        )
        for r in rows
    )


async def test_a_correction_approved_while_a_stream_runs_changes_none_of_its_slices(service):
    """The approved corrections are read once, when the stream opens. One approved between
    two slices is in no later slice: the stream is one state of the layer, not two."""
    lab = service.lab
    async with lab.client() as c:
        made = await lab.propose(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        assert (await c.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
    filled = sorted(RAW + [(h, float(h), ESTIMATED) for h in MISSING])
    caller = service.bridge.run(service.reader.authenticate(f"Bearer {service.token}"))
    wanted = tickets.Ticket(series_id=uuid.UUID(lab.sid), layer="corrected")
    opened = service.bridge.run(service.reader.open(caller, wanted))
    assert opened.version == 1 and [(layer.version) for layer in opened.layers] == [1]
    half = H0 + 24 * HOUR
    early = service.bridge.run(service.reader.read_slice(caller, opened, opened.start_ns, half))
    # While the stream is between two slices, a second correction is approved: hours 30 to 34
    # of the later slice get an offset.
    async with lab.client() as c:
        more = await lab.propose(c, "transform.affine", 30, 34, scale=1, offset=100)
        assert (await c.post(f"/api/corrections/{more['id']}/approve")).status_code == 200
    late = service.bridge.run(service.reader.read_slice(caller, opened, half, opened.end_ns))
    stream = rows_of(pa.Table.from_batches([*tickets.batches_of(early), *tickets.batches_of(late)]))
    assert stream == filled
    # A stream opened now reads the new state, in every slice.
    after = rows_of(service.get(layer="corrected"))
    assert [r for r in after if 30 <= r[0] < 34] == [(h, h + 100.0, 0) for h in range(30, 34)]
    assert [r for r in after if not 30 <= r[0] < 34] == [r for r in filled if not 30 <= r[0] < 34]


async def test_more_rows_than_one_slice(service, monkeypatch):
    """The window is read in slices of time of at most `slice_rows` rows by the coverage,
    and the stream is the same rows in the same order. The coverage spreads the series' 45
    rows evenly over its two days, where three hours are missing: a slice can hold a row
    more than the limit, which is logged."""
    read: list[tuple[int, int, int]] = []
    inner = service.reader.read_slice

    async def counting(caller, opened, start_ns, end_ns):
        batch = await inner(caller, opened, start_ns, end_ns)
        read.append((start_ns, end_ns, 0 if batch is None else batch.num_rows))
        return batch

    monkeypatch.setattr(service.reader, "read_slice", counting)
    with capture_logs() as logged, service.serving(slice_rows=10) as (_server, client):
        table = client.do_get(ticket(service.lab.sid), options(service.token)).read_all()
    assert rows_of(table) == RAW
    assert len(read) == 5 and max(n for _, _, n in read) <= 11
    # Each slice holds at most ten rows by the coverage's count.
    extent = series_chart.Extent(
        start_ns=read[0][0], end_ns=read[-1][1], rows=len(RAW), ranges=_opened_ranges(service)
    )
    assert max(series_chart.estimate_rows(extent, lo, hi) for lo, hi, _ in read) <= 10
    larger = [e["rows"] for e in logged if e["event"] == "flight.slice_larger"]
    assert larger == [n for _, _, n in read if n > 10]
    # The slices touch and together are the series' extent.
    assert all(a[1] == b[0] for a, b in zip(read, read[1:], strict=False))
    assert sum(n for _, _, n in read) == len(RAW)
    # No batch of the stream is longer than its slice.
    assert max(b.num_rows for b in table.to_batches()) <= max(n for _, _, n in read)


async def test_a_ticket_that_is_not_the_json_is_invalid(service):
    sid = service.lab.sid
    for bad in (
        fl.Ticket(b"not json"),
        fl.Ticket(b"[]"),
        fl.Ticket(b"{}"),
        ticket("not-a-uuid"),
        ticket(sid, layer="corrected@v1"),
        ticket(sid, **{"from": "yesterday"}),
        ticket(sid, **{"from": H0 + HOUR, "to": H0 + HOUR}),
        ticket(sid, **{"from": H0 + 2 * HOUR, "to": H0 + HOUR}),
        ticket(sid, columns=["value"]),
    ):
        with pytest.raises(pa.ArrowInvalid):
            service.client.do_get(bad, options(service.token)).read_all()


async def test_a_missing_revoked_expired_or_foreign_token_is_unauthenticated(service):
    lab = service.lab

    def refused(token: str | None) -> None:
        with pytest.raises(fl.FlightUnauthenticatedError, match="invalid token"):
            service.client.do_get(ticket(lab.sid), options(token)).read_all()

    refused(None)
    refused("not-a-token")
    # Well-formed but never issued here (a token of another deployment).
    refused(new_api_token("another-deployment-" + uuid.uuid4().hex).token)
    # Another scheme than Bearer is no token.
    with pytest.raises(fl.FlightUnauthenticatedError):
        headers = [(b"authorization", f"Basic {service.token}".encode())]
        service.client.do_get(ticket(lab.sid), fl.FlightCallOptions(headers=headers)).read_all()

    revoked = await issue(lab, "revoked reader")
    expired = await issue(lab, "expired reader")
    disabled = await issue(lab, "disabled reader")
    stranger = await issue(lab, "stranger")
    for issued in (revoked, expired, disabled, stranger):
        assert service.get(token=issued.token).num_rows == len(RAW)
    lab.env.sql("UPDATE api_tokens SET revoked_at = now() WHERE id = :id", id=revoked.row.id)
    lab.env.sql(
        "UPDATE api_tokens SET expires_at = now() - interval '1 second' WHERE id = :id", id=expired.row.id
    )
    lab.env.sql(
        "UPDATE service_accounts SET disabled_at = now() WHERE user_id = :id",
        id=disabled.row.service_account_id,
    )
    # Its account lost its role in the workspace: the token is valid and may read nothing.
    lab.env.sql("DELETE FROM workspace_memberships WHERE user_id = :id", id=stranger.row.service_account_id)
    with capture_logs() as logged:
        for issued in (revoked, expired, disabled, stranger):
            refused(issued.token)
    reasons = [e["reason"] for e in logged if e["event"] == "flight.rejected"]
    assert reasons == ["token_revoked", "token_expired", "token_disabled", "NotVisibleError"]
    # The log names the token by its id and never holds the token.
    assert all(issued.token not in json.dumps(logged, default=str) for issued in (revoked, expired))
    # The service's own token still reads: every call is checked for itself.
    assert service.get().num_rows == len(RAW)
    # A service whose secret is another one knows none of these tokens.
    other = Reader(make_session_factory(service.engine), lab.app.state.run_cache, "other-" + uuid.uuid4().hex)
    with service.serving(reader=other) as (_server, client), pytest.raises(fl.FlightUnauthenticatedError):
        client.do_get(ticket(lab.sid), options(service.token)).read_all()


async def test_a_series_of_another_workspace_or_an_unknown_one_is_not_found(service):
    lab = service.lab
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=WS2, o=DEFAULT_ORG_ID
    )
    elsewhere = await issue(lab, "second reader", workspace=WS2)
    for token, series in (
        (elsewhere.token, lab.sid),  # a valid token of another workspace of the org
        (service.token, str(uuid.uuid4())),  # no such series
    ):
        with pytest.raises(pa.ArrowKeyError, match="series not found"):
            service.client.do_get(ticket(series), options(token)).read_all()
    # A series of another org, whose id the caller somehow knows.
    foreign = uuid.uuid4()
    source = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO sources (id, org_id, workspace_id, type, name, config) "
        "VALUES (:id, :o, :w, 'upload', 'theirs', '{}')",
        id=source,
        o=ORG_B,
        w=WORKSPACE_B,
    )
    lab.env.sql(
        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
        "VALUES (:id, :o, :w, :s, 'theirs', 'theirs')",
        id=foreign,
        o=ORG_B,
        w=WORKSPACE_B,
        s=source,
    )
    with pytest.raises(pa.ArrowKeyError, match="series not found"):
        service.client.do_get(ticket(str(foreign)), options(service.token)).read_all()


async def test_too_many_streams_at_a_time(service, monkeypatch):
    """One stream more than the limit gets `Unavailable`; when a stream ends its slot is free."""
    release = threading.Event()
    entered = threading.Event()
    inner = service.reader.read_slice

    async def held(caller, opened, start_ns, end_ns):
        entered.set()
        await asyncio.to_thread(release.wait)
        return await inner(caller, opened, start_ns, end_ns)

    monkeypatch.setattr(service.reader, "read_slice", held)
    with service.serving(max_streams=1) as (_server, client):
        first: list[pa.Table] = []
        thread = threading.Thread(
            target=lambda: first.append(
                client.do_get(ticket(service.lab.sid), options(service.token)).read_all()
            )
        )
        thread.start()
        try:
            assert entered.wait(30)
            with capture_logs() as logged, pytest.raises(fl.FlightUnavailableError, match=TOO_MANY_STREAMS):
                client.do_get(ticket(service.lab.sid), options(service.token)).read_all()
            assert [e["event"] for e in logged if e["event"].startswith("flight.too")] == [
                "flight.too_many_streams"
            ]
            # A refused ticket or an unknown series takes no slot away for good.
            with pytest.raises(pa.ArrowInvalid):
                client.do_get(fl.Ticket(b"{}"), options(service.token)).read_all()
        finally:
            release.set()
            thread.join(60)
        assert rows_of(first[0]) == RAW
        for _ in range(3):
            assert client.do_get(ticket(service.lab.sid), options(service.token)).read_all().num_rows == len(
                RAW
            )
        with pytest.raises(pa.ArrowKeyError):
            client.do_get(ticket(str(uuid.uuid4())), options(service.token)).read_all()
        assert client.do_get(ticket(service.lab.sid), options(service.token)).read_all().num_rows == len(RAW)


async def test_every_call_is_logged_with_the_token_the_series_and_the_rows(service):
    token_id = service.lab.env.scalar("SELECT id FROM api_tokens")
    with capture_logs() as logged:
        start, end = H0 + 5 * HOUR, H0 + 20 * HOUR
        assert service.get(**{"from": start, "to": end}).num_rows == 12
        # The line is written when the server lets go of the stream, which can be a moment
        # after the client has read its last batch.
        for _ in range(500):
            if [e for e in logged if e["event"] == "flight.get"]:
                break
            await asyncio.sleep(0.02)
    [line] = [e for e in logged if e["event"] == "flight.get"]
    assert (line["token_id"], line["series_id"], line["layer"]) == (str(token_id), service.lab.sid, "raw")
    assert (line["window"], line["rows"], line["outcome"]) == ({"from": start, "to": end}, 12, "ok")
    assert isinstance(line["duration_ms"], int) and line["duration_ms"] >= 0
    assert service.token not in json.dumps(logged, default=str)


async def test_what_the_service_does_not_offer_is_unimplemented(service):
    client, token = service.client, service.token
    schema = pa.schema([("a", pa.int64())])
    descriptor = fl.FlightDescriptor.for_path(service.lab.sid)

    def put(sent: str | None) -> None:
        writer, _ = client.do_put(descriptor, schema, options(sent))
        writer.write_table(pa.table({"a": [1]}))
        writer.close()

    def exchange(sent: str | None) -> None:
        writer, reader = client.do_exchange(descriptor, options(sent))
        writer.done_writing()
        reader.read_all()
        writer.close()

    calls = (
        lambda sent: list(client.list_flights(options=options(sent))),
        lambda sent: list(client.do_action(fl.Action("drop", b""), options(sent))),
        put,
        exchange,
    )
    for call in calls:
        with pytest.raises(pa.ArrowNotImplementedError):
            call(token)
        # Without a token no call says what the service offers.
        with pytest.raises(fl.FlightUnauthenticatedError):
            call(None)


def self_signed() -> tuple[bytes, bytes]:
    """A throwaway certificate for `localhost` and its key, as PEM."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem_key = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return certificate.public_bytes(serialization.Encoding.PEM), pem_key


async def test_tls_in_the_service(service):
    certificate, key = self_signed()
    server = SeriesFlightServer(
        "grpc+tls://localhost:0",
        bridge=service.bridge,
        reader=service.reader,
        slice_rows=1_000_000,
        max_streams=8,
        tls_certificates=[(certificate, key)],
    )
    try:
        with fl.connect(f"grpc+tls://localhost:{server.port}", tls_root_certs=certificate) as client:
            table = client.do_get(ticket(service.lab.sid), options(service.token)).read_all()
            assert rows_of(table) == RAW
        # A client that speaks plaintext to it gets nothing.
        with fl.connect(f"grpc://localhost:{server.port}") as plain, pytest.raises(pa.ArrowException):
            plain.do_get(ticket(service.lab.sid), options(service.token)).read_all()
    finally:
        server.shutdown()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def process_env(db_url: str, cache_url: str, **more: str) -> dict[str, str]:
    """The environment of a `python -m tabayyun.flight` under test."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith("TABAYYUN_")}
    return (
        kept
        | {
            "TABAYYUN_ENV": "test",
            "TABAYYUN_DATABASE_URL": app_url(db_url),
            "TABAYYUN_CACHE_URL": cache_url,
            "TABAYYUN_SESSION_SECRET": SECRET,
            "TABAYYUN_FLIGHT_HOST": "127.0.0.1",
            "TABAYYUN_LOG_FORMAT": "json",
            "TABAYYUN_NODE_NAME": "flight-test",
        }
        | more
    )


async def test_the_process_streams_and_stops(service, db_url):
    """`python -m tabayyun.flight`: it serves a client with a token and ends on SIGTERM."""
    port = free_port()
    env = process_env(db_url, service.lab.cache_url, TABAYYUN_FLIGHT_PORT=str(port))
    process = subprocess.Popen(  # noqa: ASYNC220
        [sys.executable, "-m", "tabayyun.flight"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        table: pa.Table | None = None
        deadline = time.monotonic() + 60
        while table is None and time.monotonic() < deadline and process.poll() is None:
            try:
                with fl.connect(f"grpc://127.0.0.1:{port}") as client:
                    table = client.do_get(ticket(service.lab.sid), options(service.token)).read_all()
            except fl.FlightUnavailableError:
                await asyncio.sleep(0.2)
        assert table is not None, "the service did not come up"
        assert rows_of(table) == RAW
        with fl.connect(f"grpc://127.0.0.1:{port}") as client, pytest.raises(fl.FlightUnauthenticatedError):
            client.do_get(ticket(service.lab.sid), options(None)).read_all()
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            out, err = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            out, err = process.communicate()
    assert process.returncode == 0, err[-2000:]
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    events = [line["event"] for line in lines]
    assert "flight.start" in events and "flight.get" in events and events[-1] == "flight.stop"
    start = next(line for line in lines if line["event"] == "flight.start")
    assert (start["service"], start["node"], start["port"], start["tls"]) == (
        "flight",
        "flight-test",
        port,
        False,
    )
    assert start["cache_scheme"] == "file" and all(line["node"] == "flight-test" for line in lines)
    assert service.token not in out and service.token not in err


def run_process(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: ASYNC221
        [sys.executable, "-m", "tabayyun.flight"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


async def test_the_process_refuses_plaintext_in_production_and_a_schema_behind(service, db_url):
    port = str(free_port())
    prod = process_env(db_url, service.lab.cache_url, TABAYYUN_FLIGHT_PORT=port, TABAYYUN_ENV="prod")
    refused = run_process(prod)
    assert refused.returncode != 0 and "TABAYYUN_FLIGHT_TLS_CERT" in refused.stderr
    assert "flight.start" not in refused.stdout
    # A schema that is not at head: exit code 3, as the api and the worker.
    migrate.downgrade(db_url, "-1", timescale="auto")
    behind = run_process(process_env(db_url, service.lab.cache_url, TABAYYUN_FLIGHT_PORT=port))
    assert behind.returncode == 3, behind.stderr[-2000:]
    assert "db.schema_mismatch" in behind.stdout and "flight.start" not in behind.stdout
