"""Downloads of a window of a series as Parquet and CSV (spec 038)."""

from __future__ import annotations

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from admin_support import BOB, MIA, NED, ORG_B
from db.test_corrections_api import ESTIMATED, H0, HOUR, HOURS, MISSING, RAW, Lab, at, rows_of
from tabayyun.services.cache import RunCache

FILLED = sorted(RAW + [(h, float(h), ESTIMATED) for h in MISSING])
WORDS = {0: "good", 1: "uncertain", 2: "bad", 3: "estimated"}


@pytest.fixture
async def lab(admin_env, tmp_path):
    made = Lab(admin_env, tmp_path)
    async with made.client() as owner:
        made.sid = await made.upload(owner)
    return made


def url(lab: Lab) -> str:
    return f"/api/series/{lab.sid}/export"


def table_of(response) -> pa.Table:
    return pq.read_table(pa.BufferReader(response.content))


def csv_rows(response) -> list[tuple[int, float | None, str]]:
    """The CSV's rows as `(hour, value, quality word)`, after checking its header and times."""
    lines = response.text.splitlines()
    assert lines[0] == "ts,value,quality"
    out = []
    for line in lines[1:]:
        ts, value, quality = line.split(",")
        assert ts.startswith("2026-01-0") and ts.endswith(":00:00.000000000Z") and len(ts) == 30, ts
        hour = (int(ts[8:10]) - 1) * 24 + int(ts[11:13])
        out.append((hour, None if value == "" else float(value), quality))
    return out


def in_words(rows: list[tuple[int, float | None, int]]) -> list[tuple[int, float | None, str]]:
    return [(h, v, WORDS[q]) for h, v, q in rows]


async def test_export_parquet_and_csv(lab):
    """The whole extent of the raw layer by default, as a Parquet file with its metadata or
    as CSV with ISO times and quality in words; `from` and `to` cut a window."""
    async with lab.client(MIA) as c:  # a viewer downloads
        r = await c.get(url(lab))
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/vnd.apache.parquet"
        assert r.headers["content-disposition"] == 'attachment; filename="flow-raw.parquet"'
        assert r.headers["x-tabayyun-layer"] == "raw" and "no-store" in r.headers["cache-control"]
        table = table_of(r)
        assert [str(f.type) for f in table.schema] == ["timestamp[ns, tz=UTC]", "double", "uint8"]
        assert rows_of(table.to_batches()[0]) == RAW
        meta = {
            k.decode(): v.decode() for k, v in table.schema.metadata.items() if k.startswith(b"tabayyun.")
        }
        assert meta.pop("tabayyun.written_at").endswith("Z")
        assert meta == {
            "tabayyun.series_id": lab.sid,
            "tabayyun.external_id": "flow",
            "tabayyun.name": "flow",
            "tabayyun.unit": "",
            "tabayyun.layer": "raw",
        }
        assert (
            rows_of(
                table_of(await c.get(url(lab), params={"format": "parquet", "layer": "raw"})).to_batches()[0]
            )
            == RAW
        )

        r = await c.get(url(lab), params={"format": "csv"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "text/csv; charset=utf-8"
        assert r.headers["content-disposition"] == 'attachment; filename="flow-raw.csv"'
        assert csv_rows(r) == in_words(RAW)
        assert r.text.splitlines()[1] == "2026-01-01T00:00:00.000000000Z,0,good"

        window = {"from": at(5), "to": at(15)}
        cut = await c.get(url(lab), params=window | {"format": "csv"})
        assert csv_rows(cut) == in_words([r for r in RAW if 5 <= r[0] < 15])
        assert rows_of(table_of(await c.get(url(lab), params=window)).to_batches()[0]) == [
            r for r in RAW if 5 <= r[0] < 15
        ]


async def test_export_layers(lab):
    """A download names its layer: the corrected layer at its latest or at a version, with
    estimated and masked samples; without a correction `corrected@latest` is raw."""
    async with lab.client() as c:
        none_yet = await c.get(url(lab), params={"layer": "corrected@latest", "format": "csv"})
        assert none_yet.headers["content-disposition"] == 'attachment; filename="flow-raw.csv"'
        assert csv_rows(none_yet) == in_words(RAW)
        for method, window, params in (
            ("impute.linear", (8, 16), {"max_gap_ns": str(6 * HOUR)}),
            ("mask", (20, 22), {}),
        ):
            made = await lab.propose(c, method, *window, **params)
            assert (await c.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
    masked = [(h, None, 2) if h in (20, 21) else (h, v, q) for h, v, q in FILLED]
    async with lab.client(MIA) as c:
        latest = await c.get(url(lab), params={"layer": "corrected@latest", "format": "csv"})
        assert latest.headers["content-disposition"] == 'attachment; filename="flow-corrected-v2.csv"'
        assert latest.headers["x-tabayyun-layer"] == "corrected@v2"
        assert csv_rows(latest) == in_words(masked)
        lines = latest.text.splitlines()
        assert lines[11] == "2026-01-01T10:00:00.000000000Z,10,estimated"
        assert lines[21] == "2026-01-01T20:00:00.000000000Z,,bad"

        first = await c.get(url(lab), params={"layer": "corrected@v1"})
        assert first.headers["content-disposition"] == 'attachment; filename="flow-corrected-v1.parquet"'
        table = table_of(first)
        assert table.schema.metadata[b"tabayyun.layer"] == b"corrected@v1"
        assert rows_of(table.to_batches()[0]) == FILLED
        second = table_of(
            await c.get(url(lab), params={"layer": "corrected@v2", "from": at(18), "to": at(24)})
        )
        assert rows_of(second.to_batches()[0]) == [r for r in masked if 18 <= r[0] < 24]
        assert second.column("value").null_count == 2
        assert csv_rows(await c.get(url(lab), params={"format": "csv"})) == in_words(RAW)

        unknown = await c.get(url(lab), params={"layer": "corrected@v3"})
        assert (unknown.status_code, unknown.json()) == (422, {"detail": "unknown_layer_version"})
        wrong = await c.get(url(lab), params={"layer": "repaired"})
        assert wrong.status_code == 422 and wrong.json()["detail"][0]["field"] == "layer"
    assert await lab.layer(None) == RAW


async def test_export_limits_and_empty(lab):
    """Above the row limit 422, an empty window 404, a store that cannot be read 503; the
    format and the window are checked; strangers know nothing."""
    async with lab.client(export_max_rows=10) as c:
        large = await c.get(url(lab))
        assert (large.status_code, large.json()) == (422, {"detail": "window_too_large"})
        small = await c.get(url(lab), params={"from": at(0), "to": at(10), "format": "csv"})
        assert small.status_code == 200 and len(csv_rows(small)) == 10
        # The limit is on the rows that are read, whatever coverage estimates.
        lab.env.sql("UPDATE coverage SET rows = 1")
        assert (await c.get(url(lab))).json() == {"detail": "window_too_large"}
    async with lab.client() as c:
        empty = await c.get(url(lab), params={"from": at(HOURS + 10), "to": at(HOURS + 20)})
        assert (empty.status_code, empty.json()) == (404, {"detail": "no_data"})
        gap = await c.get(url(lab), params={"from": at(10), "to": at(13), "format": "csv"})
        assert (gap.status_code, gap.json()) == (404, {"detail": "no_data"})
        for params in (
            {"format": "xlsx"},
            {"format": ""},
            {"from": at(0)},
            {"to": at(5)},
            {"from": at(5), "to": at(5)},
            {"from": "yesterday", "to": at(5)},
        ):
            assert (await c.get(url(lab), params=params)).status_code == 422, params
        iso = await c.get(
            url(lab), params={"from": "2026-01-01T00:00:00Z", "to": str(H0 + 2 * HOUR), "format": "csv"}
        )
        assert csv_rows(iso) == in_words(RAW[:2])
        for missing in ("nope", "00000000-0000-0000-0000-00000000dead"):
            assert (await c.get(f"/api/series/{missing}/export")).status_code == 404

        good = lab.app.state.run_cache
        lab.app.state.run_cache = RunCache(
            {"url": "s3://Not_A_Bucket", "s3_access_key_id": "k", "s3_secret_access_key": "s"}
        )
        down = await c.get(url(lab))
        assert (down.status_code, down.json()) == (503, {"detail": "cache_unavailable"})
        lab.app.state.run_cache = good

        # A series the cache holds nothing of.
        lab.env.sql("DELETE FROM coverage WHERE series_id = :s", s=lab.sid)
        nothing = await c.get(url(lab))
        assert (nothing.status_code, nothing.json()) == (404, {"detail": "no_data"})
    async with lab.client(NED) as stranger:
        assert (await stranger.get(url(lab))).status_code == 404
    async with lab.client(BOB, org=ORG_B) as other_org:
        assert (await other_org.get(url(lab))).status_code == 404
