"""The `opc_ua` connector's `write` (spec 085) against the in-process asyncua server.

asyncua's own server has no HistoryUpdate service, so two servers are used (see
`opcua_server`): the stock one, which denies the request, and one with the fixture's handler
for that request in front, where the values land in the server's history storage. The
second proves what the connector sends over a real secure channel, that asyncua's own
decoder reads it as an insert-or-replace of the node it was given, and that only that node
changes; it does not prove how a production historian answers.
"""

from __future__ import annotations

import datetime as dt
import math
import uuid

import pyarrow as pa
import pytest
from asyncua import ua

from opcua_server import DAY0, MINUTES, client_identity, net_policy, running_server
from tabayyun import connectors
from tabayyun.connectors import (
    BATCH_SCHEMA,
    ConnectorError,
    FetchedBatch,
    PointRef,
    WriteInterruptedError,
    WriteRefusedError,
)
from tabayyun.connectors.opc_ua import connector as opc_connector
from tabayyun.connectors.opc_ua.connector import _data_values, _refusal
from tabayyun.connectors.opc_ua.status import quality

SERIES = uuid.UUID("00000000-0000-0000-0000-0000000085a1")

START = int(DAY0.timestamp()) * 1_000_000_000
MINUTE = 60 * 1_000_000_000
DAY = MINUTES * MINUTE


def credentials():
    cert, key = client_identity()
    return {"kind": "anonymous", "client_certificate_pem": cert, "client_private_key_pem": key}


def make(fixture, **config):
    return connectors.build("opc_ua", fixture.config(**config), credentials(), net_policy())


def rows(values, qualities=None, step=MINUTE) -> pa.Table:
    qualities = qualities or ["good"] * len(values)
    ts = [START + i * step for i in range(len(values))]
    return pa.Table.from_arrays(
        [pa.array(ts, pa.int64()), pa.array(values, pa.float64()), pa.array(qualities, pa.string())],
        schema=BATCH_SCHEMA,
    )


@pytest.fixture
async def writable():
    async with running_server(corrected=True, history_update=True) as fixture:
        yield fixture


@pytest.fixture
async def stock():
    async with running_server(corrected=True) as fixture:
        yield fixture


async def refused(fixture, tag, table=None) -> WriteRefusedError:
    with pytest.raises(WriteRefusedError) as exc:
        await make(fixture).write(tag, table if table is not None else rows([1.0, 2.0]))
    return exc.value


def test_data_values_map_quality_skip_rows_without_a_value_and_keep_the_last_of_a_microsecond():
    table = pa.Table.from_arrays(
        [
            pa.array(
                [START, START + 999, START + 1000, START + 2000, START + 3000, START + 4000], pa.int64()
            ),
            pa.array([1.0, 2.0, None, math.nan, 5.0, 6.0], pa.float64()),
            pa.array(["good", "uncertain", "good", "good", "estimated", "bad"], pa.string()),
        ],
        schema=BATCH_SCHEMA,
    )
    values, skipped = _data_values(table, ua.VariantType.Double)
    assert skipped == 3
    assert [(v.Value.Value, v.SourceTimestamp - DAY0) for v in values] == [
        (2.0, dt.timedelta(0)),
        (5.0, dt.timedelta(microseconds=3)),
        (6.0, dt.timedelta(microseconds=4)),
    ]
    assert [v.StatusCode.name for v in values] == ["Uncertain", "UncertainSubstituteValue", "Bad"]
    assert [quality(v.StatusCode.value) for v in values] == ["uncertain", "estimated", "bad"]
    assert all(v.Value.VariantType == ua.VariantType.Double for v in values)


async def test_corrected_values_land_in_the_nodes_history_and_nothing_else_changes(writable, monkeypatch):
    monkeypatch.setattr(opc_connector, "WRITE_CHUNK", 4)
    source_before = writable.history("FIC101.PV")
    level_before = writable.history("LIC201.PV")
    assert len(source_before) == MINUTES and writable.history("FIC101.CORR") == []
    tag = writable.node_id("FIC101.CORR")
    values = [float(i) for i in range(10)]
    qualities = ["good"] * 7 + ["uncertain", "estimated", "bad"]

    result = await make(writable).write(tag, rows(values, qualities))

    assert (result.written, result.skipped) == (10, 0)
    # Three HistoryUpdate requests, each for the node that was given and no other.
    assert writable.updates == [(tag, 4), (tag, 4), (tag, 2)]
    stored = writable.history("FIC101.CORR")
    assert [dv.Value.Value for dv in stored] == values
    assert [dv.StatusCode.name for dv in stored] == ["Good"] * 7 + [
        "Uncertain",
        "UncertainSubstituteValue",
        "Bad",
    ]
    # The nodes series are read from hold exactly what they held.
    assert writable.history("FIC101.PV") == source_before
    assert writable.history("LIC201.PV") == level_before
    # The Write service was not used: the node's present value is what it was.
    assert await writable.nodes["FIC101.CORR"].read_value() == 0.0
    assert await writable.nodes["FIC101.PV"].read_value() == 0.0

    # What was written reads back through the connector's own fetch, with its quality.
    ref = PointRef(SERIES, tag)
    [batch] = [b async for b in make(writable).fetch([ref], START, START + DAY)]
    assert isinstance(batch, FetchedBatch)
    assert batch.table.column("ts").to_pylist() == [START + i * MINUTE for i in range(10)]
    assert batch.table.column("quality").to_pylist() == ["good"] * 7 + ["uncertain", "estimated", "bad"]
    assert batch.table.column("value").to_pylist()[:9] == values[:9]


async def test_a_second_write_replaces_at_a_timestamp_and_inserts_between(writable):
    tag = writable.node_id("FIC101.CORR")
    await make(writable).write(tag, rows([1.0, 2.0, 3.0]))
    again = rows([20.0, 2.5], step=MINUTE // 2)  # START and START + 30 s
    await make(writable).write(tag, pa.concat_tables([again.slice(0, 1), again.slice(1)]))
    stored = writable.history("FIC101.CORR")
    assert [(dv.SourceTimestamp - DAY0).total_seconds() for dv in stored] == [0, 30, 60, 120]
    assert [dv.Value.Value for dv in stored] == [20.0, 2.5, 2.0, 3.0]


async def test_rows_without_a_value_are_skipped(writable):
    tag = writable.node_id("FIC101.CORR")
    result = await make(writable).write(tag, rows([1.0, None, math.nan, 4.0]))
    assert (result.written, result.skipped) == (2, 2)
    assert [dv.Value.Value for dv in writable.history("FIC101.CORR")] == [1.0, 4.0]
    assert (await make(writable).write(tag, rows([None]))).written == 0
    assert writable.updates == [(tag, 2)]


async def test_a_node_without_history_is_history_update_unsupported(writable):
    error = await refused(writable, writable.node_id("TI102.CORR"))
    assert (error.code, error.written) == ("history_update_unsupported", 0)
    # A node that is read as history, without the right to write it, is the same answer.
    assert (await refused(writable, writable.node_id("LIC201.PV"))).code == "history_update_unsupported"
    assert writable.updates == []


async def test_a_node_the_server_keeps_no_history_for_is_history_update_unsupported(writable):
    """The node's access level promises history writes, the server answers the update of it
    `BadHistoryOperationUnsupported`."""
    error = await refused(writable, writable.node_id("UNSTORED.CORR"))
    assert (error.code, error.written) == ("history_update_unsupported", 0)
    assert "BadHistoryOperationUnsupported" in str(error)
    assert writable.updates == [(writable.node_id("UNSTORED.CORR"), 2)]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (ua.StatusCodes.BadServiceUnsupported, "history_update_unsupported"),
        (ua.StatusCodes.BadHistoryOperationUnsupported, "history_update_unsupported"),
        (ua.StatusCodes.BadNotSupported, "history_update_unsupported"),
        (ua.StatusCodes.BadUserAccessDenied, "not_writable"),
        (ua.StatusCodes.BadNotWritable, "not_writable"),
        (ua.StatusCodes.BadNodeIdUnknown, "tag_not_found"),
        (ua.StatusCodes.BadTypeMismatch, "rejected"),
        (ua.StatusCodes.BadHistoryOperationInvalid, "rejected"),
    ],
)
def test_the_status_a_server_refuses_with_has_its_code(status, code):
    error = _refusal(int(status), 7)
    assert isinstance(error, WriteRefusedError)
    assert (error.code, error.written) == (code, 7)


def test_a_server_that_stops_answering_is_an_interruption():
    error = _refusal(int(ua.StatusCodes.BadServerTooBusy), 3)
    assert isinstance(error, WriteInterruptedError) and error.written == 3 and error.retryable


async def test_asyncuas_own_server_denies_the_request(stock):
    """asyncua's server as it ships has no HistoryUpdate service: its permission rules know
    no such request and answer `BadUserAccessDenied` before its message loop would answer
    `BadServiceUnsupported`. To the connector that is a server that does not let it write."""
    before = stock.history("FIC101.PV")
    for config in ({}, {"security_policy": "None", "allow_insecure": True}):
        with pytest.raises(WriteRefusedError) as exc:
            await make(stock, **config).write(stock.node_id("FIC101.CORR"), rows([1.0, 2.0]))
        assert (exc.value.code, exc.value.written) == ("not_writable", 0)
        assert "BadUserAccessDenied" in str(exc.value)
    assert stock.history("FIC101.CORR") == [] and stock.history("FIC101.PV") == before


async def test_a_user_without_the_right_is_not_writable(writable):
    error = await refused(writable, writable.node_id("LOCKED.CORR"))
    assert error.code == "not_writable"
    assert writable.updates == [] and writable.history("LOCKED.CORR") == []


@pytest.mark.parametrize("tag", ["ns=2;s=NOPE.CORR", "not a node id", "nsu=urn:tabayyun:plant;s=FIC101.CORR"])
async def test_a_missing_node_is_tag_not_found(writable, tag):
    error = await refused(writable, tag)
    assert error.code == "tag_not_found"
    assert writable.updates == []


async def test_an_object_is_not_writable(writable):
    assert (await refused(writable, f"ns={writable.ns};s=Area1")).code == "not_writable"


async def test_an_unreachable_server_is_a_connector_error(writable):
    conn = connectors.build(
        "opc_ua",
        writable.config(endpoint_url="opc.tcp://elsewhere.example.com:4840/x"),
        credentials(),
        net_policy(),
    )
    with pytest.raises(ConnectorError, match="does not resolve") as exc:
        await conn.write(writable.node_id("FIC101.CORR"), rows([1.0]))
    assert not isinstance(exc.value, WriteRefusedError) and writable.updates == []
