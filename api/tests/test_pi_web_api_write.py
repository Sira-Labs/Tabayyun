"""The `pi_web_api` connector's `write` against the fake PI Web API (spec 085): what a write
sends, in which chunks and with which quality, what it refuses, and that it touches the tag
it was given and nothing else."""

from __future__ import annotations

import asyncio
import json
import math

import pyarrow as pa
import pytest

from pi_fake import CONFIG, CREDENTIALS, FLOW, FLOW_ATTRIBUTE, MINUTE_NS, FakePiWebApi, net_policy
from tabayyun import connectors
from tabayyun.connectors import BATCH_SCHEMA, ConnectorError, WriteInterruptedError, WriteRefusedError
from tabayyun.connectors.pi_web_api import connector as pi_connector
from tabayyun.connectors.pi_web_api.values import convert, write_items

T0 = 1_788_220_800 * 1_000_000_000  # 2026-09-01T00:00:00Z
CORR = "\\\\PISRV01\\FIC101.PV.CORR"
CORR_ID = "F1DPFIC101PVCORR"


def rows(values, qualities=None, step=MINUTE_NS) -> pa.Table:
    qualities = qualities or ["good"] * len(values)
    ts = [T0 + i * step for i in range(len(values))]
    return pa.Table.from_arrays(
        [pa.array(ts, pa.int64()), pa.array(values, pa.float64()), pa.array(qualities, pa.string())],
        schema=BATCH_SCHEMA,
    )


@pytest.fixture
def fake() -> FakePiWebApi:
    made = FakePiWebApi()
    made.add_point(CORR, CORR_ID)
    return made


def make(fake, credentials=CREDENTIALS):
    return connectors.build("pi_web_api", CONFIG, credentials, net_policy(fake))


def refused(fake, tag=CORR, table=None) -> WriteRefusedError:
    with pytest.raises(WriteRefusedError) as exc:
        asyncio.run(make(fake).write(tag, table if table is not None else rows([1.0, 2.0])))
    return exc.value


def untouched(fake) -> bool:
    """No request but a GET (or a batch of GETs) went near a stream a series is read from."""
    paths = {r.url.path for r in fake.requests if r.method != "GET"}
    return fake.source_writes == [] and paths <= {"/piwebapi/batch", f"/piwebapi/streams/{CORR_ID}/recorded"}


def test_both_connectors_say_they_write():
    assert connectors.get("pi_web_api").supports("write")
    assert connectors.get("opc_ua").supports("write")
    assert not connectors.get("synthetic").supports("write")
    assert not connectors.get("csv_dir").supports("write")


def test_write_items_maps_quality_skips_rows_without_a_value_and_keeps_the_last_of_a_timestamp():
    table = pa.Table.from_arrays(
        [
            pa.array([T0, T0 + 1, T0 + 50, T0 + 100, T0 + 200, T0 + 300, T0 + 400, T0 + 500], pa.int64()),
            pa.array([1.0, None, 2.0, 3.0, math.nan, 5.0, 6.0, 7.0], pa.float64()),
            pa.array(
                ["good", "bad", "uncertain", "uncertain", "good", "bad", "estimated", "17"], pa.string()
            ),
        ],
        schema=BATCH_SCHEMA,
    )
    items, skipped = write_items(table)
    # T0 and T0 + 50 ns are one PI timestamp (100 ns): the later row stands.
    assert skipped == 3
    assert [(i["Timestamp"], i["Value"]) for i in items] == [
        ("2026-09-01T00:00:00.0000000Z", 2.0),
        ("2026-09-01T00:00:00.0000001Z", 3.0),
        ("2026-09-01T00:00:00.0000003Z", 5.0),
        ("2026-09-01T00:00:00.0000004Z", 6.0),
        ("2026-09-01T00:00:00.0000005Z", 7.0),
    ]
    flags = [(i["Good"], i["Questionable"]) for i in items]
    # An estimate is questionable, as an uncertain value is: the one flag a client can set
    # that says "not a measurement". A code that is none of the four is not good.
    assert flags == [(True, True), (True, True), (False, False), (True, True), (False, False)]
    # `Substituted` is the archive's own bit and is never sent.
    assert all(set(i) == {"Timestamp", "Value", "Good", "Questionable"} for i in items)
    # So an estimate reads back as uncertain; the others as the quality they had.
    assert [convert(i)[1] for i in items] == ["uncertain", "uncertain", "bad", "uncertain", "bad"]


def test_a_write_replaces_recorded_values_in_chunks_through_the_sources_session(fake, monkeypatch):
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 4)
    values = [float(i) for i in range(10)]
    result = asyncio.run(make(fake).write(CORR, rows(values, ["good"] * 9 + ["estimated"])))
    assert (result.written, result.skipped) == (10, 0)
    lookup, *posts = fake.requests
    assert lookup.url.path == "/piwebapi/batch"
    [sub] = json.loads(lookup.content).values()
    assert sub["Method"] == "GET" and "FIC101.PV.CORR" in sub["Resource"]
    assert [p.url.path for p in posts] == [f"/piwebapi/streams/{CORR_ID}/recorded"] * 3
    assert all(
        dict(p.url.params) == {"updateOption": "Replace", "bufferOption": "DoNotBuffer"} for p in posts
    )
    assert [len(json.loads(p.content)) for p in posts] == [4, 4, 2]
    # The source's own session: its CSRF header and its credentials on every request.
    assert all(r.headers["x-requested-with"] == "tabayyun" for r in fake.requests)
    assert all(r.headers["authorization"].startswith("Basic ") for r in fake.requests)
    stored = fake.written[CORR_ID]
    assert [stored[k]["Value"] for k in sorted(stored)] == values
    # The estimated row went out as questionable, and no request carried `Substituted`.
    assert stored["2026-09-01T00:09:00.0000000Z"]["Questionable"] is True
    assert stored["2026-09-01T00:08:00.0000000Z"]["Questionable"] is False
    assert not any("Substituted" in item for _, _, sent in fake.writes for item in sent)
    assert untouched(fake)
    # Writing again replaces: one value per timestamp.
    again = asyncio.run(make(fake).write(CORR, rows([v + 100 for v in values])))
    assert again.written == 10 and len(fake.written[CORR_ID]) == 10
    assert fake.written[CORR_ID]["2026-09-01T00:00:00.0000000Z"]["Value"] == 100.0


def test_a_bare_tag_name_is_a_point_of_the_sources_data_server(fake):
    assert asyncio.run(make(fake).write("FIC101.PV.CORR", rows([1.0]))).written == 1
    assert list(fake.written[CORR_ID]) == ["2026-09-01T00:00:00.0000000Z"]


def test_rows_without_a_value_are_skipped_and_nothing_to_write_sends_nothing(fake):
    result = asyncio.run(make(fake).write(CORR, rows([1.0, None, math.nan, 4.0])))
    assert (result.written, result.skipped) == (2, 2)
    assert len(fake.writes) == 1
    fake.requests.clear()
    result = asyncio.run(make(fake).write(CORR, rows([None, None])))
    assert (result.written, result.skipped) == (0, 2)
    assert [r.url.path for r in fake.requests] == ["/piwebapi/batch"]


def test_a_missing_tag_is_tag_not_found_and_no_point_is_made(fake):
    error = refused(fake, "\\\\PISRV01\\NOPE.CORR")
    assert (error.code, error.written, error.retryable) == ("tag_not_found", 0, False)
    assert [r.method for r in fake.requests] == ["POST"] and fake.requests[0].url.path == "/piwebapi/batch"
    assert fake.writes == [] and untouched(fake)


def test_a_tag_deleted_between_lookup_and_write_is_tag_not_found(fake):
    fake.deleted.add(CORR_ID)
    assert refused(fake).code == "tag_not_found"
    assert fake.writes == []


@pytest.mark.parametrize("tag", [FLOW_ATTRIBUTE, "\\\\PISRV01\\a\\b", "", "a/b", "\\\\PISRV01"])
def test_only_pi_points_are_written(fake, tag):
    error = refused(fake, tag)
    assert error.code == "not_writable"
    assert fake.requests == []


def test_a_refusal_of_the_account_is_not_writable(fake):
    fake.read_only.add(CORR_ID)
    error = refused(fake)
    assert (error.code, error.written) == ("not_writable", 0)
    assert "fixture-only" not in str(error) and fake.writes == []


def test_any_other_refusal_is_rejected_with_pis_first_error_line_and_no_value(fake):
    fake.rejecting.add(CORR_ID)
    error = refused(fake, table=rows([123456.789]))
    assert error.code == "rejected"
    assert (
        str(error)
        == "PI Web API answered 400 for recorded values: Value was not accepted. Second line with detail."[
            :200
        ]
    )
    assert "123456" not in str(error)


def test_an_accepted_write_with_a_body_that_is_not_json_is_a_success(fake, monkeypatch):
    """202 and 204 say the values were taken; a proxy's text in the body changes nothing."""
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 2)
    fake.accepted_text = "Accepted"
    result = asyncio.run(make(fake).write(CORR, rows([1.0, 2.0, 3.0])))
    assert (result.written, result.skipped) == (3, 0)
    assert len(fake.writes) == 2 and len(fake.written[CORR_ID]) == 3


def test_a_multi_status_answer_counts_the_values_it_says_were_taken(fake, monkeypatch):
    """Two chunks taken whole, then a 207 with two values accepted and one refused: the
    refusal is `rejected` and all eight accepted values are written."""
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 3)
    fake.refused_values = {7.0}
    with pytest.raises(WriteRefusedError) as exc:
        asyncio.run(make(fake).write(CORR, rows([float(i) for i in range(10)])))
    assert (exc.value.code, exc.value.written) == ("rejected", 8)
    assert sorted(v["Value"] for v in fake.written[CORR_ID].values()) == [
        0.0,
        1.0,
        2.0,
        3.0,
        4.0,
        5.0,
        6.0,
        8.0,
    ]
    # The request after the refused one is not sent.
    assert len(fake.writes) == 3


@pytest.mark.parametrize(
    "reshape",
    [
        lambda items: items[:-1],  # fewer substatuses than values
        lambda items: [{"Message": "no substatus"} for _ in items],
        lambda items: [{**i, "Substatus": str(i["Substatus"])} for i in items],
        lambda items: "not a list",
    ],
)
def test_a_multi_status_answer_that_cannot_be_read_counts_none_of_its_values(fake, monkeypatch, reshape):
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 3)
    fake.refused_values = {4.0}
    fake.partial_items = reshape
    with pytest.raises(WriteRefusedError) as exc:
        asyncio.run(make(fake).write(CORR, rows([float(i) for i in range(6)])))
    assert (exc.value.code, exc.value.written) == ("rejected", 3)


@pytest.mark.parametrize(("refused", "written"), [(1.0, 0), (4.0, 3), (7.0, 6)])
def test_a_multi_status_answer_without_a_json_body_is_rejected_and_counts_none(
    fake, monkeypatch, refused, written
):
    """A 207 says that not everything was taken, also when its body cannot be read: in the
    first chunk and in a later one it is `rejected`, never an unreachable source, and the
    chunk adds nothing to what the earlier ones wrote."""
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 3)
    fake.refused_values = {refused}
    fake.partial_text = "<html>Multi-Status</html>"
    with pytest.raises(WriteRefusedError) as exc:
        asyncio.run(make(fake).write(CORR, rows([float(i) for i in range(9)])))
    assert (exc.value.code, exc.value.written) == ("rejected", written)
    assert len(fake.writes) == written // 3 + 1


def test_an_outage_after_some_requests_says_how_many_rows_were_taken(fake, monkeypatch):
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 3)
    fake.writes_until_outage = 2
    with pytest.raises(WriteInterruptedError) as exc:
        asyncio.run(make(fake).write(CORR, rows([float(i) for i in range(10)])))
    assert (exc.value.written, exc.value.retryable) == (6, True)
    assert len(fake.written[CORR_ID]) == 6


def test_an_unreachable_or_unauthorised_source_is_a_connector_error_before_any_write(fake):
    with pytest.raises(ConnectorError, match="no credentials"):
        asyncio.run(make(fake, None).write(CORR, rows([1.0])))
    assert fake.requests == []
    fake.fail_status = 503
    with pytest.raises(ConnectorError, match="answered 503") as exc:
        asyncio.run(make(fake).write(CORR, rows([1.0])))
    assert exc.value.retryable and not isinstance(exc.value, WriteRefusedError)


def test_a_write_never_reaches_a_stream_a_series_is_read_from_even_when_asked(fake):
    """The connector writes the tag it is given; the fake shows what would happen if the
    service's guards let a source tag through: the request is refused and recorded."""
    error = refused(fake, FLOW)
    assert error.code == "not_writable"
    assert fake.source_writes == ["POST /piwebapi/streams/F1DPFIC101PV/recorded"]
