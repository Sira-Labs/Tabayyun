"""Monthly estimated share of a metering group (spec 058), against the database and cache."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text

from db.test_corrections_api import HOUR, lab  # noqa: F401
from tabayyun.db.models import DEFAULT_WORKSPACE_ID
from tabayyun.main import create_app
from tenancy import app_settings

# 21:00Z on 31 March 2026 is 23:00 in Berlin (CEST, +2 from 29 March): the local April begins
# at 22:00Z, so of this series' sixteen quarter-hours (21:00Z to 00:45Z) four are in March and
# twelve in April, while in UTC twelve are in March and four in April.
START0 = datetime(2026, 3, 31, 21, 0, tzinfo=UTC)
N = 16
ESTIMATED = {0, 5, 8, 12, 13}


@pytest.fixture
def app(db_url, fresh_schema, tmp_path):
    fresh_schema("auto")
    return create_app(app_settings(db_url, inline_jobs=True, cache_url=str(tmp_path)))


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        yield c
    await app.state.engine.dispose()


def set_timezone(db_url: str, timezone: str) -> None:
    """The default workspace's timezone, as the admin API would set it (no admin login here)."""
    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE workspaces SET timezone = :tz WHERE id = :id"),
            {"tz": timezone, "id": DEFAULT_WORKSPACE_ID},
        )
    engine.dispose()


async def upload(client: AsyncClient, rows: list[str], series_id: str) -> str:
    csv = ("\n".join(rows) + "\n").encode()
    r = await client.post(
        "/api/runs",
        files={"file": ("f.csv", csv, "text/csv")},
        data={"series_id": series_id, "quality_col": "quality"},
    )
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded", run
    return run["series"][0]["id"]


async def meter(client: AsyncClient) -> tuple[str, str, str]:
    """An interval series of twelve quarter-hours with four estimated samples, a register
    series and the metering group of the two; returns `(interval id, register id, group id)`."""
    interval_rows = ["ts,value,quality"]
    for i in range(N):
        stamp = (START0 + timedelta(minutes=15 * i)).isoformat()
        quality = "estimated" if i in ESTIMATED else "good"
        interval_rows.append(f"{stamp},{1.0 + i},{quality}")
    register_rows = ["ts,value,quality"]
    for i in range(N):
        stamp = (START0 + timedelta(minutes=15 * i)).isoformat()
        register_rows.append(f"{stamp},{10.0 * i},good")
    interval = await upload(client, interval_rows, "m1")
    register = await upload(client, register_rows, "m1-reg")
    r = await client.post(
        "/api/series-groups",
        json={
            "name": "Meter 1",
            "kind": "metering",
            "members": [
                {"series_id": interval, "role": "interval"},
                {"series_id": register, "role": "register"},
            ],
            "params": {"multiplier": 1},
        },
    )
    assert r.status_code == 201, r.text
    return interval, register, r.json()["id"]


async def test_estimated_share_months_follow_the_workspace_timezone(client, db_url) -> None:
    """The month buckets are the workspace's local months: Berlin puts the 22:00Z samples in
    April, UTC keeps them in March."""
    interval, _, group = await meter(client)
    url = f"/api/series-groups/{group}/estimated-share"

    set_timezone(db_url, "Europe/Berlin")
    r = await client.get(url, params={"year": 2026})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["group_id"], body["group_name"], body["series_id"]) == (group, "Meter 1", interval)
    assert (body["year"], body["timezone"], body["layer"], body["layer_version"]) == (
        2026,
        "Europe/Berlin",
        "raw",
        None,
    )
    assert body["months"] == [
        {"month": "2026-03", "intervals": 4, "estimated": 1, "share": 0.25},
        {"month": "2026-04", "intervals": 12, "estimated": 4, "share": 4 / 12},
    ]

    set_timezone(db_url, "UTC")
    r = await client.get(url, params={"year": 2026})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["timezone"] == "UTC"
    assert body["months"] == [
        {"month": "2026-03", "intervals": 12, "estimated": 3, "share": 0.25},
        {"month": "2026-04", "intervals": 4, "estimated": 2, "share": 0.5},
    ]


async def test_estimated_share_reads_the_corrected_layer(lab) -> None:  # noqa: F811
    """`layer=corrected@latest` reads the approved correction: its three filled hours are
    estimated, the raw layer has none."""
    async with lab.client() as c:
        rows = ["ts,value,quality"] + [
            f"{(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=h)).isoformat()},{10.0 * h},good"
            for h in range(48)
        ]
        r = await c.post(
            "/api/runs",
            files={"file": ("r.csv", ("\n".join(rows) + "\n").encode(), "text/csv")},
            data={"series_id": "register", "quality_col": "quality"},
        )
        assert r.status_code == 202, r.text
        register = (await c.get(f"/api/runs/{r.json()['id']}")).json()["series"][0]["id"]
        made = await lab.propose(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        assert (await c.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
        r = await c.post(
            "/api/series-groups",
            json={
                "name": "Lab meter",
                "kind": "metering",
                "members": [
                    {"series_id": lab.sid, "role": "interval"},
                    {"series_id": register, "role": "register"},
                ],
            },
        )
        assert r.status_code == 201, r.text
        group = r.json()["id"]
        url = f"/api/series-groups/{group}/estimated-share"

        raw = (await c.get(url, params={"year": 2026})).json()
        assert (raw["layer"], raw["layer_version"]) == ("raw", None)
        assert raw["months"] == [{"month": "2026-01", "intervals": 45, "estimated": 0, "share": 0.0}]

        fixed = (await c.get(url, params={"year": 2026, "layer": "corrected@latest"})).json()
        assert (fixed["layer"], fixed["layer_version"]) == ("corrected@latest", 1)
        assert fixed["months"] == [{"month": "2026-01", "intervals": 48, "estimated": 3, "share": 0.0625}]

        v1 = (await c.get(url, params={"year": 2026, "layer": "corrected@v1"})).json()
        assert v1["layer_version"] == 1 and v1["months"][0]["estimated"] == 3


async def test_estimated_share_refusals(client) -> None:
    """404 for an unknown group, 422 for a group that is not metering, a bad layer, an
    unknown version, a year outside the range and a missing year."""
    interval, register, group = await meter(client)
    url = f"/api/series-groups/{group}/estimated-share"

    related = await client.post(
        "/api/series-groups",
        json={
            "name": "pair",
            "kind": "related",
            "members": [
                {"series_id": interval, "role": "member"},
                {"series_id": register, "role": "member"},
            ],
        },
    )
    assert related.status_code == 201, related.text
    r = await client.get(f"/api/series-groups/{related.json()['id']}/estimated-share", params={"year": 2026})
    assert r.status_code == 422 and r.json()["detail"][0]["field"] == "kind", r.text

    assert (await client.get(url, params={"year": 2026})).status_code == 200
    missing = await client.get(
        "/api/series-groups/00000000-0000-0000-0000-000000000000/estimated-share",
        params={"year": 2026},
    )
    assert missing.status_code == 404
    assert (
        await client.get("/api/series-groups/nope/estimated-share", params={"year": 2026})
    ).status_code == 404

    bad_layer = await client.get(url, params={"year": 2026, "layer": "gold"})
    assert bad_layer.status_code == 422 and bad_layer.json()["detail"][0]["field"] == "layer"
    no_version = await client.get(url, params={"year": 2026, "layer": "corrected@v1"})
    assert (no_version.status_code, no_version.json()["detail"]) == (422, "unknown_layer_version")
    assert (await client.get(url, params={"year": 1969})).status_code == 422
    # Without `year` the current year of the workspace's zone is answered for.
    now = await client.get(url)
    assert now.status_code == 200 and isinstance(now.json()["year"], int)
    empty = await client.get(url, params={"year": 2025})
    assert empty.status_code == 200 and empty.json()["months"] == []
