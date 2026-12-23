"""Historian publish targets against the database (spec 085, ADR-0033): a `pi_web_api`
target with the fake PI Web API, an `opc_ua` target with the in-process asyncua server.

The property every test here keeps in view: a tag a series is read from is never written.
The fake PI server keeps every request it got and refuses (and records) any that is not a
GET on a stream a series is read from; the OPC UA fixture's source nodes are compared with
what they held before. Both are asserted in the cases that publish and in the cases that
are refused.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from admin_support import ADAM, BOB, ORG_B
from opcua_server import DAY0 as UA_DAY0
from opcua_server import net_policy as ua_policy
from opcua_server import running_server
from pi_fake import CONFIG, CREDENTIALS, FLOW, LEVEL, PUBLIC_IP, FakePiWebApi, net_policy
from tabayyun.connectors import NetPolicy
from tabayyun.connectors.opc_ua import connector as opc_connector
from tabayyun.connectors.pi_web_api import connector as pi_connector
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.routers.publishing import deps_of
from tabayyun.services import publishing

KEY = base64.b64encode(bytes(range(32))).decode()
DAY0 = datetime(2026, 9, 1, tzinfo=UTC)
MINUTE = 60 * 10**9
T0 = int(DAY0.timestamp()) * 10**9
MINUTES = 120
WINDOW = {"start": DAY0.isoformat(), "end": (DAY0 + timedelta(minutes=MINUTES)).isoformat()}
FLOW_ID, LEVEL_ID = "F1DPFIC101PV", "F1DPLIC201PV"
CORR = FLOW + ".CORR"
CORR_ID = "F1DPFIC101PVCORR"
TARGETS = "/api/publish-targets"


def stamp(minute: int) -> str:
    return (DAY0 + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


class Lab:
    """Clients of apps that share a cache, a master key and one network policy; a source
    with two series and two hours of minute values behind it."""

    def __init__(self, env, tmp_path, policy) -> None:
        self.env, self.policy = env, policy
        self.settings = {"cache_url": str(tmp_path / "cache"), "master_key": KEY}
        self.source = ""
        self.series: dict[str, str] = {}

    def client(self, user: uuid.UUID | None = None, **more):
        client = self.env.client(user, **(self.settings | more))
        self.env.apps[-1].state.net_policy = self.policy
        return client

    @property
    def app(self):
        return self.env.apps[-1]

    async def add_source(self, client, type_: str, name: str, config: dict, credentials: dict) -> str:
        made = await client.post("/api/sources", json={"type": type_, "name": name, "config": config})
        assert made.status_code == 201, made.text
        source = made.json()["id"]
        assert (await client.put(f"/api/sources/{source}/credentials", json=credentials)).status_code == 204
        return source

    async def register(self, client, source: str, external_ids: list[str]) -> dict[str, str]:
        points = [{"external_id": e, "name": e[-40:]} for e in external_ids]
        made = await client.post(f"/api/sources/{source}/series", json=points)
        assert made.status_code == 200 and made.json()["created"] == len(points), made.text
        items = (await client.get("/api/series", params={"source_id": source})).json()["items"]
        return {s["external_id"]: s["id"] for s in items}

    async def fetch(self, client, source: str) -> None:
        asked = await client.post(f"/api/sources/{source}/fetches", json=WINDOW)
        assert asked.status_code == 202, asked.text
        done = (await client.get(f"/api/sources/{source}/fetches/{asked.json()['id']}")).json()
        assert done["status"] == "succeeded", done

    async def approve(self, client, series: str, method: str, start: int, end: int, **params) -> dict:
        body = {
            "method": method,
            "params": params,
            "from": str(T0 + start * MINUTE),
            "to": str(T0 + end * MINUTE),
            "reason": "test",
        }
        made = await client.post(f"/api/series/{series}/corrections", json=body)
        assert made.status_code == 201 and made.json()["status"] == "computed", made.text
        approved = await client.post(f"/api/corrections/{made.json()['id']}/approve")
        assert approved.status_code == 200 and approved.json()["status"] == "approved", approved.text
        return approved.json()

    async def target(self, client, name: str, type_: str, **config) -> str:
        made = await client.post(TARGETS, json={"name": name, "type": type_, "config": config})
        assert made.status_code == 201, made.text
        return made.json()["id"]

    async def publish(self, client, series: str, target: str) -> dict:
        made = await client.post(f"/api/series/{series}/publish", json={"target_id": target})
        assert made.status_code == 202, made.text
        return made.json()

    async def publications(self, client, series: str) -> list[dict]:
        return (await client.get(f"/api/series/{series}/publications")).json()["items"]


async def refused(client, body: dict, path: str = TARGETS, method: str = "POST") -> str:
    answer = await client.request(method, path, json=body)
    assert answer.status_code == 422, (body, answer.text)
    return str(answer.json()["detail"])


# PI Web API


def no_source_tag_was_written(fake: FakePiWebApi, since: int = 0) -> None:
    """Over every request the fake recorded: nothing but a GET went to a stream a series is
    read from, every batch sub-request is a GET, and every other request is the path lookup
    or a write to the corrected tag. From `since` on (the publications), no request names a
    source tag at all: not its WebId, not its path."""
    assert fake.source_writes == []
    for request in fake.requests:
        path = request.url.path
        if request.method == "GET":
            continue
        assert request.method == "POST", request
        if path == "/piwebapi/batch":
            assert all(sub["Method"] == "GET" for sub in json.loads(request.content).values())
            continue
        assert path == f"/piwebapi/streams/{CORR_ID}/recorded", path
        assert FLOW_ID not in path.split("/") and LEVEL_ID not in path.split("/")
    for web_id, _params, _items in fake.writes:
        assert web_id == CORR_ID
    assert set(fake.written) == {CORR_ID}
    for request in fake.requests[since:]:
        segments = request.url.path.split("/")
        assert FLOW_ID not in segments and LEVEL_ID not in segments, request.url
        if request.url.path == "/piwebapi/batch":
            for sub in json.loads(request.content).values():
                [looked_up] = parse_qs(urlsplit(sub["Resource"]).query)["path"]
                assert looked_up.casefold() not in (FLOW.casefold(), LEVEL.casefold()), looked_up


@pytest.fixture
async def pi(admin_env, tmp_path):
    fake = FakePiWebApi()
    lab = Lab(admin_env, tmp_path, net_policy(fake))
    async with lab.client() as owner:
        lab.source = await lab.add_source(owner, "pi_web_api", "PI", CONFIG, CREDENTIALS)
        lab.series = await lab.register(owner, lab.source, [FLOW, LEVEL])
        await lab.fetch(owner, lab.source)
        # An approved correction before any target exists: the series has a corrected layer.
        await lab.approve(owner, lab.series[FLOW], "transform.affine", 0, 30, scale=10)
    return lab, fake


async def test_a_pi_publication_writes_the_corrected_values_to_the_mapped_tag(pi, monkeypatch):
    """An approval, and then an editor by hand, write the corrected layer to `<tag>.CORR` in
    chunks with the quality mapping; the tags the series are read from see no write."""
    lab, fake = pi
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 50)
    fake.add_point(CORR, CORR_ID)
    flow = lab.series[FLOW]
    async with lab.client() as c:
        raw = {m: next(fake._flow(T0 + m * MINUTE))["Value"] for m in range(MINUTES)}
        target = await lab.target(c, "PI corrected", "pi_web_api", source_id=lab.source, suffix=".CORR")
        published_from = len(fake.requests)
        correction = await lab.approve(c, flow, "mask", 40, 45)

        [first] = await lab.publications(c, flow)
        assert (first["status"], first["error"], first["version"]) == ("published", None, 2)
        assert (first["rows"], first["location"]) == (MINUTES - 5, CORR)
        assert first["correction_id"] == correction["id"]
        assert first["target"] == {"id": target, "name": "PI corrected", "type": "pi_web_api"}
        # The level series is of the same source and has no correction: nothing was published.
        assert await lab.publications(c, lab.series[LEVEL]) == []

        assert [len(items) for _id, _params, items in fake.writes] == [50, 50, 15]
        assert all(
            params == {"updateOption": "Replace", "bufferOption": "DoNotBuffer"}
            for _, params, _ in fake.writes
        )
        written = fake.written[CORR_ID]
        assert sorted(written) == [stamp(m) for m in range(MINUTES) if not 40 <= m < 45]
        for minute in (0, 29):  # corrected: ten times the raw value
            assert written[stamp(minute)]["Value"] == pytest.approx(10 * raw[minute])
        for minute in (30, 60, 119):  # outside the correction: the raw value
            assert written[stamp(minute)]["Value"] == raw[minute]
        flags = {"Good": True, "Questionable": False}
        assert {k: written[stamp(60)][k] for k in flags} == flags
        # Minute 100 is questionable in PI, so uncertain in Tabayyun, so questionable again.
        assert {k: written[stamp(100)][k] for k in flags} == flags | {"Questionable": True}
        # `Substituted` is the archive's own bit: no request carried it.
        assert not any("Substituted" in item for _, _, sent in fake.writes for item in sent)

        # By hand: the same rows again, replaced at their timestamps.
        second = await lab.publish(c, flow, target)
        assert (second["status"], second["rows"], second["location"]) == ("published", MINUTES - 5, CORR)
        assert second["correction_id"] is None and len(fake.written[CORR_ID]) == MINUTES - 5
        no_source_tag_was_written(fake, since=published_from)
        # The publications looked up the corrected tag and wrote it; they read no source tag.
        assert {r.url.path for r in fake.requests[published_from:]} == {
            "/piwebapi/batch",
            f"/piwebapi/streams/{CORR_ID}/recorded",
        }

    created = [e for e in lab.env.events("publish_target.create") if e.target_id == target]
    assert [e.details["config"] for e in created] == [{"source_id": lab.source, "suffix": ".CORR"}]


async def test_a_mapping_to_a_source_tag_is_refused_when_the_target_is_saved(pi):
    """`maps_to_source`: an explicit tag that is the external id of any series of the source,
    in any spelling, on create and on change; nothing is stored and nothing is written."""
    lab, fake = pi
    flow, level = lab.series[FLOW], lab.series[LEVEL]
    before = len(fake.requests)
    async with lab.client(ADAM) as admin:
        for tag in (FLOW, LEVEL, "FIC101.PV", "fic101.pv", "\\\\pisrv01\\LIC201.pv", f"  {FLOW} "):
            body = {
                "name": "x",
                "type": "pi_web_api",
                "config": {"source_id": lab.source, "tags": {flow: tag}},
            }
            assert await refused(admin, body) == "maps_to_source", tag
            body["config"]["suffix"] = ".CORR"
            assert await refused(admin, body) == "maps_to_source", tag
        # Also for a series the tag does not belong to: the tag of the level, mapped for the flow.
        both = {flow: CORR, level: FLOW}
        body = {"name": "x", "type": "pi_web_api", "config": {"source_id": lab.source, "tags": both}}
        assert await refused(admin, body) == "maps_to_source"
        assert lab.env.scalar("SELECT count(*) FROM publish_targets") == 0

        target = await lab.target(
            admin, "PI corrected", "pi_web_api", source_id=lab.source, tags={flow: CORR}
        )
        one = f"{TARGETS}/{target}"
        change = {"config": {"source_id": lab.source, "tags": {flow: "lic201.PV"}}}
        assert await refused(admin, change, one, "PATCH") == "maps_to_source"
        stored = (await admin.get(one)).json()["config"]
        assert stored == {"source_id": lab.source, "tags": {flow: CORR}}
    assert fake.requests[before:] == [] and fake.source_writes == [] and fake.writes == []
    # The audit holds the size of the map, not the map.
    [event] = [e for e in lab.env.events("publish_target.create") if e.target_id == target]
    assert event.details["config"] == {"source_id": lab.source, "tags": 1}


async def test_a_tag_that_becomes_a_source_tag_later_fails_the_publication_and_nothing_is_written(pi):
    """`would_write_source`, checked in the worker against the series as they are then: a
    series registered on the mapped tag after the target was saved, and a suffix that lands
    on another series' tag. The fake saw no write and not even a lookup."""
    lab, fake = pi
    fake.add_point(CORR, CORR_ID)
    flow = lab.series[FLOW]
    async with lab.client() as c:
        mapped = await lab.target(
            c, "Mapped", "pi_web_api", source_id=lab.source, tags={flow: "fic101.pv.corr"}
        )
        suffixed = await lab.target(c, "Suffixed", "pi_web_api", source_id=lab.source, suffix=".CORR")
        # Somebody registers the corrected tag as a series of the source: it is read now.
        await lab.register(c, lab.source, [CORR])
        before = len(fake.requests)

        for target in (mapped, suffixed):
            failed = await lab.publish(c, flow, target)
            assert (failed["status"], failed["error"]) == ("failed", "would_write_source"), failed
            assert (failed["rows"], failed["location"]) == (None, None)
        # An approval ends the same way for both targets, and stays approved.
        approved = await lab.approve(c, flow, "mask", 50, 52)
        latest = (await lab.publications(c, flow))[:2]
        assert {(p["status"], p["error"], p["correction_id"]) for p in latest} == {
            ("failed", "would_write_source", approved["id"])
        }
        again = (await c.get(f"/api/corrections/{approved['id']}")).json()
        assert again["status"] == "approved"

    assert fake.requests[before:] == []
    assert fake.writes == [] and fake.source_writes == [] and fake.written == {CORR_ID: {}}


async def test_the_series_own_tag_is_never_the_tag(pi):
    """A map that names the series' own tag cannot be saved; a queued publication whose
    target is changed to one before it runs is refused by the worker's check."""
    lab, fake = pi
    flow = lab.series[FLOW]
    async with lab.client(inline_jobs=False) as c:
        target = await lab.target(c, "PI corrected", "pi_web_api", source_id=lab.source, suffix=".CORR")
        queued = await lab.publish(c, flow, target)
        assert queued["status"] == "queued"
        # Past the first guard, as a restored backup or a hand-edited row would be.
        lab.env.sql(
            "UPDATE publish_targets SET config = CAST(:c AS jsonb) WHERE id = :t",
            c=json.dumps({"source_id": lab.source, "tags": {flow: FLOW}}),
            t=target,
        )
        before = len(fake.requests)
        factory = for_org(lab.app.state.session_factory, DEFAULT_ORG_ID)
        outcome = await publishing.publish(factory, uuid.UUID(queued["id"]), deps_of(lab.app.state))
        assert outcome == "would_write_source"
        [stored] = await lab.publications(c, flow)
        assert (stored["status"], stored["error"]) == ("failed", "would_write_source")
    assert fake.requests[before:] == [] and fake.source_writes == [] and fake.writes == []


async def test_each_refusal_of_the_historian_is_a_recorded_failure(pi, monkeypatch):
    """`tag_not_found`, `not_writable`, `rejected`, `source_unreachable` and a partly written
    publication with its rows; none of them writes a source tag or changes the approval."""
    lab, fake = pi
    monkeypatch.setattr(pi_connector, "WRITE_CHUNK", 50)
    flow = lab.series[FLOW]
    published_from = len(fake.requests)
    async with lab.client() as c:
        target = await lab.target(c, "PI corrected", "pi_web_api", source_id=lab.source, suffix=".CORR")

        async def failure() -> tuple[str, str | None, int | None, str | None]:
            made = await lab.publish(c, flow, target)
            return made["status"], made["error"], made["rows"], made["location"]

        # No such point, and Tabayyun makes none.
        assert await failure() == ("failed", "tag_not_found", None, None)
        assert CORR not in fake.points

        fake.add_point(CORR, CORR_ID)
        fake.read_only.add(CORR_ID)
        assert await failure() == ("failed", "not_writable", None, None)
        fake.read_only.clear()

        fake.rejecting.add(CORR_ID)
        assert await failure() == ("failed", "rejected", None, None)
        fake.rejecting.clear()

        fake.fail_status = 503
        assert await failure() == ("failed", "source_unreachable", None, None)
        fake.fail_status = None

        # The archive goes away after the first request: its 50 rows are recorded.
        fake.writes_until_outage = 1
        assert await failure() == ("failed", "source_unreachable", 50, None)
        assert len(fake.written[CORR_ID]) == 50
        fake.writes_until_outage = None

        # A disabled source is not talked to; one without credentials cannot be.
        requests = len(fake.requests)
        assert (await c.patch(f"/api/sources/{lab.source}", json={"enabled": False})).status_code == 200
        assert await failure() == ("failed", "source_unreachable", None, None)
        assert (await c.patch(f"/api/sources/{lab.source}", json={"enabled": True})).status_code == 200
        assert (await c.delete(f"/api/sources/{lab.source}/credentials")).status_code == 204
        assert await failure() == ("failed", "source_unreachable", None, None)
        assert len(fake.requests) == requests
        assert (await c.put(f"/api/sources/{lab.source}/credentials", json=CREDENTIALS)).status_code == 204

        # The retry is a new publication, and replace makes it whole.
        assert await failure() == ("published", None, MINUTES, CORR)
        assert len(fake.written[CORR_ID]) == MINUTES
        statuses = [p["status"] for p in await lab.publications(c, flow)]
        assert statuses == ["published"] + ["failed"] * 7
    # An install without the master key cannot read the source's credentials.
    requests = len(fake.requests)
    async with lab.client(master_key=None) as keyless:
        made = await lab.publish(keyless, flow, target)
        assert (made["status"], made["error"]) == ("failed", "source_unreachable")
    assert len(fake.requests) == requests
    no_source_tag_was_written(fake, since=published_from)
    assert lab.env.scalar("SELECT count(*) FROM corrections WHERE status = 'approved'") == 1


def paused_writes(lab: Lab, fake: FakePiWebApi) -> tuple[asyncio.Event, asyncio.Event, list[str]]:
    """Put a transport in front of the fake that holds every write request until `release` is
    set: `arrived` is set when one comes in, and each one's path is kept in the list."""
    arrived, release = asyncio.Event(), asyncio.Event()
    seen: list[str] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/recorded"):
            seen.append(request.url.path)
            arrived.set()
            await release.wait()
        return fake.handler(request)

    async def resolve(host: str, port: int) -> list[str]:
        return [PUBLIC_IP]

    lab.app.state.net_policy = NetPolicy(resolver=resolve, transport=httpx.MockTransport(slow))
    return arrived, release, seen


def refused_by_a_lock(lab: Lab, statement: str, **params) -> bool:
    """Whether another connection's statement waits for a row lock (for 200 ms, then gives up)."""
    lab.env.sql("SET lock_timeout = '200ms'")
    try:
        lab.env.sql(statement, **params)
    except OperationalError as exc:
        return type(exc.orig).__name__ == "LockNotAvailable"
    finally:
        lab.env.sql("RESET lock_timeout")
    return False


async def test_the_write_uses_the_source_as_the_publication_read_it(pi, monkeypatch):
    """A source disabled, or pointed elsewhere, before a queued publication runs is what the
    publication meets: nothing is sent. From its first check on, the publication holds the
    source's row and its credentials: a change of them waits until it is over."""
    lab, fake = pi
    fake.add_point(CORR, CORR_ID)
    flow = lab.series[FLOW]
    async with lab.client(inline_jobs=False) as c:
        target = await lab.target(c, "PI corrected", "pi_web_api", source_id=lab.source, suffix=".CORR")
        factory = for_org(lab.app.state.session_factory, DEFAULT_ORG_ID)
        before = len(fake.requests)

        async def run_queued() -> str | None:
            queued = await lab.publish(c, flow, target)
            assert queued["status"] == "queued"
            return queued["id"]

        first = await run_queued()
        lab.env.sql("UPDATE sources SET enabled = false WHERE id = :s", s=lab.source)
        outcome = await publishing.publish(factory, uuid.UUID(first), deps_of(lab.app.state))
        assert outcome == "source_unreachable" and fake.requests[before:] == []
        lab.env.sql("UPDATE sources SET enabled = true WHERE id = :s", s=lab.source)

        # Another address: the connector is built from the row the publication locked.
        second = await run_queued()
        lab.env.sql(
            "UPDATE sources SET config = jsonb_set(config, '{base_url}', CAST(:u AS jsonb)) WHERE id = :s",
            u=json.dumps("https://moved.example.com/piwebapi"),
            s=lab.source,
        )
        outcome = await publishing.publish(factory, uuid.UUID(second), deps_of(lab.app.state))
        assert outcome == "source_unreachable"
        assert fake.requests[before:] == [] and fake.writes == []
        lab.env.sql(
            "UPDATE sources SET config = jsonb_set(config, '{base_url}', CAST(:u AS jsonb)) WHERE id = :s",
            u=json.dumps(CONFIG["base_url"]),
            s=lab.source,
        )

        # Held from the first check (the layer is not read yet) to the last value.
        disable = "UPDATE sources SET enabled = false WHERE id = :s"
        forget = "DELETE FROM source_credentials WHERE source_id = :s"
        waited: list[bool] = []
        rows_of_layer = publishing._historian_rows

        def while_preparing(batch):
            waited.append(refused_by_a_lock(lab, disable, s=lab.source))
            return rows_of_layer(batch)

        def while_writing() -> None:
            waited.append(refused_by_a_lock(lab, disable, s=lab.source))
            waited.append(refused_by_a_lock(lab, forget, s=lab.source))

        monkeypatch.setattr(publishing, "_historian_rows", while_preparing)
        fake.on_write = while_writing
        third = await run_queued()
        outcome = await publishing.publish(factory, uuid.UUID(third), deps_of(lab.app.state))
        fake.on_write = None
        assert outcome == "published" and waited == [True, True, True]
        assert lab.env.scalar("SELECT enabled FROM sources WHERE id = :s", s=lab.source) is True
        # The publication is over: the same change goes through.
        assert not refused_by_a_lock(lab, disable, s=lab.source)
    no_source_tag_was_written(fake, since=before)


async def test_a_series_cannot_be_registered_on_a_tag_while_it_is_written(pi):
    """With a publication's write on its way, registering a series with the destination tag
    waits; it goes through when the publication is over, and the next publication to that tag
    is `would_write_source` without another request."""
    lab, fake = pi
    fake.add_point(CORR, CORR_ID)
    flow = lab.series[FLOW]
    async with lab.client(inline_jobs=False) as c:
        target = await lab.target(c, "PI corrected", "pi_web_api", source_id=lab.source, suffix=".CORR")
        factory = for_org(lab.app.state.session_factory, DEFAULT_ORG_ID)
        arrived, release, seen = paused_writes(lab, fake)
        queued = await lab.publish(c, flow, target)
        writing = asyncio.create_task(
            publishing.publish(factory, uuid.UUID(queued["id"]), deps_of(lab.app.state))
        )
        await asyncio.wait_for(arrived.wait(), 20)

        # Through the API, as an admin would, and straight into the table from elsewhere.
        point = [{"external_id": CORR, "name": "corrected flow"}]
        registering = asyncio.create_task(c.post(f"/api/sources/{lab.source}/series", json=point))
        await asyncio.sleep(0.6)
        assert not registering.done() and not writing.done()
        assert refused_by_a_lock(lab, "SELECT id FROM sources WHERE id = :s FOR NO KEY UPDATE", s=lab.source)
        assert lab.env.scalar("SELECT count(*) FROM series WHERE external_id = :e", e=CORR) == 0
        # A series that is already there needs no lock: registering it again does not wait.
        again = await c.post(
            f"/api/sources/{lab.source}/series", json=[{"external_id": FLOW, "name": "flow"}]
        )
        assert again.status_code == 200 and again.json()["created"] == 0

        release.set()
        assert await asyncio.wait_for(writing, 20) == "published"
        registered = await asyncio.wait_for(registering, 20)
        assert registered.status_code == 200 and registered.json()["created"] == 1
        assert len(fake.written[CORR_ID]) == MINUTES and len(seen) == 1

        requests = len(fake.requests)
        after = await lab.publish(c, flow, target)
        outcome = await publishing.publish(factory, uuid.UUID(after["id"]), deps_of(lab.app.state))
        assert outcome == "would_write_source"
        assert len(fake.requests) == requests and len(seen) == 1 and fake.source_writes == []


async def test_two_publications_to_one_point_write_one_after_the_other(pi, monkeypatch):
    """Two targets name one point in two spellings. While the first publication writes, the
    source's data server (which decides whether the spellings are one point) cannot be
    changed, so the second computes the same key and waits for the first."""
    lab, fake = pi
    fake.add_point(CORR, CORR_ID)
    flow = lab.series[FLOW]
    async with lab.client(inline_jobs=False) as c:
        full = await lab.target(c, "Full path", "pi_web_api", source_id=lab.source, suffix=".CORR")
        bare = await lab.target(
            c, "Bare name", "pi_web_api", source_id=lab.source, tags={flow: "FIC101.PV.CORR"}
        )
        factory = for_org(lab.app.state.session_factory, DEFAULT_ORG_ID)
        arrived, release, seen = paused_writes(lab, fake)
        first, second = [await lab.publish(c, flow, t) for t in (full, bare)]

        # With another data server the bare name would be another point, and another key.
        rename = (
            "UPDATE sources SET config = jsonb_set(config, '{data_server}', CAST(:d AS jsonb)) WHERE id = :s"
        )
        other = json.dumps("\\\\OTHER")
        held: list[bool] = []
        rows_of_layer = publishing._historian_rows

        def after_the_key(batch):
            # The first publication has computed its key and not yet made its final check.
            if not held:
                held.append(refused_by_a_lock(lab, rename, d=other, s=lab.source))
            return rows_of_layer(batch)

        monkeypatch.setattr(publishing, "_historian_rows", after_the_key)
        one = asyncio.create_task(publishing.publish(factory, uuid.UUID(first["id"]), deps_of(lab.app.state)))
        await asyncio.wait_for(arrived.wait(), 20)
        assert held == [True]
        assert refused_by_a_lock(lab, rename, d=other, s=lab.source)
        two = asyncio.create_task(
            publishing.publish(factory, uuid.UUID(second["id"]), deps_of(lab.app.state))
        )
        await asyncio.sleep(0.8)
        # The second has not sent anything: it waits for the first.
        assert not two.done() and len(seen) == 1 and fake.writes == []

        release.set()
        assert await asyncio.wait_for(one, 20) == "published"
        assert await asyncio.wait_for(two, 20) == "published"
        assert len(seen) == 2 and len(fake.written[CORR_ID]) == MINUTES
        stored = [p["location"] for p in await lab.publications(c, flow)]
        assert sorted(stored) == sorted([CORR, "FIC101.PV.CORR"])
    assert fake.source_writes == []


async def test_a_tag_another_source_of_the_type_reads_is_never_written(pi):
    """A second PI source of the workspace may be the same archive under another address: a
    tag named like a point it reads is refused when the target is saved and, when the series
    is registered later, by the worker; while a publication writes, a registration on that
    other source (and a new source of the type) waits. A source of another connector type,
    another workspace or another org is not looked at."""
    lab, fake = pi
    fake.add_point(CORR, CORR_ID)
    flow = lab.series[FLOW]
    second = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=second, o=DEFAULT_ORG_ID
    )
    async with lab.client(headers={"X-Tabayyun-Workspace": str(second)}) as other_ws:
        theirs = await lab.add_source(other_ws, "pi_web_api", "PI second", CONFIG, CREDENTIALS)
        await lab.register(other_ws, theirs, ["\\\\PISRV01\\TI-970"])
    async with lab.client(BOB, org=ORG_B) as bob:
        bobs = (
            await bob.post("/api/sources", json={"type": "pi_web_api", "name": "PI B", "config": CONFIG})
        ).json()
        await lab.register(bob, bobs["id"], ["\\\\PISRV01\\TI-980"])

    async with lab.client(inline_jobs=False) as c:
        elsewhere = {**CONFIG, "base_url": "https://pi.example.com/piwebapi", "data_server": "\\\\PIALIAS"}
        other = await lab.add_source(c, "pi_web_api", "PI by another name", elsewhere, CREDENTIALS)
        await lab.register(c, other, ["\\\\PIALIAS\\TI-900"])
        ua = await c.post(
            "/api/sources",
            json={
                "type": "opc_ua",
                "name": "UA",
                "config": {"endpoint_url": "opc.tcp://ua.example.com:4840"},
            },
        )
        await lab.register(c, ua.json()["id"], ["TI-960"])
        before = len(fake.requests)

        # At save: the other source's point in every spelling of its name.
        for tag in ("TI-900", "ti-900", "\\\\PISRV01\\TI-900", "\\\\PIALIAS\\ti-900", "\\\\THIRD\\TI-900"):
            body = {
                "name": "x",
                "type": "pi_web_api",
                "config": {"source_id": lab.source, "tags": {flow: tag}},
            }
            assert await refused(c, body) == "maps_to_source", tag
        # Not looked at: an OPC UA source, another workspace's source, another org's source.
        for n, tag in enumerate(("TI-960", "TI-970", "TI-980", "TI-9000")):
            made = await lab.target(c, f"Fine {n}", "pi_web_api", source_id=lab.source, tags={flow: tag})
            assert (await c.delete(f"{TARGETS}/{made}")).status_code == 204

        target = await lab.target(c, "PI corrected", "pi_web_api", source_id=lab.source, suffix=".CORR")
        factory = for_org(lab.app.state.session_factory, DEFAULT_ORG_ID)
        arrived, release, seen = paused_writes(lab, fake)
        queued = await lab.publish(c, flow, target)
        writing = asyncio.create_task(
            publishing.publish(factory, uuid.UUID(queued["id"]), deps_of(lab.app.state))
        )
        await asyncio.wait_for(arrived.wait(), 20)

        # While the values are on their way: the other source takes no new series, is not
        # changed, and no further source of the type appears.
        point = [{"external_id": "\\\\PIALIAS\\fic101.pv.corr", "name": "corrected flow, read"}]
        registering = asyncio.create_task(c.post(f"/api/sources/{other}/series", json=point))
        third = {"type": "pi_web_api", "name": "PI 3", "config": CONFIG}
        adding = asyncio.create_task(c.post("/api/sources", json=third))
        await asyncio.sleep(0.6)
        assert not registering.done() and not adding.done() and not writing.done()
        assert refused_by_a_lock(lab, "UPDATE sources SET enabled = false WHERE id = :s", s=other)
        # A source of another type and one of another workspace are not held.
        for free in (ua.json()["id"], theirs, bobs["id"]):
            assert not refused_by_a_lock(
                lab, "SELECT id FROM sources WHERE id = :s FOR NO KEY UPDATE", s=free
            )

        release.set()
        assert await asyncio.wait_for(writing, 20) == "published"
        registered = await asyncio.wait_for(registering, 20)
        assert registered.status_code == 200 and registered.json()["created"] == 1
        assert (await asyncio.wait_for(adding, 20)).status_code == 201
        assert len(seen) == 1 and len(fake.written[CORR_ID]) == MINUTES

        # The other source reads the corrected tag now: the worker refuses the next write.
        requests = len(fake.requests)
        again = await lab.publish(c, flow, target)
        outcome = await publishing.publish(factory, uuid.UUID(again["id"]), deps_of(lab.app.state))
        assert outcome == "would_write_source"
        assert len(fake.requests) == requests and len(seen) == 1
    no_source_tag_was_written(fake, since=before)


async def test_no_tag_other_source_and_unknown_source(pi):
    """A series the mapping gives no tag, a series of another source, and a target whose
    source is not (or no longer) a source of its type in the workspace."""
    lab, fake = pi
    flow, level = lab.series[FLOW], lab.series[LEVEL]
    async with lab.client() as c:
        await lab.approve(c, level, "mask", 0, 1)
        other = await lab.add_source(c, "pi_web_api", "PI 2", CONFIG, CREDENTIALS)
        ua_source = (
            await c.post(
                "/api/sources",
                json={
                    "type": "opc_ua",
                    "name": "UA",
                    "config": {"endpoint_url": "opc.tcp://ua.example.com:4840"},
                },
            )
        ).json()["id"]
        before = len(fake.requests)

        # unknown_source: no such source, a source of another type, no source id.
        for source in (str(uuid.uuid4()), ua_source, "nope", None):
            config = {"suffix": ".CORR"} | ({} if source is None else {"source_id": source})
            body = {"name": "x", "type": "pi_web_api", "config": config}
            assert await refused(c, body) == "unknown_source", source
        assert await refused(
            c, {"name": "x", "type": "opc_ua", "config": {"source_id": lab.source, "suffix": "x"}}
        ) == ("unknown_source")
        base = {"name": "x", "type": "pi_web_api"}
        assert await refused(c, base | {"config": {"source_id": lab.source}}) == "no_mapping"
        assert (
            await refused(c, base | {"config": {"source_id": lab.source, "suffix": ""}}) == "invalid_suffix"
        )
        assert (
            await refused(c, base | {"config": {"source_id": lab.source, "suffix": "a\tb"}})
            == "invalid_suffix"
        )
        assert (
            await refused(c, base | {"config": {"source_id": lab.source, "tags": {flow: ""}}})
            == "invalid_tags"
        )
        assert (
            await refused(c, base | {"config": {"source_id": lab.source, "tags": {"x": "T"}}})
            == "invalid_tags"
        )
        unknown = {str(uuid.uuid4()): "T"}
        assert (
            await refused(c, base | {"config": {"source_id": lab.source, "tags": unknown}}) == "invalid_tags"
        )
        attribute = {flow: "\\\\AFSRV01\\Plant\\Area1\\FIC101|Corrected"}
        assert (
            await refused(c, base | {"config": {"source_id": lab.source, "tags": attribute}})
            == "invalid_tags"
        )
        assert (
            await refused(c, base | {"config": {"source_id": lab.source, "folder": "x"}}) == "invalid_config"
        )

        # no_tag: a map without the series and no suffix.
        only_level = await lab.target(
            c, "Level only", "pi_web_api", source_id=lab.source, tags={level: "LIC201.CORR"}
        )
        asked = await c.post(f"/api/series/{flow}/publish", json={"target_id": only_level})
        assert (asked.status_code, asked.json()["detail"]) == (422, "no_tag")
        # An approval of the flow makes a publication for the target of its source, failed with the code.
        approved = await lab.approve(c, flow, "mask", 60, 61)
        [made, *_] = await lab.publications(c, flow)
        assert (made["status"], made["error"], made["correction_id"]) == ("failed", "no_tag", approved["id"])

        # other_source: the target writes through another source than the series'.
        elsewhere = await lab.target(c, "Other PI", "pi_web_api", source_id=other, suffix=".CORR")
        asked = await c.post(f"/api/series/{flow}/publish", json={"target_id": elsewhere})
        assert (asked.status_code, asked.json()["detail"]) == (422, "other_source")
        # An approval makes no publication for a target that does not take the series.
        await lab.approve(c, flow, "mask", 62, 63)
        assert elsewhere not in {p["target"]["id"] for p in await lab.publications(c, flow)}

        # unknown_source later: the target's source is gone (no foreign key from the JSON).
        lab.env.sql("DELETE FROM source_credentials WHERE source_id = :s", s=other)
        lab.env.sql("DELETE FROM sources WHERE id = :s", s=other)
        asked = await c.post(f"/api/series/{flow}/publish", json={"target_id": elsewhere})
        assert (asked.status_code, asked.json()["detail"]) == (422, "unknown_source")
        assert (await c.get(f"{TARGETS}/{elsewhere}")).json()["config"]["source_id"] == other
    assert fake.requests[before:] == [] and fake.writes == [] and fake.source_writes == []


async def test_a_queued_publication_meets_the_target_as_it_is_when_it_runs(pi):
    """The worker resolves the tag itself: a target changed between the request and the job
    fails the publication with `no_tag`."""
    lab, fake = pi
    flow, level = lab.series[FLOW], lab.series[LEVEL]
    async with lab.client(inline_jobs=False) as c:
        target = await lab.target(c, "PI corrected", "pi_web_api", source_id=lab.source, suffix=".CORR")
        queued = await lab.publish(c, flow, target)
        change = {"config": {"source_id": lab.source, "tags": {level: "LIC201.CORR"}}}
        assert (await c.patch(f"{TARGETS}/{target}", json=change)).status_code == 200
        factory = for_org(lab.app.state.session_factory, DEFAULT_ORG_ID)
        assert await publishing.publish(factory, uuid.UUID(queued["id"]), deps_of(lab.app.state)) == "no_tag"
    assert fake.writes == [] and fake.source_writes == []


async def test_a_source_or_series_of_another_workspace_or_org_is_not_known(pi):
    """`unknown_source` and `invalid_tags` for ids that exist elsewhere: another workspace
    of the org, and another org."""
    lab, fake = pi
    flow = lab.series[FLOW]
    second = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=second, o=DEFAULT_ORG_ID
    )
    elsewhere = {"X-Tabayyun-Workspace": str(second)}
    async with lab.client(headers=elsewhere) as other:
        theirs = await lab.add_source(other, "pi_web_api", "PI second", CONFIG, CREDENTIALS)
        their_series = (await lab.register(other, theirs, [LEVEL]))[LEVEL]
        base = {"name": "x", "type": "pi_web_api"}
        # The default workspace's source and series, asked for from the second workspace.
        assert (
            await refused(other, base | {"config": {"source_id": lab.source, "suffix": ".C"}})
            == "unknown_source"
        )
        tags = {"source_id": theirs, "tags": {flow: "FIC101.CORR"}}
        assert await refused(other, base | {"config": tags}) == "invalid_tags"
        # In its own workspace the same source tag is refused, and a tag of its own is taken:
        # `\\PISRV01\FIC101.PV` is no series of the second workspace's source.
        own = {"source_id": theirs, "tags": {their_series: LEVEL}}
        assert await refused(other, base | {"config": own}) == "maps_to_source"
        made = await lab.target(
            other, "Second", "pi_web_api", source_id=theirs, tags={their_series: "LIC201.CORR"}
        )
    async with lab.client() as c:
        base = {"name": "x", "type": "pi_web_api"}
        assert await refused(c, base | {"config": {"source_id": theirs, "suffix": ".C"}}) == "unknown_source"
        tags = {"source_id": lab.source, "tags": {their_series: "LIC201.CORR"}}
        assert await refused(c, base | {"config": tags}) == "invalid_tags"
        assert (await c.get(f"{TARGETS}/{made}")).status_code == 404
        assert (await c.post(f"/api/series/{flow}/publish", json={"target_id": made})).status_code == 404
        mine = await lab.target(c, "Mine", "pi_web_api", source_id=lab.source, suffix=".CORR")
    async with lab.client(BOB, org=ORG_B) as bob:
        base = {"name": "x", "type": "pi_web_api"}
        assert (
            await refused(bob, base | {"config": {"source_id": lab.source, "suffix": ".C"}})
            == "unknown_source"
        )
        bobs = (
            await bob.post("/api/sources", json={"type": "pi_web_api", "name": "PI B", "config": CONFIG})
        ).json()
        tags = {"source_id": bobs["id"], "tags": {flow: "FIC101.CORR"}}
        assert await refused(bob, base | {"config": tags}) == "invalid_tags"
        for method, path, body in (
            ("GET", f"{TARGETS}/{mine}", None),
            ("PATCH", f"{TARGETS}/{mine}", {"config": {"source_id": bobs["id"], "suffix": ".X"}}),
            ("POST", f"/api/series/{flow}/publish", {"target_id": mine}),
        ):
            assert (await bob.request(method, path, json=body)).status_code == 404, (method, path)
        assert (await bob.get(TARGETS)).json() == {"items": []}
    assert (
        lab.env.scalar("SELECT config ->> 'source_id' FROM publish_targets WHERE id = :t", t=mine)
        == lab.source
    )
    assert fake.writes == [] and fake.source_writes == []


# OPC UA


@pytest.fixture
async def opc(admin_env, tmp_path):
    lab = Lab(admin_env, tmp_path, ua_policy())
    assert UA_DAY0 == DAY0
    async with running_server(corrected=True, history_update=True) as server:
        async with lab.client() as owner:
            lab.source = await lab.add_source(
                owner, "opc_ua", "SCADA", server.config(), {"kind": "anonymous"}
            )
            lab.series = await lab.register(owner, lab.source, [server.node_id("FIC101.PV")])
            await lab.fetch(owner, lab.source)
            await lab.approve(
                owner, lab.series[server.node_id("FIC101.PV")], "transform.affine", 0, 30, scale=10
            )
        yield lab, server


async def test_an_opc_ua_publication_lands_in_the_mapped_nodes_history(opc, monkeypatch):
    """Corrected values go into `FIC101.CORR` by HistoryUpdate (see `opcua_server` for what
    serves it); the node the series is read from holds what it held, and its present value
    and the corrected node's are not written. A node without history gives
    `history_update_unsupported`, a tag that became a source node `would_write_source`."""
    lab, server = opc
    monkeypatch.setattr(opc_connector, "WRITE_CHUNK", 50)
    flow_node, corr_node = server.node_id("FIC101.PV"), server.node_id("FIC101.CORR")
    level_node = server.node_id("LIC201.PV")
    flow = lab.series[flow_node]
    source_before = server.history("FIC101.PV")
    level_before = server.history("LIC201.PV")
    raw = [dv.Value.Value for dv in source_before[:MINUTES]]
    async with lab.client() as c:
        target = await lab.target(
            c, "SCADA corrected", "opc_ua", source_id=lab.source, tags={flow: corr_node}
        )
        # `FIC101.PV.CORR` is no node of the server, and Tabayyun makes none.
        suffixed = await lab.target(c, "Suffixed", "opc_ua", source_id=lab.source, suffix=".CORR")
        no_history = await lab.target(
            c, "No history", "opc_ua", source_id=lab.source, tags={flow: server.node_id("TI102.CORR")}
        )
        becomes_source = await lab.target(c, "Level", "opc_ua", source_id=lab.source, tags={flow: level_node})
        # The first guard, in the node id's other spelling too.
        for tag in (flow_node, f"ns={server.ns};s=FIC101.PV ", f" {flow_node}"):
            body = {"name": "x", "type": "opc_ua", "config": {"source_id": lab.source, "tags": {flow: tag}}}
            assert await refused(c, body) == "maps_to_source", tag
        for tag in ("FIC101.CORR", "nsu=urn:tabayyun:plant;s=FIC101.CORR"):
            body = {"name": "x", "type": "opc_ua", "config": {"source_id": lab.source, "tags": {flow: tag}}}
            assert await refused(c, body) == "invalid_tags", tag
        # The level node becomes a series of the source after its target was saved.
        await lab.register(c, lab.source, [level_node])

        published = await lab.publish(c, flow, target)
        assert (published["status"], published["error"]) == ("published", None), published
        assert (published["rows"], published["location"]) == (MINUTES, corr_node)
        assert server.updates == [(corr_node, 50), (corr_node, 50), (corr_node, 20)]
        stored = server.history("FIC101.CORR")
        assert [dv.SourceTimestamp for dv in stored] == [DAY0 + timedelta(minutes=m) for m in range(MINUTES)]
        assert [dv.Value.Value for dv in stored[:30]] == pytest.approx([10 * v for v in raw[:30]])
        assert [dv.Value.Value for dv in stored[30:]] == raw[30:]
        # Minute 100 is GoodLocalOverride at the source: uncertain in Tabayyun, Uncertain written.
        assert [stored[m].StatusCode.name for m in (0, 60, 100)] == ["Good", "Good", "Uncertain"]

        missing = await lab.publish(c, flow, suffixed)
        assert (missing["status"], missing["error"]) == ("failed", "tag_not_found")
        unsupported = await lab.publish(c, flow, no_history)
        assert (unsupported["status"], unsupported["error"]) == ("failed", "history_update_unsupported")
        refused_write = await lab.publish(c, flow, becomes_source)
        assert (refused_write["status"], refused_write["error"]) == ("failed", "would_write_source")

        # A second OPC UA source of the workspace reads a node with the identifier of
        # `TI102.CORR` in another namespace index (indexes are each server's own): a map to it
        # is refused at save, and the target that was saved before fails in the worker.
        again = await c.post(
            "/api/sources",
            json={
                "type": "opc_ua",
                "name": "SCADA 2",
                "config": {"endpoint_url": "opc.tcp://ua2.example.com:4840"},
            },
        )
        await lab.register(c, again.json()["id"], ["ns=7;s=TI102.CORR"])
        body = {"name": "x", "type": "opc_ua", "config": {"source_id": lab.source}}
        body["config"]["tags"] = {flow: server.node_id("TI102.CORR")}
        assert await refused(c, body) == "maps_to_source"
        updates = list(server.updates)
        elsewhere = await lab.publish(c, flow, no_history)
        assert (elsewhere["status"], elsewhere["error"]) == ("failed", "would_write_source")
        assert server.updates == updates

    # Every HistoryUpdate the server got was for the corrected node.
    assert {node for node, _count in server.updates} == {corr_node}
    assert server.history("FIC101.PV") == source_before
    assert server.history("LIC201.PV") == level_before
    assert await server.nodes["FIC101.PV"].read_value() == 0.0
    assert await server.nodes["FIC101.CORR"].read_value() == 0.0
    assert await server.nodes["TI102.CORR"].read_value() == 0.0
