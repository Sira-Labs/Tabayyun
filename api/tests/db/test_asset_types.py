"""Asset types (spec 089): the API with its error codes, suite runs that take the thresholds
of each series' asset type, the override by the suite and by a rule, the run's snapshot at a
re-scoring, the statistics, the resolution for one series, assignment in bulk, deletion, the
current value of a threshold suggestion, and the audit events."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from admin_support import ALICE, MIA, ORG_B, WORKSPACE_B
from db.test_corrections_api import HOUR, lab  # noqa: F401  (`lab` is a fixture)
from db.test_corrections_api import HOUR0 as LAB_HOUR0
from db.test_corrections_api import HOURS as LAB_HOURS
from db.test_layer_reads import approve
from db.test_plugins_runs import _run
from db.test_rescoring import corrected_rows
from db.test_suggestions import NOTHING, Plant
from db.test_suite_rules_runs import WINDOW, _series, _spikes
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID

SPIKES = "tby.spikes"
OTHER_WORKSPACE = "00000000-0000-0000-0000-0000000089a2"
# The two spikes of `test_suite_rules_runs._csv`, in robust standard deviations.
SMALL, BIG = 7.4, 23.6


@pytest.fixture
async def alice(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as client:
        yield client


async def _type(client, name: str, thresholds: dict | None = None, **more) -> dict:
    r = await client.post("/api/asset-types", json={"name": name, "thresholds": thresholds or {}, **more})
    assert r.status_code == 201, r.text
    return r.json()


async def _assign(client, type_id: str, *series_ids: str) -> None:
    r = await client.put(f"/api/asset-types/{type_id}/series", json={"series_ids": list(series_ids)})
    assert r.status_code == 200 and r.json() == {"assigned": len(series_ids)}, r.text


async def _suite(client, name: str, dataset: str, checks: list[dict]) -> str:
    r = await client.post("/api/suites", json={"name": name, "dataset_id": dataset, "checks": checks})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _peaks(client, series_id: str, run_id: str) -> list[tuple[float, float]]:
    """The spike findings of the run on the series as `(threshold used, peak)`, by peak."""
    found = await _spikes(client, series_id, run_id)
    return sorted((f["evidence"]["t"], round(f["evidence"]["peak_z"], 1)) for f in found)


def _foreign_rows(env) -> tuple[str, str, str]:
    """A second workspace of the default org with an asset type and a series, and an asset
    type of org B; written as the owner. Returns the two asset types and the series."""
    there, theirs, series = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'second')",
        w=OTHER_WORKSPACE,
        o=DEFAULT_ORG_ID,
    )
    for org, workspace, type_id in ((DEFAULT_ORG_ID, OTHER_WORKSPACE, there), (ORG_B, WORKSPACE_B, theirs)):
        env.sql(
            "INSERT INTO asset_types (id, org_id, workspace_id, name) VALUES (:i, :o, :w, 'Elsewhere')",
            i=type_id,
            o=org,
            w=workspace,
        )
    env.sql(
        "INSERT INTO sources (org_id, workspace_id, id, type, name) VALUES (:o, :w, :i, 'upload', 'x')",
        o=DEFAULT_ORG_ID,
        w=OTHER_WORKSPACE,
        i=series,
    )
    env.sql(
        "INSERT INTO series (org_id, workspace_id, id, source_id, external_id, name) "
        "VALUES (:o, :w, :i, :i, 'x', 'elsewhere')",
        o=DEFAULT_ORG_ID,
        w=OTHER_WORKSPACE,
        i=series,
    )
    return there, theirs, series


async def test_the_api_validates_and_answers_every_error_code(admin_env, alice):
    pump = await _type(alice, "  Pump pressure ", {SPIKES: {"t": 8}, "tby.flatline": {}}, description=" x ")
    assert (pump["name"], pump["description"], pump["version"], pump["series"]) == (
        "Pump pressure",
        "x",
        1,
        0,
    )
    # An empty object for a check is removed on save.
    assert pump["thresholds"] == {SPIKES: {"t": 8}}
    assert pump["created_at"] == pump["updated_at"]
    url = f"/api/asset-types/{pump['id']}"

    # Names: trimmed, 1 to 100 characters, unique in the workspace whatever the case.
    for name in ("", "   ", "x" * 101):
        r = await alice.post("/api/asset-types", json={"name": name})
        assert (r.status_code, r.json()) == (422, {"detail": "invalid_name"}), name
    r = await alice.post("/api/asset-types", json={"name": "PUMP PRESSURE"})
    assert (r.status_code, r.json()) == (422, {"detail": "name_taken"})
    fan = await _type(alice, "Fan current")
    r = await alice.patch(f"/api/asset-types/{fan['id']}", json={"name": "pump pressure"})
    assert (r.status_code, r.json()) == (422, {"detail": "name_taken"})
    r = await alice.patch(url, json={"name": None})
    assert (r.status_code, r.json()) == (422, {"detail": "invalid_name"})
    # Its own name in another case is a rename, not a clash.
    r = await alice.patch(url, json={"name": "pump pressure"})
    assert r.status_code == 200 and r.json()["name"] == "pump pressure" and r.json()["version"] == 1
    r = await alice.patch(url, json={"description": "x" * 501})
    assert (r.status_code, r.json()) == (422, {"detail": "invalid_description"})
    r = await alice.patch(url, json={"description": None})
    assert r.status_code == 200 and r.json()["description"] is None

    # Thresholds: the code with the place and what is wrong there.
    refused = [
        ({"tby.nope": {"t": 1}}, "thresholds[tby.nope]", "unknown check"),
        (
            {"tby.balance_residual": {"severity": "low"}},
            "thresholds[tby.balance_residual]",
            "across the series",
        ),
        ({SPIKES: {"treshold": 8}}, "thresholds[tby.spikes].treshold", "has no parameter"),
        ({SPIKES: {"t": "high"}}, "thresholds[tby.spikes]", "invalid parameters"),
        ({f"tby.c{i}": {} for i in range(61)}, "thresholds", "at most 60 checks"),
    ]
    for thresholds, place, message in refused:
        for r in (
            await alice.post("/api/asset-types", json={"name": "New", "thresholds": thresholds}),
            # Nothing of a refused change is kept, the name sent with it included.
            await alice.patch(url, json={"name": "Renamed", "thresholds": thresholds}),
        ):
            body = r.json()
            assert r.status_code == 422 and body["detail"] == "invalid_thresholds", r.text
            assert body["place"] == place and message in body["message"], body
    r = await alice.patch(url, json={"thresholds": None})
    assert r.status_code == 422 and r.json()["detail"] == "invalid_thresholds"
    listed = (await alice.get("/api/asset-types")).json()["items"]
    assert [(t["name"], t["version"], t["thresholds"]) for t in listed] == [
        ("Fan current", 1, {}),
        ("pump pressure", 1, {SPIKES: {"t": 8}}),
    ]

    # `thresholds` replaces the stored object as a whole; the version counts each change of
    # it and nothing else.
    r = await alice.patch(url, json={"thresholds": {"tby.flatline": {"min_run": 20}}})
    assert r.status_code == 200, r.text
    assert (r.json()["thresholds"], r.json()["version"]) == ({"tby.flatline": {"min_run": 20}}, 2)
    r = await alice.patch(url, json={"thresholds": {"tby.flatline": {"min_run": 20}}, "description": "d"})
    assert r.json()["version"] == 2 and r.json()["description"] == "d"
    assert (await alice.get(url)).json() == r.json()

    # Ids of another workspace, of another org, of nothing and of no shape are not found.
    there, theirs, elsewhere = _foreign_rows(admin_env)
    for type_id in (there, theirs, str(uuid.uuid4()), "nope"):
        other = f"/api/asset-types/{type_id}"
        answers = [
            await alice.get(other),
            await alice.patch(other, json={"name": "mine"}),
            await alice.delete(other),
            await alice.put(f"{other}/series", json={"series_ids": [elsewhere]}),
            await alice.request("DELETE", f"{other}/series", json={"series_ids": [elsewhere]}),
        ]
        assert [r.status_code for r in answers] == [404] * 5, type_id
    assert admin_env.scalar("SELECT count(*) FROM asset_types WHERE name = 'Elsewhere'") == 2
    assert [t["id"] for t in (await alice.get("/api/asset-types")).json()["items"]] == [fan["id"], pump["id"]]

    # A viewer reads and changes nothing.
    async with admin_env.client(MIA) as mia:
        assert (await mia.get("/api/asset-types")).status_code == 200
        assert (await mia.get(url)).status_code == 200
        assert (await mia.post("/api/asset-types", json={"name": "Mine"})).status_code == 403
        assert (await mia.patch(url, json={"name": "Mine"})).status_code == 403
        assert (await mia.delete(url)).status_code == 403
        assert (await mia.put(f"{url}/series", json={"series_ids": [elsewhere]})).status_code == 403

    # At most 200 asset types a workspace.
    admin_env.sql(
        "INSERT INTO asset_types (id, org_id, workspace_id, name) "
        "SELECT gen_random_uuid(), org_id, workspace_id, 'bulk ' || n "
        "FROM asset_types, generate_series(1, 198) AS n WHERE id = :i",
        i=pump["id"],
    )
    r = await alice.post("/api/asset-types", json={"name": "One too many"})
    assert (r.status_code, r.json()) == (422, {"detail": "too_many"})


async def test_series_are_assigned_and_removed_in_bulk_and_one_by_one(admin_env, alice):
    a, b, c = [await _series(alice, name) for name in ("p-1", "p-2", "p-3")]
    pump = await _type(alice, "Pump")
    fan = await _type(alice, "Fan")
    there, theirs, elsewhere = _foreign_rows(admin_env)
    pumps, fans = f"/api/asset-types/{pump['id']}/series", f"/api/asset-types/{fan['id']}/series"

    def of() -> dict[str, str | None]:
        rows = admin_env.sql("SELECT id, asset_type_id FROM series WHERE id IN (:a, :b, :c)", a=a, b=b, c=c)
        return {str(row.id): None if row.asset_type_id is None else str(row.asset_type_id) for row in rows}

    await _assign(alice, pump["id"], a, b)
    assert of() == {a: pump["id"], b: pump["id"], c: None}
    # Whatever they were before; one already of the type counts as given.
    await _assign(alice, fan["id"], b, c)
    await _assign(alice, fan["id"], b)
    assert of() == {a: pump["id"], b: fan["id"], c: fan["id"]}
    counts = {t["name"]: t["series"] for t in (await alice.get("/api/asset-types")).json()["items"]}
    assert counts == {"Fan": 2, "Pump": 1}
    assert (await alice.get(f"/api/asset-types/{fan['id']}")).json()["series"] == 2

    # An id that is not a series of the workspace fails the whole request.
    for foreign in (elsewhere, str(uuid.uuid4())):
        r = await alice.put(pumps, json={"series_ids": [c, foreign]})
        assert (r.status_code, r.json()) == (404, {"detail": "series_not_found"})
        r = await alice.request("DELETE", fans, json={"series_ids": [c, foreign]})
        assert (r.status_code, r.json()) == (404, {"detail": "series_not_found"})
    assert of() == {a: pump["id"], b: fan["id"], c: fan["id"]}
    assert admin_env.scalar("SELECT asset_type_id FROM series WHERE id = :i", i=elsewhere) is None
    # 1 to 1000 ids a request.
    for ids in ([], [str(uuid.uuid4()) for _ in range(1001)], ["nope"]):
        assert (await alice.put(pumps, json={"series_ids": ids})).status_code == 422

    # Removing takes the type from those that are of it and leaves the others.
    r = await alice.request("DELETE", fans, json={"series_ids": [a, b]})
    assert (r.status_code, r.json()) == (200, {"removed": 1})
    assert of() == {a: pump["id"], b: None, c: fan["id"]}

    # One series: the PATCH sets and clears it, and the record names the type.
    r = await alice.patch(f"/api/series/{b}", json={"asset_type_id": pump["id"]})
    assert r.status_code == 200 and r.json()["asset_type"] == {"id": pump["id"], "name": "Pump"}, r.text
    assert (await alice.get(f"/api/series/{b}")).json()["asset_type"] == {"id": pump["id"], "name": "Pump"}
    # Another field leaves the type alone.
    r = await alice.patch(f"/api/series/{b}", json={"unit": "bar"})
    assert r.json()["asset_type"] == {"id": pump["id"], "name": "Pump"}
    for foreign in (there, theirs, str(uuid.uuid4())):
        r = await alice.patch(f"/api/series/{b}", json={"asset_type_id": foreign})
        assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "asset_type_id"], r.text
    assert (await alice.patch(f"/api/series/{b}", json={"asset_type_id": "nope"})).status_code == 422
    assert of()[b] == pump["id"]

    # The catalogue filters by the type.
    listed = (await alice.get("/api/series", params={"asset_type_id": pump["id"]})).json()["items"]
    assert sorted(s["id"] for s in listed) == sorted([a, b])
    listed = (await alice.get("/api/series", params={"asset_type_id": str(uuid.uuid4())})).json()["items"]
    assert listed == []
    assert (await alice.get("/api/series", params={"asset_type_id": "nope"})).status_code == 422

    r = await alice.patch(f"/api/series/{b}", json={"asset_type_id": None})
    assert r.status_code == 200 and r.json()["asset_type"] is None
    assert of() == {a: pump["id"], b: None, c: fan["id"]}

    # Deleting a type clears it from its series.
    assert (await alice.delete(f"/api/asset-types/{pump['id']}")).status_code == 204
    assert of() == {a: None, b: None, c: fan["id"]}
    assert (await alice.get(f"/api/asset-types/{pump['id']}")).status_code == 404
    assert (await alice.get(f"/api/series/{a}")).json()["asset_type"] is None


async def test_every_change_writes_its_audit_event(admin_env, alice):
    a, b = await _series(alice, "p-1"), await _series(alice, "p-2")
    pump = await _type(alice, "Pump", {SPIKES: {"t": 8}})
    url = f"/api/asset-types/{pump['id']}"
    await alice.patch(url, json={"name": "Pumps", "thresholds": {SPIKES: {"t": 9}}})
    await alice.patch(url, json={"name": "Pumps"})  # changes nothing: no event
    await _assign(alice, pump["id"], a, b)
    await _assign(alice, pump["id"], a, b)  # both are of it already: no event
    # A copy of the thresholds that a change has overtaken is refused and changes nothing.
    stale = await alice.patch(url, json={"thresholds": {}, "version": 1})
    assert (stale.status_code, stale.json()) == (409, {"detail": "version_conflict"})
    current = await alice.patch(url, json={"thresholds": {SPIKES: {"t": 9}}, "version": 2})
    assert current.status_code == 200 and current.json()["version"] == 2
    await alice.request("DELETE", f"{url}/series", json={"series_ids": [a]})
    await alice.request("DELETE", f"{url}/series", json={"series_ids": [a]})  # none of them is of it
    await alice.patch(f"/api/series/{a}", json={"asset_type_id": pump["id"]})
    await alice.patch(f"/api/series/{a}", json={"asset_type_id": pump["id"]})  # as it was
    await alice.patch(f"/api/series/{a}", json={"asset_type_id": None})
    assert (await alice.delete(url)).status_code == 204

    events = [e for e in admin_env.events() if e.action.startswith("asset_type.")]
    assert all(
        (e.target_type, e.target_id, e.actor_user_id, str(e.workspace_id))
        == ("asset_type", pump["id"], ALICE, str(DEFAULT_WORKSPACE_ID))
        for e in events
    ), events
    assert [(e.action, e.details) for e in events] == [
        ("asset_type.created", {"name": "Pump", "checks": [SPIKES]}),
        ("asset_type.updated", {"name": ["Pump", "Pumps"], "thresholds": [SPIKES], "version": [1, 2]}),
        ("asset_type.assigned", {"name": "Pumps", "assigned": 2}),
        ("asset_type.unassigned", {"name": "Pumps", "removed": 1}),
        ("asset_type.assigned", {"series_id": a, "from": None, "to": pump["id"]}),
        ("asset_type.unassigned", {"series_id": a, "from": pump["id"], "to": None}),
        ("asset_type.deleted", {"name": "Pumps", "series": 1}),
    ]


async def _plant(client) -> tuple[str, dict[str, str], dict[str, dict]]:
    """A dataset of five series with the same two spikes: two pumps, two fans and one of no
    asset type. The pumps' type sets the spike threshold to 8, the fans' to 30."""
    series = {name: await _series(client, name) for name in ("pump-1", "pump-2", "fan-1", "fan-2", "plain")}
    types = {
        "pump": await _type(client, "Pump pressure", {SPIKES: {"t": 8}}),
        "fan": await _type(client, "Fan current", {SPIKES: {"t": 30, "max_width": 2}}),
    }
    await _assign(client, types["pump"]["id"], series["pump-1"], series["pump-2"])
    await _assign(client, types["fan"]["id"], series["fan-1"], series["fan-2"])
    r = await client.post(
        "/api/datasets", json={"name": "Plant", "series_ids": list(series.values()), "window": WINDOW}
    )
    assert r.status_code == 201, r.text
    return r.json()["id"], series, types


async def test_a_run_uses_each_series_asset_type_and_the_next_run_its_change(admin_env, alice):
    """The first two acceptance criteria, the statistics and the snapshot on the run."""
    dataset, series, types = await _plant(alice)
    pump_id, fan_id = types["pump"]["id"], types["fan"]["id"]
    # The first suite sets nothing; a rule of it gives one pump its own threshold. The second
    # sets the threshold itself.
    by_rule = {"where": {"name": "pump-2"}, "params": {"t": 6}}
    open_suite = await _suite(alice, "open", dataset, [{"id": SPIKES, "rules": [by_rule]}])
    own_suite = await _suite(alice, "own", dataset, [{"id": SPIKES, "params": {"t": 6}}])

    first = await _run(alice, open_suite)
    assert first["status"] == "succeeded", first
    # Per series: the type's value where neither the suite nor a matching rule sets it.
    assert await _peaks(alice, series["pump-1"], first["id"]) == [(8.0, BIG)]
    assert await _peaks(alice, series["pump-2"], first["id"]) == [(6.0, SMALL), (6.0, BIG)]
    assert await _peaks(alice, series["fan-1"], first["id"]) == []
    assert await _peaks(alice, series["fan-2"], first["id"]) == []
    assert await _peaks(alice, series["plain"], first["id"]) == [(4.0, SMALL), (4.0, BIG)]
    # For each asset type and check of the snapshot, the series a parameter came from it: the
    # second pump's `t` is the rule's, and the type sets nothing else.
    assert first["stats"]["templates"] == sorted(
        [
            {"asset_type": pump_id, "name": "Pump pressure", "version": 1, "check": SPIKES, "series": 1},
            {"asset_type": fan_id, "name": "Fan current", "version": 1, "check": SPIKES, "series": 2},
        ],
        key=lambda t: t["asset_type"],
    )
    assert first["stats"]["rules"] == [{"check": SPIKES, "rule": 0, "series": 1, "skip": False}]

    # The run holds the snapshot; the suite's stored checks never do.
    [copied] = admin_env.sql("SELECT checks FROM runs WHERE id = :r", r=first["id"])
    assert copied.checks[0]["templates"] == {
        pump_id: {"name": "Pump pressure", "version": 1, "params": {"t": 8}},
        fan_id: {"name": "Fan current", "version": 1, "params": {"t": 30, "max_width": 2}},
    }
    stored = admin_env.sql("SELECT checks FROM check_suites ORDER BY name")
    assert [row.checks for row in stored] == [
        [{"id": SPIKES, "enabled": True, "params": {}, "rules": [{**by_rule}]}],
        [{"id": SPIKES, "enabled": True, "params": {"t": 6}}],
    ]
    shown = (await alice.get(f"/api/suites/{open_suite}")).json()["checks"][0]
    assert "templates" not in shown

    # The suite that sets the parameter keeps its own value on every series; the fans' type
    # still decides the parameter the suite leaves alone.
    own = await _run(alice, own_suite)
    for name in series:
        assert await _peaks(alice, series[name], own["id"]) == [(6.0, SMALL), (6.0, BIG)], name
    assert [t["series"] for t in sorted(own["stats"]["templates"], key=lambda t: t["name"])] == [2, 0]
    assert "rules" not in own["stats"]

    # A change of the pumps' threshold reaches the next run of both suites.
    r = await alice.patch(f"/api/asset-types/{pump_id}", json={"thresholds": {SPIKES: {"t": 30}}})
    assert r.status_code == 200 and r.json()["version"] == 2, r.text
    second = await _run(alice, open_suite)
    assert await _peaks(alice, series["pump-1"], second["id"]) == []
    # The series the suite's rule overrides keeps the rule's value.
    assert await _peaks(alice, series["pump-2"], second["id"]) == [(6.0, SMALL), (6.0, BIG)]
    assert await _peaks(alice, series["plain"], second["id"]) == [(4.0, SMALL), (4.0, BIG)]
    versions = {t["name"]: t["version"] for t in second["stats"]["templates"]}
    assert versions == {"Pump pressure": 2, "Fan current": 1}
    own_again = await _run(alice, own_suite)
    assert await _peaks(alice, series["pump-1"], own_again["id"]) == [(6.0, SMALL), (6.0, BIG)]
    # No suite was rewritten, and the first run keeps its snapshot.
    assert [row.checks for row in admin_env.sql("SELECT checks FROM check_suites ORDER BY name")] == [
        row.checks for row in stored
    ]
    [kept] = admin_env.sql("SELECT checks FROM runs WHERE id = :r", r=first["id"])
    assert kept.checks == copied.checks

    # A rule that asks for the asset type, and one that skips it: `skip` wins over the type.
    checks = [
        {
            "id": SPIKES,
            "rules": [
                {"where": {"asset_type": "FAN CURRENT"}, "skip": True},
                {"where": {"asset_type": ["pump pressure", "Fan current"]}, "params": {"t": 8}},
            ],
        }
    ]
    asking = await _suite(alice, "asking", dataset, checks)
    third = await _run(alice, asking)
    assert third["stats"]["rules"] == [
        {"check": SPIKES, "rule": 0, "series": 2, "skip": True},
        {"check": SPIKES, "rule": 1, "series": 2, "skip": False},
    ]
    assert await _peaks(alice, series["fan-1"], third["id"]) == []
    assert await _peaks(alice, series["pump-1"], third["id"]) == [(8.0, BIG)]
    # A series without a type matches no `asset_type`.
    assert await _peaks(alice, series["plain"], third["id"]) == [(4.0, SMALL), (4.0, BIG)]
    assert [t["series"] for t in third["stats"]["templates"]] == [0, 0]

    # After the type is deleted the next run resolves without it; a manual run of the dataset
    # has no suite and takes no asset type.
    assert (await alice.delete(f"/api/asset-types/{pump_id}")).status_code == 204
    fourth = await _run(alice, open_suite)
    assert await _peaks(alice, series["pump-1"], fourth["id"]) == [(4.0, SMALL), (4.0, BIG)]
    assert [t["name"] for t in fourth["stats"]["templates"]] == ["Fan current"]
    r = await alice.post("/api/runs", json={"dataset_id": dataset})
    manual = (await alice.get(f"/api/runs/{r.json()['id']}")).json()
    assert manual["status"] == "succeeded" and "templates" not in manual["stats"], manual
    assert await _peaks(alice, series["fan-1"], manual["id"]) == [(4.0, SMALL), (4.0, BIG)]


async def test_a_client_cannot_send_templates_in_json_or_yaml(admin_env, alice):
    dataset, _, types = await _plant(alice)
    templates = {types["pump"]["id"]: {"name": "x", "version": 1, "params": {"t": 1}}}
    body = {"name": "s", "dataset_id": dataset, "checks": [{"id": SPIKES, "templates": templates}]}
    r = await alice.post("/api/suites", json=body)
    assert r.status_code == 422 and "templates" in r.text, r.text
    suite = await _suite(alice, "s", dataset, [{"id": SPIKES}])
    r = await alice.patch(f"/api/suites/{suite}", json={"checks": body["checks"]})
    assert r.status_code == 422 and "templates" in r.text, r.text
    text = "suite: y\ndataset: Plant\nchecks:\n  - check: tby.spikes\n    templates: {a: {params: {t: 1}}}\n"
    for r in (
        await alice.post("/api/suites/yaml", json={"yaml": text}),
        await alice.put(f"/api/suites/{suite}/yaml", json={"yaml": text}),
    ):
        assert r.status_code == 422, r.text
        assert r.json()["detail"][0]["msg"].startswith("checks[0].templates: unknown key")
    # `where.asset_type` is read from YAML and written back.
    text = (
        "suite: y\ndataset: Plant\nchecks:\n  - check: tby.spikes\n    for_each:\n"
        "      - where: {asset_type: [Pump pressure, Fan current]}\n        params: {t: 9}\n"
    )
    r = await alice.post("/api/suites/yaml", json={"yaml": text})
    assert r.status_code == 201, r.text
    rule = {"where": {"asset_type": ["Pump pressure", "Fan current"]}, "params": {"t": 9}}
    assert r.json()["checks"][0]["rules"] == [rule]
    exported = (await alice.get(f"/api/suites/{r.json()['id']}/yaml")).json()["yaml"]
    assert "asset_type:\n      - Pump pressure\n      - Fan current" in exported


async def test_the_suite_says_which_value_applies_to_a_series_and_why(admin_env, alice):
    dataset, series, types = await _plant(alice)
    checks = [
        {
            "id": SPIKES,
            "params": {"window": 11},
            "rules": [
                {"where": {"name": "pump-2"}, "params": {"t": 6}},
                {"where": {"name": "fan-2"}, "skip": True},
            ],
        },
        {"id": "tby.flatline", "rules": [{"where": {"name": "plain"}, "skip": True}]},
        {"id": "tby.completeness", "enabled": False},
        {"id": "tby.balance_residual"},
    ]
    suite = await _suite(alice, "why", dataset, checks)
    url = f"/api/suites/{suite}/thresholds"

    async def resolved(name: str) -> dict:
        r = await alice.get(url, params={"series_id": series[name]})
        assert r.status_code == 200, r.text
        return r.json()

    def by_param(body: dict, check_id: str = SPIKES) -> dict[str, dict]:
        [check] = [c for c in body["checks"] if c["id"] == check_id]
        return {t["param"]: t for t in check["thresholds"]}

    pump_ref = {"id": types["pump"]["id"], "name": "Pump pressure"}
    fan_ref = {"id": types["fan"]["id"], "name": "Fan current"}
    one = await resolved("pump-1")
    assert one["series"] == {"id": series["pump-1"], "name": "pump-1", "asset_type": pump_ref}
    # Every enabled single-series check, in the suite's order; not the disabled one, and not
    # the check across series.
    assert [(c["id"], c["runs"], c["rule"]) for c in one["checks"]] == [
        (SPIKES, True, None),
        ("tby.flatline", True, None),
    ]
    spikes = by_param(one)
    catalogue = {c["id"]: c for c in (await alice.get("/api/checks/catalogue")).json()}
    assert list(spikes) == list(catalogue[SPIKES]["defaults"])
    assert spikes["t"] == {
        "param": "t",
        "value": 8,
        "source": "template",
        "note": None,
        "asset_type": pump_ref,
        "rule": None,
    }
    assert (spikes["window"]["value"], spikes["window"]["source"]) == (11, "override")
    assert (spikes["max_width"]["value"], spikes["max_width"]["source"]) == (3, "default")
    assert (spikes["min_scale"]["value"], spikes["min_scale"]["source"]) == (None, "baseline")
    assert spikes["min_scale"]["note"]
    assert by_param(one, "tby.flatline")["atol"]["source"] == "metadata"
    assert all(t["asset_type"] is None and t["rule"] is None for p, t in spikes.items() if p != "t")

    # The rule's value for the second pump, with the rule's index.
    two = by_param(await resolved("pump-2"))
    assert (two["t"]["value"], two["t"]["source"], two["t"]["rule"], two["t"]["asset_type"]) == (
        6,
        "rule",
        0,
        None,
    )
    assert (await resolved("pump-2"))["checks"][0]["rule"] == 0
    # The fans' type sets two parameters; a rule keeps the check off the second fan.
    fan = by_param(await resolved("fan-1"))
    assert (fan["t"]["value"], fan["t"]["asset_type"]) == (30, fan_ref)
    assert (fan["max_width"]["value"], fan["max_width"]["source"]) == (2, "template")
    skipped = (await resolved("fan-2"))["checks"][0]
    assert skipped == {"id": SPIKES, "runs": False, "rule": 1, "thresholds": []}
    # A series of no type: the suite's values and the defaults, and its own skipped check.
    plain = await resolved("plain")
    assert plain["series"]["asset_type"] is None
    assert by_param(plain)["t"]["source"] == "default" and by_param(plain)["t"]["value"] == 4.0
    assert plain["checks"][1] == {"id": "tby.flatline", "runs": False, "rule": 0, "thresholds": []}
    sources = {
        t["source"] for name in series for c in (await resolved(name))["checks"] for t in c["thresholds"]
    }
    assert sources == {"rule", "override", "template", "metadata", "baseline", "default"}

    # The answer follows the asset type as it is now.
    r = await alice.patch(f"/api/asset-types/{types['pump']['id']}", json={"thresholds": {}})
    assert r.status_code == 200, r.text
    assert by_param(await resolved("pump-1"))["t"]["source"] == "default"

    # The suite's own answer keeps its four sources.
    own = (await alice.get(f"/api/suites/{suite}")).json()["checks"][0]["thresholds"]
    assert {t["source"] for t in own} == {"override", "default", "baseline"}
    assert set(own[0]) == {"param", "value", "source", "note"}

    # A series of another workspace or of none, and a suite that is not there.
    _, _, elsewhere = _foreign_rows(admin_env)
    for series_id in (elsewhere, str(uuid.uuid4())):
        assert (await alice.get(url, params={"series_id": series_id})).status_code == 404
    assert (await alice.get(url, params={"series_id": "nope"})).status_code == 422
    assert (await alice.get(url)).status_code == 422
    r = await alice.get(f"/api/suites/{uuid.uuid4()}/thresholds", params={"series_id": series["plain"]})
    assert r.status_code == 404
    async with admin_env.client(MIA) as mia:
        assert (await mia.get(url, params={"series_id": series["plain"]})).status_code == 200


async def test_rescoring_uses_the_runs_snapshot_not_the_asset_type_as_it_is_now(lab):  # noqa: F811
    """The lab's series misses three hours. Its asset type makes completeness tolerant of
    that, so the suite's run scores it 100. The type is then made strict and the series
    corrected: the re-scoring scores the raw layer with the run's snapshot, so it is the
    run's own score and not that of the type as it is now."""
    window = {"start": LAB_HOUR0.isoformat(), "end": (LAB_HOUR0 + timedelta(hours=LAB_HOURS)).isoformat()}
    tolerant = {"gap_factor": 100, "min_completeness": 0.5}
    async with lab.client() as c:
        r = await c.post("/api/datasets", json={"name": "flows", "series_ids": [lab.sid], "window": window})
        assert r.status_code == 201, r.text
        dataset = r.json()["id"]
        meter = await _type(c, "Flow meter", {"tby.completeness": tolerant})
        await _assign(c, meter["id"], lab.sid)
        suite = await _suite(
            c, "typed", dataset, [{"id": "tby.completeness"}, {"id": "tby.balance_residual"}]
        )
        run = await _run(c, suite)
        assert run["status"] == "succeeded", run
        assert run["series"][0]["score"] == 100.0 and run["stats"]["n_findings"] == 0
        assert run["stats"]["templates"] == [
            {
                "asset_type": meter["id"],
                "name": "Flow meter",
                "version": 1,
                "check": "tby.completeness",
                "series": 1,
            }
        ]

        # The type as it is now would find the gap; the run that exists keeps its snapshot.
        r = await c.patch(f"/api/asset-types/{meter['id']}", json={"thresholds": {}})
        assert r.status_code == 200 and r.json()["version"] == 2, r.text
        await approve(lab, c, max_gap_ns=str(6 * HOUR))
        [row] = corrected_rows(lab)
        assert str(row.run_id) == run["id"]
        assert row.baseline["overall"] == 100.0 and row.baseline["n_findings"] == 0
        assert row.overall == 100.0

        # A run made after the change takes the new snapshot, and its re-scoring that one.
        strict = await _run(c, suite)
        assert strict["series"][0]["score"] < 100.0 and "templates" not in strict["stats"]
        await approve(lab, c, method="mask", start=20, end=22)
        newest = corrected_rows(lab)[-1]
        assert str(newest.run_id) == strict["id"] and newest.baseline["overall"] < 100.0


async def test_a_suggestions_current_value_is_the_asset_types(admin_env, alice):
    """Spec 089, behaviour 6: the suggestion compares with the value that applies to the
    series, and accepting it writes a suite rule that then overrides the asset type."""
    plant = Plant(admin_env, alice, SPIKES)
    await plant.add_series("feeder-1")
    await plant.add_series("feeder-2")
    # Below every spike of the case, so the findings are those of the default.
    feeder = await _type(alice, "Feeder", {SPIKES: {"t": 4.5}})
    await _assign(alice, feeder["id"], plant.series["feeder-1"])
    await plant.build()
    first, mild = await plant.marked_run("feeder-1")
    assert {f["evidence"]["t"] for f in mild} == {4.5}

    assert await plant.refresh() == NOTHING | {"inserted": 1}
    one = await plant.suggestion("feeder-1")
    assert (one["param"], one["current_value"], one["acceptable"]) == ("t", 4.5, True)
    assert one["suggested_value"] > max(f["evidence"]["peak_z"] for f in mild)

    r = await plant.accept(one)
    assert r.status_code == 200, r.text
    # A rule of the suite for that series, and nothing of the asset type in the suite.
    rule = {"where": {"name": "feeder-1"}, "params": {"t": one["suggested_value"]}}
    assert await plant.checks() == [{"id": SPIKES, "enabled": True, "params": {}, "rules": [rule]}]
    assert (await alice.get(f"/api/asset-types/{feeder['id']}")).json()["thresholds"] == {SPIKES: {"t": 4.5}}
    r = await alice.get(
        f"/api/suites/{plant.suite}/thresholds", params={"series_id": plant.series["feeder-1"]}
    )
    [t] = [t for t in r.json()["checks"][0]["thresholds"] if t["param"] == "t"]
    assert (t["value"], t["source"], t["rule"]) == (one["suggested_value"], "rule", 0)

    second = await plant.run()
    here = await plant.findings("feeder-1", second)
    assert len(here) == plant.case.findings - plant.case.silenced
    assert {f["evidence"]["t"] for f in here} == {one["suggested_value"]}
    # The other series has no asset type: the default, as before.
    assert {f["evidence"]["t"] for f in await plant.findings("feeder-2", second)} == {4.0}

    # A change of the asset type makes an open suggestion stale: its current value is no
    # longer the one that applies.
    third, mild = await plant.marked_run("feeder-2")
    await _assign(alice, feeder["id"], plant.series["feeder-2"])
    assert (await plant.refresh())["inserted"] == 1
    other = await plant.suggestion("feeder-2")
    assert other["current_value"] == 4.5
    r = await alice.patch(f"/api/asset-types/{feeder['id']}", json={"thresholds": {SPIKES: {"t": 5.5}}})
    assert r.status_code == 200, r.text
    r = await plant.accept(other)
    assert r.status_code == 409, r.text
