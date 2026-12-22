"""Series groups API (spec 008): validation, conflicts, filters, updates and deletion."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from tabayyun.main import create_app
from tenancy import app_settings

HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def app(db_url, fresh_schema):
    """App on a fresh schema, executing jobs inline."""
    fresh_schema("auto")
    return create_app(app_settings(db_url, inline_jobs=True))


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        yield c
    await app.state.engine.dispose()


async def _series(client, name: str) -> str:
    """Upload 24 hourly rows as series `name` and return its id."""
    rows = ["ts,value"] + [f"{(HOUR0 + timedelta(hours=h)).isoformat()},{h % 5}" for h in range(24)]
    r = await client.post(
        "/api/runs",
        files={"file": ("f.csv", ("\n".join(rows) + "\n").encode(), "text/csv")},
        data={"series_id": name},
    )
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded", run
    return run["series"][0]["id"]


@pytest.fixture
async def ids(client) -> dict[str, str]:
    return {name: await _series(client, name) for name in ("pt-a", "pt-b", "pt-c", "pt-d")}


def _members(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    return [{"series_id": s, "role": r} for s, r in pairs]


async def test_create_read_list_and_filter(client, ids):
    body = {
        "name": "PT-101",
        "kind": "redundant",
        "members": _members((ids["pt-a"], "member"), (ids["pt-b"], "member")),
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "redundant" and group["params"] == {}
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "member"),
        ("pt-b", "member"),
    ]
    assert (await client.get(f"/api/series-groups/{group['id']}")).json() == group

    balance = {
        "name": "Balance",
        "kind": "balance",
        "members": _members((ids["pt-c"], "input"), (ids["pt-a"], "output")),
        "params": {"loss_max": 0.03},
    }
    assert (await client.post("/api/series-groups", json=balance)).status_code == 201
    listed = (await client.get("/api/series-groups")).json()
    assert [g["name"] for g in listed["items"]] == ["Balance", "PT-101"] and listed["next_cursor"] is None
    only_b = (await client.get("/api/series-groups", params={"series_id": ids["pt-b"]})).json()
    assert [g["name"] for g in only_b["items"]] == ["PT-101"]
    page = (await client.get("/api/series-groups", params={"limit": 1})).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    rest = (await client.get("/api/series-groups", params={"limit": 1, "cursor": page["next_cursor"]})).json()
    assert [g["name"] for g in rest["items"]] == ["PT-101"]
    assert (await client.get("/api/series-groups", params={"series_id": "nope"})).status_code == 422
    assert (await client.get("/api/series-groups", params={"cursor": "nope"})).status_code == 422


async def test_metering_group_create_read_and_patch(client, ids):
    """Spec 042: a meter's interval, register and reactive series with the meter's params."""
    body = {
        "name": "Meter 7",
        "kind": "metering",
        "members": _members((ids["pt-a"], "interval"), (ids["pt-b"], "register"), (ids["pt-c"], "reactive")),
        "params": {"multiplier": 40, "rollover": 100000},
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "metering" and group["params"] == {"multiplier": 40, "rollover": 100000}
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "interval"),
        ("pt-b", "register"),
        ("pt-c", "reactive"),
    ]
    assert (await client.get(f"/api/series-groups/{group['id']}")).json() == group
    listed = (await client.get("/api/series-groups", params={"series_id": ids["pt-b"]})).json()
    assert [g["kind"] for g in listed["items"]] == ["metering"]
    # The members of a stored meter follow the same rules: the register may go, the interval not.
    pair = _members((ids["pt-a"], "interval"), (ids["pt-c"], "reactive"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": pair})
    assert r.status_code == 200, r.text
    assert [m["role"] for m in r.json()["members"]] == ["interval", "reactive"]
    without = _members((ids["pt-b"], "register"), (ids["pt-c"], "reactive"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": without})
    assert r.status_code == 422 and "exactly one interval series" in r.json()["detail"][0]["msg"]
    # A role that no kind knows is refused by the body's schema.
    odd = {**body, "name": "Meter 8", "members": _members((ids["pt-a"], "interval"), (ids["pt-b"], "meter"))}
    assert (await client.post("/api/series-groups", json=odd)).status_code == 422
    assert (await client.post("/api/series-groups", json={**body, "kind": "meter"})).status_code == 422


async def test_irradiance_group_create_read_and_patch(client, ids):
    """Spec 043: the global, direct and diffuse irradiance of one site."""
    body = {
        "name": "Site 3",
        "kind": "irradiance",
        "members": _members((ids["pt-a"], "ghi"), (ids["pt-b"], "dni"), (ids["pt-c"], "dhi")),
        "params": {"sum_tolerance": 0.1},
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "irradiance" and group["params"] == {"sum_tolerance": 0.1}
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "ghi"),
        ("pt-b", "dni"),
        ("pt-c", "dhi"),
    ]
    assert (await client.get(f"/api/series-groups/{group['id']}")).json() == group
    listed = (await client.get("/api/series-groups", params={"series_id": ids["pt-c"]})).json()
    assert [g["kind"] for g in listed["items"]] == ["irradiance"]
    # The members of a stored site follow the same rules: DNI may go, GHI not.
    pair = _members((ids["pt-a"], "ghi"), (ids["pt-c"], "dhi"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": pair})
    assert r.status_code == 200, r.text
    assert [m["role"] for m in r.json()["members"]] == ["ghi", "dhi"]
    without = _members((ids["pt-b"], "dni"), (ids["pt-c"], "dhi"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": without})
    assert r.status_code == 422 and "exactly one ghi series" in r.json()["detail"][0]["msg"]
    # A role that no kind knows is refused by the body's schema.
    odd = {**body, "name": "Site 4", "members": _members((ids["pt-a"], "ghi"), (ids["pt-b"], "poa"))}
    assert (await client.post("/api/series-groups", json=odd)).status_code == 422
    assert (await client.post("/api/series-groups", json={**body, "kind": "solar"})).status_code == 422


async def test_turbine_group_create_read_and_patch(client, ids):
    """Spec 044: the power of a wind turbine and the wind speed at it."""
    body = {
        "name": "WT 1",
        "kind": "turbine",
        "members": _members((ids["pt-a"], "power"), (ids["pt-b"], "wind_speed")),
        "params": {"rated_power": 2050, "cut_in": 3.5},
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "turbine" and group["params"] == {"rated_power": 2050, "cut_in": 3.5}
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "power"),
        ("pt-b", "wind_speed"),
    ]
    assert (await client.get(f"/api/series-groups/{group['id']}")).json() == group
    listed = (await client.get("/api/series-groups", params={"series_id": ids["pt-b"]})).json()
    assert [g["kind"] for g in listed["items"]] == ["turbine"]
    # The members of a stored turbine follow the same rules: another wind-speed series may take
    # the place of the first, a second power series may not.
    other = _members((ids["pt-a"], "power"), (ids["pt-c"], "wind_speed"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": other})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "power"),
        ("pt-c", "wind_speed"),
    ]
    twins = _members((ids["pt-a"], "power"), (ids["pt-c"], "power"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": twins})
    assert r.status_code == 422
    assert "exactly one power and one wind_speed series" in r.json()["detail"][0]["msg"]
    # Spec 065: an optional ambient temperature joins a turbine, at most one.
    hot = _members((ids["pt-a"], "power"), (ids["pt-c"], "wind_speed"), (ids["pt-b"], "temperature"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": hot})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "power"),
        ("pt-c", "wind_speed"),
        ("pt-b", "temperature"),
    ]
    twice = _members(
        (ids["pt-a"], "power"),
        (ids["pt-b"], "wind_speed"),
        (ids["pt-c"], "temperature"),
        (ids["pt-d"], "temperature"),
    )
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": twice})
    assert r.status_code == 422
    assert "at most one temperature series" in r.json()["detail"][0]["msg"]
    # Spec 069: the IEC filter's roles join a turbine, at most one each.
    iec = _members(
        (ids["pt-a"], "power"),
        (ids["pt-b"], "wind_speed"),
        (ids["pt-c"], "temperature"),
        (ids["pt-d"], "air_pressure"),
    )
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": iec})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "power"),
        ("pt-b", "wind_speed"),
        ("pt-c", "temperature"),
        ("pt-d", "air_pressure"),
    ]
    for role in ("air_pressure", "wind_direction", "status", "event_log"):
        dup = _members(
            (ids["pt-a"], "power"),
            (ids["pt-b"], "wind_speed"),
            (ids["pt-c"], role),
            (ids["pt-d"], role),
        )
        r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": dup})
        assert r.status_code == 422, r.text
        assert f"at most one {role} series" in r.json()["detail"][0]["msg"]
    # Spec 072: the turbine's event log joins a turbine, at most one.
    logged = _members(
        (ids["pt-a"], "power"),
        (ids["pt-b"], "wind_speed"),
        (ids["pt-d"], "event_log"),
    )
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": logged})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "power"),
        ("pt-b", "wind_speed"),
        ("pt-d", "event_log"),
    ]
    # A role that no kind knows is refused by the body's schema.
    odd = {**body, "name": "WT 2", "members": _members((ids["pt-a"], "power"), (ids["pt-b"], "wind"))}
    assert (await client.post("/api/series-groups", json=odd)).status_code == 422
    assert (await client.post("/api/series-groups", json={**body, "kind": "windfarm"})).status_code == 422


async def test_reference_group_create_read_and_patch(client, ids):
    """Spec 067: the plant's irradiance sensor and a reference measurement of the same."""
    body = {
        "name": "Plant reference",
        "kind": "reference",
        "members": _members((ids["pt-a"], "plant"), (ids["pt-b"], "reference")),
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "reference" and group["params"] == {}
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "plant"),
        ("pt-b", "reference"),
    ]
    read = (await client.get(f"/api/series-groups/{group['id']}")).json()
    assert (read["id"], read["kind"], read["params"]) == (group["id"], "reference", {})
    assert read["members"] == group["members"]
    listed = (await client.get("/api/series-groups", params={"series_id": ids["pt-b"]})).json()
    assert [g["kind"] for g in listed["items"]] == ["reference"]
    # The members of a stored reference follow the same rules: another reference series may
    # take the place of the first, a second plant series may not.
    other = _members((ids["pt-a"], "plant"), (ids["pt-c"], "reference"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": other})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "plant"),
        ("pt-c", "reference"),
    ]
    twins = _members((ids["pt-a"], "plant"), (ids["pt-c"], "plant"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": twins})
    assert r.status_code == 422
    assert "exactly one plant and one reference series" in r.json()["detail"][0]["msg"]
    # Spec 068: a power member may join, one only.
    with_power = _members((ids["pt-a"], "plant"), (ids["pt-c"], "reference"), (ids["pt-d"], "power"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": with_power})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "plant"),
        ("pt-c", "reference"),
        ("pt-d", "power"),
    ]
    two_power = _members(
        (ids["pt-a"], "plant"),
        (ids["pt-b"], "reference"),
        (ids["pt-c"], "power"),
        (ids["pt-d"], "power"),
    )
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": two_power})
    assert r.status_code == 422
    assert "at most one power series" in r.json()["detail"][0]["msg"]


async def test_statistics_group_create_read_and_patch(client, ids):
    """Spec 071: a signal's mean with its min, max and std channels."""
    body = {
        "name": "Wind speed statistics",
        "kind": "statistics",
        "members": _members(
            (ids["pt-a"], "mean"), (ids["pt-b"], "min"), (ids["pt-c"], "max"), (ids["pt-d"], "std")
        ),
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "statistics" and group["params"] == {}
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "mean"),
        ("pt-b", "min"),
        ("pt-c", "max"),
        ("pt-d", "std"),
    ]
    read = (await client.get(f"/api/series-groups/{group['id']}")).json()
    assert (read["id"], read["kind"], read["params"]) == (group["id"], "statistics", {})
    assert read["members"] == group["members"]
    listed = (await client.get("/api/series-groups", params={"series_id": ids["pt-b"]})).json()
    assert [g["kind"] for g in listed["items"]] == ["statistics"]
    # A channel may be left out; a second mean may not; the stored group follows the rules.
    two = _members((ids["pt-a"], "mean"), (ids["pt-b"], "std"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": two})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "mean"),
        ("pt-b", "std"),
    ]
    no_mean = _members((ids["pt-b"], "min"), (ids["pt-c"], "max"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": no_mean})
    assert r.status_code == 422
    assert "exactly one mean series" in r.json()["detail"][0]["msg"]
    two_min = _members((ids["pt-a"], "mean"), (ids["pt-b"], "min"), (ids["pt-c"], "min"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": two_min})
    assert r.status_code == 422
    assert "at most one min, one max and one std series" in r.json()["detail"][0]["msg"]


async def test_well_group_create_read_and_patch(client, ids):
    """Spec 073: a well's signals and the state series that says when it is shut in."""
    body = {
        "name": "Well 3W-1",
        "kind": "well",
        "members": _members((ids["pt-a"], "signal"), (ids["pt-b"], "signal"), (ids["pt-c"], "state")),
        "params": {"state_max": 0.5, "hold": "2m"},
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "well" and group["params"] == {"state_max": 0.5, "hold": "2m"}
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "signal"),
        ("pt-b", "signal"),
        ("pt-c", "state"),
    ]
    read = (await client.get(f"/api/series-groups/{group['id']}")).json()
    assert (read["id"], read["kind"], read["params"]) == (group["id"], "well", body["params"])
    assert read["members"] == group["members"]
    listed = (await client.get("/api/series-groups", params={"series_id": ids["pt-b"]})).json()
    assert [g["kind"] for g in listed["items"]] == ["well"]
    # The signal count is free; the state is exactly one and its role stays.
    r = await client.patch(
        f"/api/series-groups/{group['id']}",
        json={"members": _members((ids["pt-a"], "signal"), (ids["pt-d"], "state"))},
    )
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "signal"),
        ("pt-d", "state"),
    ]
    no_state = _members((ids["pt-a"], "signal"), (ids["pt-b"], "signal"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": no_state})
    assert r.status_code == 422
    assert "exactly one state series" in r.json()["detail"][0]["msg"]
    two_states = _members((ids["pt-a"], "signal"), (ids["pt-b"], "state"), (ids["pt-c"], "state"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": two_states})
    assert r.status_code == 422
    assert "exactly one state series" in r.json()["detail"][0]["msg"]
    # Spec 077: the choke and the flow a well group's choke-vs-flow check reads are roles of
    # the same group, at most one of each; a group may also hold them without a signal.
    both = _members(
        (ids["pt-a"], "signal"),
        (ids["pt-b"], "state"),
        (ids["pt-c"], "choke"),
        (ids["pt-d"], "flow"),
    )
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": both})
    assert r.status_code == 200, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-a", "signal"),
        ("pt-b", "state"),
        ("pt-c", "choke"),
        ("pt-d", "flow"),
    ]
    pair = _members((ids["pt-b"], "state"), (ids["pt-c"], "choke"), (ids["pt-d"], "flow"))
    r = await client.post("/api/series-groups", json={"name": "Well 3W-2", "kind": "well", "members": pair})
    assert r.status_code == 201, r.text
    assert [(m["external_id"], m["role"]) for m in r.json()["members"]] == [
        ("pt-b", "state"),
        ("pt-c", "choke"),
        ("pt-d", "flow"),
    ]
    two_chokes = _members((ids["pt-b"], "state"), (ids["pt-c"], "choke"), (ids["pt-d"], "choke"))
    r = await client.post(
        "/api/series-groups", json={"name": "Well 3W-3", "kind": "well", "members": two_chokes}
    )
    assert r.status_code == 422
    assert "at most one choke and one flow series" in r.json()["detail"][0]["msg"]


async def test_proving_and_alarm_group_create_read_and_patch(client, ids):
    """Spec 082: a meter's proving history (factor, min, max) and an operator area's alarms."""
    proving = {
        "name": "Meter 7 proving",
        "kind": "proving",
        "members": _members((ids["pt-a"], "factor"), (ids["pt-b"], "min"), (ids["pt-c"], "max")),
    }
    r = await client.post("/api/series-groups", json=proving)
    assert r.status_code == 201, r.text
    group = r.json()
    assert group["kind"] == "proving"
    assert [(m["external_id"], m["role"]) for m in group["members"]] == [
        ("pt-a", "factor"),
        ("pt-b", "min"),
        ("pt-c", "max"),
    ]
    read = (await client.get(f"/api/series-groups/{group['id']}")).json()
    assert (read["id"], read["kind"]) == (group["id"], "proving")
    # The roles are exactly one factor, one min and one max.
    no_max = _members((ids["pt-a"], "factor"), (ids["pt-b"], "min"))
    r = await client.patch(f"/api/series-groups/{group['id']}", json={"members": no_max})
    assert r.status_code == 422
    assert "exactly one factor, one min and one max series" in r.json()["detail"][0]["msg"]
    alarm = {
        "name": "Area 1 alarms",
        "kind": "alarm",
        "members": _members((ids["pt-a"], "member"), (ids["pt-b"], "member")),
    }
    r = await client.post("/api/series-groups", json=alarm)
    assert r.status_code == 201, r.text
    assert r.json()["kind"] == "alarm"
    assert [m["role"] for m in r.json()["members"]] == ["member", "member"]


@pytest.mark.parametrize(
    ("kind", "roles", "field", "message"),
    [
        ("related", ["member"], "members", "needs 2 to 32 members, has 1"),
        ("redundant", ["member", "input"], "members", "role `member` only"),
        ("balance", ["input", "member"], "members", "roles `input` and `output` only"),
        ("balance", ["input", "input"], "members", "at least one input and one output"),
        ("balance", ["input", "register"], "members", "roles `input` and `output` only"),
        ("related", ["member", "interval"], "members", "role `member` only"),
        # Spec 042: a meter has exactly one interval series, and at most one of the others.
        ("metering", ["interval"], "members", "needs 2 to 32 members, has 1"),
        ("metering", ["interval", "member"], "members", "roles `interval`, `register` and `reactive` only"),
        ("metering", ["interval", "output"], "members", "roles `interval`, `register` and `reactive` only"),
        ("metering", ["register", "reactive"], "members", "exactly one interval series"),
        ("metering", ["interval", "interval"], "members", "exactly one interval series"),
        ("metering", ["interval", "register", "register"], "members", "at most one register"),
        ("metering", ["interval", "reactive", "reactive"], "members", "one register and one reactive"),
        # Spec 043: a site has exactly one GHI series, and at most one of the others.
        ("irradiance", ["ghi"], "members", "needs 2 to 32 members, has 1"),
        ("irradiance", ["ghi", "member"], "members", "roles `ghi`, `dni` and `dhi` only"),
        ("irradiance", ["ghi", "interval"], "members", "roles `ghi`, `dni` and `dhi` only"),
        ("irradiance", ["dni", "dhi"], "members", "exactly one ghi series"),
        ("irradiance", ["ghi", "ghi"], "members", "exactly one ghi series"),
        ("irradiance", ["ghi", "dni", "dni"], "members", "at most one dni and one dhi"),
        ("irradiance", ["ghi", "dhi", "dhi"], "members", "at most one dni and one dhi"),
        ("related", ["member", "ghi"], "members", "role `member` only"),
        ("balance", ["input", "dni"], "members", "roles `input` and `output` only"),
        ("metering", ["interval", "dhi"], "members", "roles `interval`, `register` and `reactive` only"),
        # Spec 044: a turbine has exactly one power and one wind-speed series; spec 065 adds
        # the optional temperature.
        ("turbine", ["power"], "members", "needs 2 to 32 members, has 1"),
        (
            "turbine",
            ["power", "member"],
            "members",
            (
                "roles `power`, `wind_speed`, `temperature`, `air_pressure`, `wind_direction`, "
                "`status` and `event_log` only"
            ),
        ),
        (
            "turbine",
            ["power", "ghi"],
            "members",
            (
                "roles `power`, `wind_speed`, `temperature`, `air_pressure`, `wind_direction`, "
                "`status` and `event_log` only"
            ),
        ),
        ("turbine", ["power", "power"], "members", "exactly one power and one wind_speed series"),
        ("turbine", ["wind_speed", "wind_speed"], "members", "exactly one power and one wind_speed series"),
        ("turbine", ["power", "wind_speed", "wind_speed"], "members", "exactly one power and one wind_speed"),
        ("related", ["member", "power"], "members", "role `member` only"),
        ("balance", ["input", "wind_speed"], "members", "roles `input` and `output` only"),
        ("metering", ["interval", "power"], "members", "roles `interval`, `register` and `reactive` only"),
        ("irradiance", ["ghi", "wind_speed"], "members", "roles `ghi`, `dni` and `dhi` only"),
        # Spec 067: a reference group has exactly one plant and one reference series; spec 068
        # allows one optional power series beside them.
        ("reference", ["plant"], "members", "needs 2 to 32 members, has 1"),
        ("reference", ["plant", "member"], "members", "roles `plant`, `reference` and `power` only"),
        ("reference", ["plant", "plant"], "members", "exactly one plant and one reference series"),
        ("reference", ["reference", "reference"], "members", "exactly one plant and one reference"),
        (
            "reference",
            ["plant", "reference", "power", "power"],
            "members",
            "at most one power series",
        ),
        ("related", ["member", "plant"], "members", "role `member` only"),
        ("irradiance", ["ghi", "reference"], "members", "roles `ghi`, `dni` and `dhi` only"),
        (
            "turbine",
            ["power", "plant"],
            "members",
            (
                "roles `power`, `wind_speed`, `temperature`, `air_pressure`, `wind_direction`, "
                "`status` and `event_log` only"
            ),
        ),
        # Spec 071: a statistics group has exactly one mean and at most one of each channel.
        ("statistics", ["mean"], "members", "needs 2 to 32 members, has 1"),
        ("statistics", ["mean", "member"], "members", "roles `mean`, `min`, `max` and `std` only"),
        ("statistics", ["mean", "power"], "members", "roles `mean`, `min`, `max` and `std` only"),
        ("statistics", ["min", "max"], "members", "exactly one mean series"),
        ("statistics", ["mean", "mean"], "members", "exactly one mean series"),
        ("statistics", ["mean", "std", "std"], "members", "at most one min, one max and one std series"),
        # Spec 073: a well group has one state and at least one signal, and no other role;
        # spec 077 adds the optional choke and flow, at most one each.
        ("well", ["signal"], "members", "needs 2 to 32 members, has 1"),
        ("well", ["signal", "member"], "members", "roles `signal`, `state`, `choke` and `flow` only"),
        ("well", ["signal", "power"], "members", "roles `signal`, `state`, `choke` and `flow` only"),
        ("well", ["signal", "signal"], "members", "exactly one state series"),
        ("well", ["state", "state"], "members", "exactly one state series"),
        ("well", ["signal", "choke"], "members", "exactly one state series"),
        ("well", ["state", "choke", "choke"], "members", "at most one choke and one flow series"),
        ("well", ["state", "flow", "flow"], "members", "at most one choke and one flow series"),
        ("related", ["member", "state"], "members", "role `member` only"),
        # Spec 082: a proving group has one factor, one min and one max; an alarm group `member`.
        ("proving", ["factor", "min"], "members", "exactly one factor, one min and one max series"),
        ("proving", ["factor", "member"], "members", "roles `factor`, `min` and `max` only"),
        ("proving", ["min", "max"], "members", "exactly one factor, one min and one max series"),
        ("proving", ["factor", "factor", "max"], "members", "exactly one factor, one min and one max series"),
        ("alarm", ["member", "factor"], "members", "role `member` only"),
        ("related", ["member", "factor"], "members", "role `member` only"),
        ("proving", ["factor", "min", "signal"], "members", "roles `factor`, `min` and `max` only"),
        ("statistics", ["mean", "signal"], "members", "roles `mean`, `min`, `max` and `std` only"),
        ("related", ["member", "mean"], "members", "role `member` only"),
        (
            "turbine",
            ["power", "mean"],
            "members",
            (
                "roles `power`, `wind_speed`, `temperature`, `air_pressure`, `wind_direction`, "
                "`status` and `event_log` only"
            ),
        ),
    ],
)
async def test_member_rules_422(client, ids, kind, roles, field, message):
    names = ["pt-a", "pt-b", "pt-c", "pt-d"][: len(roles)]
    body = {
        "name": "G",
        "kind": kind,
        "members": _members(*((ids[n], r) for n, r in zip(names, roles, strict=True))),
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", field]
    assert message in r.json()["detail"][0]["msg"]


async def test_other_422_paths(client, ids):
    async def post(**body) -> tuple[int, str, str]:
        full = {"name": "G", "kind": "related", **body}
        r = await client.post("/api/series-groups", json=full)
        detail = r.json()["detail"][0]
        return r.status_code, detail["loc"][-1], detail["msg"]

    pair = _members((ids["pt-a"], "member"), (ids["pt-b"], "member"))
    twice = _members((ids["pt-a"], "member"), (ids["pt-a"], "member"))
    assert await post(members=twice) == (422, "members", f"series {ids['pt-a']} is listed twice")
    ghost = str(uuid.uuid4())
    assert await post(members=_members((ids["pt-a"], "member"), (ghost, "member"))) == (
        422,
        "members",
        f"series {ghost} not found",
    )
    many = [{"series_id": str(uuid.uuid4())} for _ in range(33)]
    assert (await post(members=many))[2] == "needs 2 to 32 members, has 33"
    status, field, msg = await post(members=pair, params={"blob": "x" * 9000})
    assert (status, field) == (422, "params") and "8192 bytes" in msg
    # Measured as UTF-8: 3,000 Arabic letters are 6 KB, not the 18 KB of `\uXXXX` escapes.
    r = await client.post(
        "/api/series-groups",
        json={"name": "ar", "kind": "related", "members": pair, "params": {"note": "ت" * 3000}},
    )
    assert r.status_code == 201, r.text
    # Schema-level rules come from the request model.
    assert (await post(members=pair, params=[1]))[:2] == (422, "params")
    assert (await post(members=pair, kind="other"))[:2] == (422, "kind")
    assert (await post(members=pair, name=""))[:2] == (422, "name")
    assert (await post(members=[{"series_id": "not-a-uuid"}, {"series_id": ids["pt-a"]}]))[0] == 422
    assert (await post(members=_members((ids["pt-a"], "boss"), (ids["pt-b"], "member"))))[0] == 422


async def test_name_conflicts_409(client, ids):
    pair = _members((ids["pt-a"], "member"), (ids["pt-b"], "member"))
    assert (
        await client.post("/api/series-groups", json={"name": "G", "kind": "related", "members": pair})
    ).status_code == 201
    other = (
        await client.post("/api/series-groups", json={"name": "H", "kind": "related", "members": pair})
    ).json()
    r = await client.post("/api/series-groups", json={"name": "G", "kind": "redundant", "members": pair})
    assert r.status_code == 409
    assert (await client.patch(f"/api/series-groups/{other['id']}", json={"name": "G"})).status_code == 409
    # Renaming a group to its own name is not a conflict.
    assert (await client.patch(f"/api/series-groups/{other['id']}", json={"name": "H"})).status_code == 200


async def test_patch_and_delete(client, ids):
    pair = _members((ids["pt-a"], "member"), (ids["pt-b"], "member"))
    group = (
        await client.post("/api/series-groups", json={"name": "G", "kind": "redundant", "members": pair})
    ).json()
    url = f"/api/series-groups/{group['id']}"
    three = _members((ids["pt-c"], "member"), (ids["pt-a"], "member"), (ids["pt-b"], "member"))
    r = await client.patch(url, json={"members": three, "params": {"tolerance": 0.5}, "name": "G2"})
    assert r.status_code == 200, r.text
    patched = r.json()
    assert [m["external_id"] for m in patched["members"]] == ["pt-c", "pt-a", "pt-b"]
    assert (
        patched["params"] == {"tolerance": 0.5} and patched["name"] == "G2" and patched["kind"] == "redundant"
    )
    assert patched["updated_at"] >= group["updated_at"]
    # Members are validated against the stored kind; the kind itself cannot change.
    bad = await client.patch(url, json={"members": _members((ids["pt-a"], "input"), (ids["pt-b"], "output"))})
    assert bad.status_code == 422 and bad.json()["detail"][0]["loc"] == ["body", "members"]
    assert (await client.patch(url, json={"kind": "balance"})).status_code == 422
    assert (await client.patch(url, json={"members": None})).status_code == 422
    assert (await client.patch(f"/api/series-groups/{uuid.uuid4()}", json={"name": "X"})).status_code == 404
    assert (await client.delete(url)).status_code == 204
    assert (await client.get(url)).status_code == 404
    assert (await client.delete(url)).status_code == 404
    assert (await client.get("/api/series-groups/not-a-uuid")).status_code == 404
