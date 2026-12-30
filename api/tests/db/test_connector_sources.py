"""`clickhouse`, `cognite` and `sitewise` sources end to end against their fake systems (spec
092): create each through the API with its config and credentials, check it, search and
register points, fetch a day, run a dataset over it, and what the API refuses."""

from __future__ import annotations

import base64
import os
from datetime import timedelta
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

import clickhouse_fake
import cognite_fake
import sitewise_fake
from connector_fakes import DAY0, PUBLIC_IP
from tabayyun.connectors import NetPolicy
from tabayyun.main import create_app
from tenancy import app_settings

WINDOW = {"start": DAY0.isoformat(), "end": (DAY0 + timedelta(days=1)).isoformat()}
# type → (config, credentials, search query, the points to register with their rows in the day)
SYSTEMS: dict[str, tuple[dict[str, Any], dict[str, Any], str, dict[str, int]]] = {
    "clickhouse": (
        clickhouse_fake.CONFIG,
        clickhouse_fake.CREDENTIALS,
        "pv",
        {clickhouse_fake.FLOW: 1440, clickhouse_fake.LEVEL: 288, clickhouse_fake.TEMPERATURE: 144},
    ),
    "cognite": (
        cognite_fake.CONFIG,
        cognite_fake.CREDENTIALS,
        "1",
        {cognite_fake.FLOW: 1440, cognite_fake.LEVEL: 288, cognite_fake.RUNNING: 144},
    ),
    "sitewise": (
        sitewise_fake.CONFIG,
        sitewise_fake.CREDENTIALS,
        "/plant/pump1/",
        {sitewise_fake.PRESSURE: 1440, sitewise_fake.RUNNING: 144, sitewise_fake.STARTS: 96},
    ),
}
SECRETS = (
    clickhouse_fake.PASSWORD,
    cognite_fake.CLIENT_SECRET,
    sitewise_fake.SECRET_ACCESS_KEY,
)


class Systems:
    """The three fake systems behind one transport, each under its own host names."""

    def __init__(self) -> None:
        self.clickhouse = clickhouse_fake.FakeClickHouse()
        self.cognite = cognite_fake.FakeCognite()
        self.sitewise = sitewise_fake.FakeSiteWise()
        self.hosts = {
            f"{clickhouse_fake.HOST}:8443": self.clickhouse.handler,
            cognite_fake.CDF_HOST: self.cognite.handler,
            cognite_fake.IDP_HOST: self.cognite.handler,
            sitewise_fake.API_HOST: self.sitewise.handler,
            sitewise_fake.DATA_HOST: self.sitewise.handler,
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        return self.hosts[request.headers["host"]](request)

    def policy(self) -> NetPolicy:
        names = {host.split(":")[0] for host in self.hosts}

        async def resolve(host: str, port: int) -> list[str]:
            if host not in names:
                raise OSError("no such host")
            return [PUBLIC_IP]

        return NetPolicy(resolver=resolve, transport=httpx.MockTransport(self.handler))

    def problems(self) -> list[str]:
        return [
            *self.clickhouse.problems,
            *self.cognite.problems,
            *self.sitewise.problems,
            *self.sitewise.refused,
        ]


@pytest.fixture
async def api(db_url, fresh_schema, tmp_path):
    """A client of an app with inline jobs, a master key and the three fake systems behind its policy."""
    fresh_schema("auto")
    systems = Systems()
    app = create_app(
        app_settings(
            db_url,
            inline_jobs=True,
            cache_url=str(tmp_path),
            master_key=base64.b64encode(os.urandom(32)).decode(),
        )
    )
    app.state.net_policy = systems.policy()
    client = AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    )
    async with client:
        yield client, systems
    await app.state.engine.dispose()


async def job(client, source_id, path, body):
    r = await client.post(f"/api/sources/{source_id}/{path}", json=body)
    assert r.status_code == 202, r.text
    return (await client.get(f"/api/sources/{source_id}/fetches/{r.json()['id']}")).json()


async def create(client, kind: str) -> str:
    config, credentials, _, _ = SYSTEMS[kind]
    source = await client.post("/api/sources", json={"type": kind, "name": kind, "config": config})
    assert source.status_code == 201, source.text
    source_id = source.json()["id"]
    stored = await client.put(f"/api/sources/{source_id}/credentials", json=credentials)
    assert stored.status_code == 204, stored.text
    return source_id


@pytest.mark.parametrize("kind", sorted(SYSTEMS))
async def test_create_check_search_register_fetch_and_run(api, kind):
    client, systems = api
    _, _, query, points = SYSTEMS[kind]
    source_id = await create(client, kind)
    detail = (await client.get(f"/api/sources/{source_id}")).json()
    assert (detail["type"], detail["connector"], detail["credentials"]["set"]) == (kind, True, True)
    assert detail["health"]["status"] == "unknown"
    listed = (await client.get("/api/sources")).json()["items"]
    assert [(s["type"], s["connector"]) for s in listed] == [(kind, True)]

    check = await job(client, source_id, "check", None)
    assert check["status"] == "succeeded", check
    assert (await client.get(f"/api/sources/{source_id}")).json()["health"]["status"] == "ok"

    found = await job(client, source_id, "search", {"query": query})
    assert found["status"] == "succeeded", found
    offered = {i["external_id"]: i for i in found["result"]["items"]}
    assert set(points) <= set(offered)
    registered = await client.post(
        f"/api/sources/{source_id}/series",
        json=[{"external_id": p, "name": offered[p]["name"], "unit": offered[p]["unit"]} for p in points],
    )
    assert registered.json() == {"created": len(points), "existing": 0}
    items = (await client.get("/api/series", params={"source_id": source_id})).json()["items"]
    series = {s["external_id"]: s for s in items}

    fetch = await job(client, source_id, "fetches", WINDOW)
    assert (fetch["status"], fetch["rows"], fetch["error"]) == ("succeeded", sum(points.values()), None), (
        fetch
    )
    # A second fetch of the same day finds it covered and calls nothing.
    again = await job(client, source_id, "fetches", WINDOW)
    assert (again["status"], again["calls"], again["rows"]) == ("succeeded", 0, 0)

    dataset = await client.post(
        "/api/datasets",
        json={"name": f"{kind} day", "series_ids": [s["id"] for s in series.values()], "window": WINDOW},
    )
    assert dataset.status_code == 201, dataset.text
    run = await client.post("/api/runs", json={"dataset_id": dataset.json()["id"], "now": WINDOW["end"]})
    result = (await client.get(f"/api/runs/{run.json()['id']}")).json()
    assert result["status"] == "succeeded", result
    assert "fetch_errors" not in result["stats"] and result["stats"]["missing"] == {}
    assert systems.problems() == []

    # Nothing the API answered holds a secret.
    answers = [detail, check, found, fetch, (await client.get(f"/api/sources/{source_id}")).json()]
    assert not any(secret in str(answer) for secret in SECRETS for answer in answers)


@pytest.mark.parametrize("kind", sorted(SYSTEMS))
async def test_an_unknown_point_ends_the_fetch_partial_and_the_others_are_fetched(api, kind):
    client, _ = api
    _, _, _, points = SYSTEMS[kind]
    source_id = await create(client, kind)
    first = next(iter(points))
    body = [{"external_id": first, "name": "known"}, {"external_id": "no-such-point", "name": "unknown"}]
    assert (await client.post(f"/api/sources/{source_id}/series", json=body)).json()["created"] == 2
    fetch = await job(client, source_id, "fetches", WINDOW)
    assert (fetch["status"], fetch["rows"]) == ("partial", points[first]), fetch
    assert fetch["error"].startswith("1 point(s) failed:")
    assert len(fetch["result"]["point_errors"]) == 1


async def test_refused_credentials_land_in_health_without_the_credentials(api):
    client, systems = api
    systems.clickhouse.fail = "authentication_failed"
    systems.cognite.token_fail = "invalid_client"
    systems.sitewise.fail = "invalid_signature"
    expected = {
        "clickhouse": "ClickHouse refused the credentials",
        "cognite": "the identity provider refused the client credentials (invalid_client)",
        "sitewise": "AWS IoT SiteWise refused the credentials (InvalidSignatureException)",
    }
    for kind, message in expected.items():
        source_id = await create(client, kind)
        check = await job(client, source_id, "check", None)
        assert (check["status"], check["error"]) == ("failed", message)
        health = (await client.get(f"/api/sources/{source_id}")).json()["health"]
        assert health["last_error"]["retryable"] is False


@pytest.mark.parametrize(
    ("kind", "config", "field"),
    [
        ("clickhouse", {"table": "obs`; DROP TABLE x"}, "table"),
        ("clickhouse", {"point_column": "a b"}, "point_column"),
        ("clickhouse", {"surprise": 1}, "surprise"),
        ("cognite", {"token_url": "http://login.example.com/token"}, "token_url"),
        ("cognite", {"project": "a/b"}, "project"),
        ("sitewise", {"region": "eu-central-1.evil.example"}, "region"),
        ("sitewise", {"endpoint": "https://x"}, "endpoint"),
    ],
)
async def test_an_invalid_config_is_refused_naming_the_field(api, kind, config, field):
    client, _ = api
    body = {"type": kind, "name": "bad", "config": {**SYSTEMS[kind][0], **config}}
    r = await client.post("/api/sources", json=body)
    assert (r.status_code, r.json()["detail"]) == (422, "invalid_config"), r.text
    assert [e["loc"] for e in r.json()["errors"]] == [[field]]


@pytest.mark.parametrize(
    ("kind", "credentials"),
    [
        ("clickhouse", {"username": "u"}),
        ("clickhouse", {"kind": "basic", "username": "u", "password": "p"}),
        ("cognite", {"client_id": "c"}),
        ("sitewise", {"access_key_id": "AKIAIOSFODNN7EXAMPLE"}),
        ("sitewise", {"access_key_id": "AKIDTOOBRIEF", "secret_access_key": "fixture-only"}),
    ],
)
async def test_invalid_credentials_are_refused_without_echoing_them(api, kind, credentials):
    client, _ = api
    source = await client.post("/api/sources", json={"type": kind, "name": "s", "config": SYSTEMS[kind][0]})
    r = await client.put(f"/api/sources/{source.json()['id']}/credentials", json=credentials)
    assert r.status_code == 422, r.text
    assert not any(str(value) in r.text for value in credentials.values() if len(str(value)) > 1)
    assert (await client.get(f"/api/sources/{source.json()['id']}")).json()["credentials"]["set"] is False


async def test_what_each_type_supports(api):
    """Metadata import is CDF's alone; none of the three can be written to (spec 085 is out of
    scope), so none is a historian publish target's source."""
    client, _ = api
    answers = {}
    for kind in sorted(SYSTEMS):
        source_id = await create(client, kind)
        answers[kind] = (await client.post(f"/api/sources/{source_id}/metadata", json={})).status_code
    assert answers == {"clickhouse": 409, "cognite": 202, "sitewise": 409}


async def test_cognite_metadata_import_fills_unit_and_keeps_the_assets_id(api):
    client, _ = api
    source_id = await create(client, "cognite")
    points = [{"external_id": cognite_fake.FLOW, "name": "flow"}]
    await client.post(f"/api/sources/{source_id}/series", json=points)
    imported = await job(client, source_id, "metadata", {})
    assert imported["status"] == "succeeded", imported
    [series] = (await client.get("/api/series", params={"source_id": source_id})).json()["items"]
    detail = (await client.get(f"/api/series/{series['id']}")).json()
    assert detail["unit"] == "m3/h"
    assert detail["metadata"]["cognite"]["asset_id"] == 6191827428964450
    assert detail["metadata"]["cognite"]["metadata"] == {"site": "Plant A", "source": "historian"}
