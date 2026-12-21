"""`impute.clear_sky` and `impute.power_curve` as corrections (spec 066): preview and apply,
the turbine group the wind speed comes from, the recorded `wind_speed_series_id`, the 422s,
and that a group or a series of another org or another workspace is never used."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pyarrow as pa
import pytest

from admin_support import BOB, ORG_B, WORKSPACE_B
from tabayyun.authz.scope import Scope
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, Series
from tabayyun.services import corrections, turbine_wind
from tabayyun.services.timeconv import datetime_to_ns
from tenancy import org_session

HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
H0 = datetime_to_ns(HOUR0)
HOUR = 3600 * 10**9
HOURS = 6 * 24
MISSING = (60, 61, 62)
ESTIMATED = 3
NOT_A_TURBINE = "the series is not the power member of a turbine group with a wind speed"
KEY_NOT_ALLOWED = "wind_speed_series_id is set by the server and may not be sent"
CURVE = {"bin_width": 0.5, "min_bin": 5}


def at(hour: int) -> str:
    return str(H0 + hour * HOUR)


def speed(hour: int) -> float:
    """The wind speed at the turbine: it steps through 4 to 13 m/s."""
    return 4.0 + hour % 10


def power(hour: int) -> float:
    return 10.0 * speed(hour)


def bell(hour: int) -> float:
    """A PV plant's day at 48° N in January: a bell around 11:00 UTC, nothing at night."""
    return max(0.0, 50.0 - 4.0 * (hour % 24 - 11) ** 2)


class Farm:
    """A turbine's power (hours 60 to 62 missing) and wind speed in the default workspace,
    and clients that share one cache folder."""

    def __init__(self, env, tmp_path) -> None:
        self.env, self.cache_url = env, str(tmp_path)
        self.power = self.wind = ""

    def client(self, user: uuid.UUID | None = None, **settings):
        return self.env.client(user, cache_url=self.cache_url, **settings)

    @property
    def app(self):
        return self.env.apps[-1]

    async def upload(self, client, name: str, values: dict[int, float]) -> str:
        """Upload hourly values `{hour: value}` as the series `name`; its id."""
        rows = "ts,value\n" + "".join(
            f"{(HOUR0 + timedelta(hours=h)).isoformat()},{v}\n" for h, v in sorted(values.items())
        )
        r = await client.post(
            "/api/runs", files={"file": ("f.csv", rows.encode(), "text/csv")}, data={"series_id": name}
        )
        assert r.status_code == 202, r.text
        run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        return run["series"][0]["id"]

    async def group(self, client, name: str, power_id: str, wind_id: str) -> str:
        """A turbine group of the two series, through the API; its id."""
        members = [{"series_id": power_id, "role": "power"}, {"series_id": wind_id, "role": "wind_speed"}]
        r = await client.post(
            "/api/series-groups", json={"name": name, "kind": "turbine", "members": members}
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def plant_group(self, org: uuid.UUID, workspace: uuid.UUID, power_id: str, wind_id: str) -> str:
        """A turbine group written past the API, as no client could make it: in any org and
        workspace, of any two series."""
        group = str(uuid.uuid4())
        self.env.sql(
            "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
            "VALUES (:id, :o, :w, :n, 'turbine')",
            id=group,
            o=org,
            w=workspace,
            n=f"planted {group[:8]}",
        )
        for position, (series, role) in enumerate(((power_id, "power"), (wind_id, "wind_speed"))):
            self.env.sql(
                "INSERT INTO series_group_members (org_id, group_id, series_id, role, position) "
                "VALUES (:o, :g, :s, :r, :p)",
                o=org,
                g=group,
                s=series,
                r=role,
                p=position,
            )
        return group

    def body(self, start: int, end: int, method: str = "impute.power_curve", **params) -> dict:
        return {"method": method, "params": params, "from": at(start), "to": at(end)}

    async def preview(self, client, series_id: str, **body):
        return await client.post(f"/api/series/{series_id}/corrections/preview", json=body)

    async def propose(self, client, series_id: str, **body):
        return await client.post(f"/api/series/{series_id}/corrections", json={**body, "reason": "test"})

    async def layer(self, series_id: str, version: int | None) -> dict[int, tuple[float, int]]:
        """The series' layer at a version as `{hour: (value, quality code)}`."""
        async with org_session(self.app) as session:
            series = await session.get(Series, uuid.UUID(series_id))
            batch = await corrections.read_layer(
                self.app.state.run_cache, session, series, version, H0 - HOUR, H0 + (HOURS + 1) * HOUR
            )
        return {} if batch is None else rows_of(batch)

    async def layer_latest(self, series_id: str) -> dict[int, tuple[float, int]]:
        """The series' corrected layer at its highest approved version; raw without one."""
        async with org_session(self.app) as session:
            version = await corrections.latest_approved(session, uuid.UUID(series_id))
        return await self.layer(series_id, version)

    async def found(self, org: uuid.UUID, workspace: uuid.UUID, series_id: str) -> str | None:
        """What the lookup finds for the series, asked in `org`'s tenant context for
        `workspace`: the wind-speed series' id."""
        async with org_session(self.app, org) as session:
            scope = Scope(org_id=org, workspace_id=workspace)
            wind = await turbine_wind.wind_speed_of(session, scope, uuid.UUID(series_id))
        return None if wind is None else str(wind.id)


def rows_of(batch: pa.RecordBatch) -> dict[int, tuple[float, int]]:
    ts = batch.column("ts").cast(pa.int64()).to_pylist()
    values, quality = batch.column("value").to_pylist(), batch.column("quality").to_pylist()
    return {(t - H0) // HOUR: (v, q) for t, v, q in zip(ts, values, quality, strict=True)}


@pytest.fixture
async def farm(admin_env, tmp_path):
    made = Farm(admin_env, tmp_path)
    async with made.client() as owner:
        made.power = await made.upload(
            owner, "wt-power", {h: power(h) for h in range(HOURS) if h not in MISSING}
        )
        made.wind = await made.upload(owner, "wt-wind", {h: speed(h) for h in range(HOURS)})
    return made


async def test_power_curve_preview_and_apply(farm):
    """The preview and the applied correction fill the gap from the group's wind speed with
    the same values, and the stored parameters name the wind-speed series."""
    async with farm.client() as c:
        await farm.group(c, "WT 1", farm.power, farm.wind)
        seen = await farm.preview(c, farm.power, **farm.body(56, 68, **CURVE))
        assert seen.status_code == 200, seen.text
        stats = {"rows": 12, "changed": 0, "added": 3, "removed": 0, "unrepaired": 0}
        assert seen.json()["stats"] == stats
        assert seen.json()["ranges"] == [
            {"from": at(60), "to": str(H0 + 62 * HOUR + 1), "changed": 0, "added": 3, "removed": 0}
        ]
        after = dict(zip(seen.json()["after"]["ts"], seen.json()["after"]["values"], strict=True))
        assert [after[at(h)] for h in MISSING] == [power(h) for h in MISSING]
        # Nothing is stored by a preview.
        assert farm.env.scalar("SELECT count(*) FROM corrections") == 0

        made = await farm.propose(c, farm.power, **farm.body(56, 68, **CURVE))
        assert made.status_code == 201, made.text
        body = made.json()
        assert (body["status"], body["method"], body["stats"]) == ("computed", "impute.power_curve", stats)
        assert body["params"] == {**CURVE, "wind_speed_series_id": farm.wind}
        assert farm.env.scalar("SELECT params->>'wind_speed_series_id' FROM corrections") == farm.wind
        one = (await c.get(f"/api/corrections/{body['id']}")).json()
        assert one["params"]["wind_speed_series_id"] == farm.wind
        approved = await c.post(f"/api/corrections/{body['id']}/approve")
        assert approved.status_code == 200, approved.text
        layer = await farm.layer(farm.power, 1)
        assert {h: layer[h] for h in MISSING} == {h: (power(h), ESTIMATED) for h in MISSING}
        assert len(layer) == HOURS
        # The wind speed is only read.
        assert await farm.layer(farm.wind, None) == {h: (speed(h), 0) for h in range(HOURS)}

        # With its defaults, and as a step of a precedence: the id is recorded on the step.
        plain = await farm.propose(c, farm.power, **farm.body(56, 68))
        assert plain.status_code == 201 and plain.json()["params"] == {"wind_speed_series_id": farm.wind}
        steps = [{"method": "impute.power_curve", "min_bin": 3}, {"method": "impute.linear"}]
        both = await farm.propose(c, farm.power, **farm.body(56, 68, "impute.precedence", steps=steps))
        assert both.status_code == 201, both.text
        assert both.json()["status"] == "computed", both.json()
        assert both.json()["params"] == {
            "steps": [
                {"method": "impute.power_curve", "min_bin": 3, "wind_speed_series_id": farm.wind},
                {"method": "impute.linear"},
            ]
        }
        seen = await farm.preview(c, farm.power, **farm.body(56, 68, "impute.precedence", steps=steps))
        assert seen.status_code == 200 and seen.json()["stats"]["added"] == 0  # version 1 filled the gap


async def test_preview_and_apply_give_the_same_values(farm):
    """Behaviour 15: the rows a preview shows inside the window are the rows the computed
    correction writes, where the wind speed has a gap of its own too."""
    async with farm.client() as c:
        # A second turbine whose wind speed misses hour 61.
        gappy = await farm.upload(c, "wt2-wind", {h: speed(h) for h in range(HOURS) if h != 61})
        twin = await farm.upload(c, "wt2-power", {h: power(h) for h in range(HOURS) if h not in MISSING})
        await farm.group(c, "WT 2", twin, gappy)
        made = await farm.propose(c, twin, **farm.body(56, 68))
        assert made.status_code == 201, made.text
        assert made.json()["stats"] == {"rows": 11, "changed": 0, "added": 2, "removed": 0, "unrepaired": 1}
        assert made.json()["params"] == {"wind_speed_series_id": gappy}
    async with org_session(farm.app) as session:
        series = await session.get(Series, uuid.UUID(twin))
        proposal = corrections.validate_preview(
            series, method="impute.power_curve", params={}, from_=at(56), to=at(68)
        )
        shown = await corrections.preview(session, farm.app.state.run_cache, series, proposal, 100_000)
        written = await corrections.read_layer(
            farm.app.state.run_cache, session, series, None, H0 + 56 * HOUR, H0 + 68 * HOUR
        )
    stored = await asyncio.to_thread(
        farm.app.state.run_cache.read_layer,
        layer=corrections.corrected_layer(1),
        source_id=str(series.source_id),
        series_id=twin,
        start_ns=H0 + 56 * HOUR,
        end_ns=H0 + 68 * HOUR,
    )
    assert shown.stats == made.json()["stats"]
    previewed = {h: row for h, row in rows_of(shown.after).items() if 56 <= h < 68}
    assert previewed == rows_of(stored)
    assert {h: previewed[h] for h in (60, 62)} == {h: (power(h), ESTIMATED) for h in (60, 62)}
    assert 61 not in previewed and set(previewed) - set(rows_of(written)) == {60, 62}


async def test_a_series_outside_a_turbine_group_is_refused(farm):
    """Behaviour 14: 422 unless the series is the power member of exactly one turbine group
    with a wind speed; nothing is stored. A client may not name the wind-speed series."""
    async with farm.client() as c:
        other = await farm.upload(c, "other-wind", {h: speed(h) for h in range(HOURS)})
        body = farm.body(56, 68)

        async def refused(series_id: str, payload: dict, detail: str) -> None:
            for call in (farm.preview, farm.propose):
                r = await call(c, series_id, **payload)
                assert (r.status_code, r.json()) == (422, {"detail": detail}), r.text
            assert farm.env.scalar("SELECT count(*) FROM corrections") == 0

        precedence = farm.body(56, 68, "impute.precedence", steps=[{"method": "impute.power_curve"}])
        # No group at all.
        await refused(farm.power, body, NOT_A_TURBINE)
        await refused(farm.power, precedence, NOT_A_TURBINE)
        # A group of another kind, and a turbine in which the series is the wind speed.
        related = [{"series_id": farm.power, "role": "member"}, {"series_id": farm.wind, "role": "member"}]
        r = await c.post("/api/series-groups", json={"name": "pair", "kind": "related", "members": related})
        assert r.status_code == 201, r.text
        await refused(farm.power, body, NOT_A_TURBINE)
        first = await farm.group(c, "WT 1", farm.power, farm.wind)
        await refused(farm.wind, body, NOT_A_TURBINE)
        # The power member of one turbine: accepted. Of two: which wind speed is not said.
        assert (await farm.preview(c, farm.power, **body)).status_code == 200
        second = await farm.group(c, "WT 1 again", farm.power, other)
        await refused(farm.power, body, NOT_A_TURBINE)
        assert (await c.delete(f"/api/series-groups/{second}")).status_code == 204

        # The key the server records is not a parameter a client sends, whatever it names.
        for named in (farm.wind, other, str(uuid.uuid4())):
            await refused(farm.power, farm.body(56, 68, wind_speed_series_id=named), KEY_NOT_ALLOWED)
            step = {"method": "impute.power_curve", "wind_speed_series_id": named}
            await refused(farm.power, farm.body(56, 68, "impute.precedence", steps=[step]), KEY_NOT_ALLOWED)
        await refused(
            farm.power, farm.body(56, 68, "impute.linear", wind_speed_series_id=other), KEY_NOT_ALLOWED
        )
        # Parameters the core refuses.
        for params, message in (({"bin_width": 0}, "bin_width"), ({"min_bin": 0}, "min_bin")):
            r = await farm.preview(c, farm.power, **farm.body(56, 68, **params))
            assert r.status_code == 422 and message in r.json()["detail"], r.text
        assert (await c.delete(f"/api/series-groups/{first}")).status_code == 204
        await refused(farm.power, body, NOT_A_TURBINE)


async def test_a_group_of_another_org_or_workspace_is_never_used(farm):
    """The lookup stays in the caller's org and workspace: a turbine group elsewhere that
    names the series, and a wind-speed member that lives elsewhere, are not found, and do
    not stand in the way of the series' own group."""
    second = uuid.uuid4()
    farm.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=second, o=DEFAULT_ORG_ID
    )
    # A wind speed of 99 m/s in another workspace of the org and in another org: a curve
    # read from it would have no bin for the gap, so its use would show.
    foreign = {h: 99.0 for h in range(HOURS)}
    async with farm.client(headers={"X-Tabayyun-Workspace": str(second)}) as elsewhere:
        wind_second = await farm.upload(elsewhere, "wind-second", foreign)
    async with farm.client(BOB, org=ORG_B) as bob:
        wind_b = await farm.upload(bob, "wind-b", foreign)
    assert farm.env.scalar("SELECT workspace_id FROM series WHERE id = :s", s=wind_second) == second
    assert farm.env.scalar("SELECT org_id FROM series WHERE id = :s", s=wind_b) == ORG_B

    here = (DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID)
    body = farm.body(56, 68)
    async with farm.client() as c:
        # Groups elsewhere that name the series as their power member.
        farm.plant_group(DEFAULT_ORG_ID, second, farm.power, wind_second)
        farm.plant_group(ORG_B, WORKSPACE_B, farm.power, wind_b)
        assert await farm.found(*here, farm.power) is None
        for call in (farm.preview, farm.propose):
            r = await call(c, farm.power, **body)
            assert (r.status_code, r.json()) == (422, {"detail": NOT_A_TURBINE}), r.text
        # Groups here whose wind speed lives elsewhere.
        strays = [
            farm.plant_group(*here, farm.power, wind_second),
            farm.plant_group(*here, farm.power, wind_b),
        ]
        for stray in strays:
            # One of them is a turbine at a time, so that it is the one group of the series.
            for group in strays:
                kind = "turbine" if group == stray else "related"
                farm.env.sql("UPDATE series_groups SET kind = :k WHERE id = :id", k=kind, id=group)
            assert await farm.found(*here, farm.power) is None
            for call in (farm.preview, farm.propose):
                r = await call(c, farm.power, **body)
                assert (r.status_code, r.json()) == (422, {"detail": NOT_A_TURBINE}), r.text
        for group in strays:
            farm.env.sql("DELETE FROM series_group_members WHERE group_id = :id", id=group)
            farm.env.sql("DELETE FROM series_groups WHERE id = :id", id=group)
        assert farm.env.scalar("SELECT count(*) FROM corrections") == 0

        # The series' own group, beside the two planted elsewhere: it is the one group, and
        # its wind speed fills the gap.
        await farm.group(c, "WT 1", farm.power, farm.wind)
        assert await farm.found(*here, farm.power) == farm.wind
        made = await farm.propose(c, farm.power, **body)
        assert made.status_code == 201, made.text
        assert made.json()["params"] == {"wind_speed_series_id": farm.wind}
        assert made.json()["stats"] == {"rows": 12, "changed": 0, "added": 3, "removed": 0, "unrepaired": 0}
        assert (await c.post(f"/api/corrections/{made.json()['id']}/approve")).status_code == 200
        layer = await farm.layer(farm.power, 1)
        assert {h: layer[h] for h in MISSING} == {h: (power(h), ESTIMATED) for h in MISSING}

    # Asked for another workspace or from another org, the same series has no wind speed:
    # the scope's workspace filters the group, the tenant context hides the rest.
    assert await farm.found(DEFAULT_ORG_ID, second, farm.power) is None
    assert await farm.found(ORG_B, WORKSPACE_B, farm.power) is None
    assert await farm.found(ORG_B, DEFAULT_WORKSPACE_ID, farm.power) is None
    assert await farm.found(DEFAULT_ORG_ID, WORKSPACE_B, farm.power) is None
    # Neither do the people there reach the series at all.
    async with farm.client(BOB, org=ORG_B) as bob:
        assert (await farm.preview(bob, farm.power, **body)).status_code == 404
    async with farm.client(headers={"X-Tabayyun-Workspace": str(second)}) as elsewhere:
        assert (await farm.preview(elsewhere, farm.power, **body)).status_code == 404


async def test_the_worker_fails_a_proposal_whose_group_changed(farm):
    """The computation looks the wind speed up again: another one than the proposal recorded,
    or none, fails the correction with a line that says so."""
    async with farm.client() as c:
        other = await farm.upload(c, "other-wind", {h: speed(h) for h in range(HOURS)})
        group = await farm.group(c, "WT 1", farm.power, farm.wind)
    async with farm.client(inline_jobs=False) as c:
        ids = []
        for _ in range(3):
            made = await farm.propose(c, farm.power, **farm.body(56, 68))
            assert made.status_code == 201 and made.json()["status"] == "proposed", made.text
            assert made.json()["params"] == {"wind_speed_series_id": farm.wind}
            ids.append(made.json()["id"])
        factory = for_org(farm.app.state.session_factory, DEFAULT_ORG_ID)
        cache = farm.app.state.run_cache

        async def computed(correction_id: str) -> tuple[str, str | None]:
            await corrections.compute(factory, uuid.UUID(correction_id), cache, 100_000)
            done = (await c.get(f"/api/corrections/{correction_id}")).json()
            return done["status"], done["error"]

        assert await computed(ids[0]) == ("computed", None)
        members = [{"series_id": farm.power, "role": "power"}, {"series_id": other, "role": "wind_speed"}]
        r = await c.patch(f"/api/series-groups/{group}", json={"members": members})
        assert r.status_code == 200, r.text
        assert await computed(ids[1]) == ("failed", turbine_wind.GROUP_CHANGED)
        assert (await c.delete(f"/api/series-groups/{group}")).status_code == 204
        assert await computed(ids[2]) == ("failed", NOT_A_TURBINE)
        assert farm.env.scalar("SELECT count(*) FROM corrected_ranges") == 1


async def test_clear_sky_preview_and_apply(farm):
    """`impute.clear_sky` needs the series' location; with one, the preview and the applied
    correction fill the gap with the plant's shape of the neighbouring days."""
    gap = (58, 59, 60)
    async with farm.client() as c:
        plant = await farm.upload(c, "pv", {h: bell(h) for h in range(HOURS) if h not in gap})
        body = farm.body(56, 64, "impute.clear_sky", days=2)
        for call in (farm.preview, farm.propose):
            r = await call(c, plant, **body)
            assert r.status_code == 422 and "needs the series' location" in r.json()["detail"], r.text
        located = await c.patch(
            f"/api/series/{plant}", json={"metadata": {"latitude": 48.1, "longitude": 11.6}}
        )
        assert located.status_code == 200, located.text
        r = await farm.preview(c, plant, **farm.body(56, 64, "impute.clear_sky", days=61))
        assert r.status_code == 422 and "days must be 1 to 60" in r.json()["detail"], r.text

        seen = await farm.preview(c, plant, **body)
        assert seen.status_code == 200, seen.text
        stats = {"rows": 8, "changed": 0, "added": 3, "removed": 0, "unrepaired": 0}
        assert seen.json()["stats"] == stats
        after = dict(zip(seen.json()["after"]["ts"], seen.json()["after"]["values"], strict=True))
        made = await farm.propose(c, plant, **body)
        assert made.status_code == 201, made.text
        assert (made.json()["status"], made.json()["stats"]) == ("computed", stats)
        assert made.json()["params"] == {"days": 2}
        assert (await c.post(f"/api/corrections/{made.json()['id']}/approve")).status_code == 200
        layer = await farm.layer(plant, 1)
        for h in gap:
            value, quality = layer[h]
            assert quality == ESTIMATED and value == pytest.approx(bell(h), rel=0.05)
            assert after[at(h)] == value
        # By default four days each way, of which the series has two before the gap.
        plain = await farm.propose(c, plant, **farm.body(56, 64, "impute.clear_sky"))
        assert plain.status_code == 201 and plain.json()["params"] == {}
        assert plain.json()["stats"]["added"] == 0  # version 1 filled the gap


async def test_a_dense_wind_speed_is_refused_before_it_is_read(farm):
    """The power series' coverage does not bound the wind speed's: a wind-speed series with
    more rows in the span than a correction may read is `window_too_large`, for the preview
    and for the worker, and the cache is not asked for it."""
    async with farm.client() as c:
        # Six days every ten minutes: 864 rows, against the power's 141.
        dense = await farm.upload(c, "dense-wind", {i / 6: speed(i // 6) for i in range(HOURS * 6)})
        await farm.group(c, "WT dense", farm.power, dense)
    async with farm.client(correction_max_rows=500) as c:
        cache = farm.app.state.run_cache
        read, original = [], cache.read_layer

        def recording(**kwargs):
            read.append(kwargs["series_id"])
            return original(**kwargs)

        cache.read_layer = recording
        seen = await farm.preview(c, farm.power, **farm.body(56, 68))
        assert (seen.status_code, seen.json()) == (422, {"detail": "window_too_large"})
        made = await farm.propose(c, farm.power, **farm.body(56, 68))
        assert made.status_code == 201, made.text
        assert (made.json()["status"], made.json()["error"]) == ("failed", "window too large")
        assert read == []
        # The series alone is within the limit: an operation without the wind speed runs.
        line = await farm.propose(c, farm.power, **farm.body(56, 68, "impute.linear"))
        assert line.status_code == 201 and line.json()["status"] == "computed", line.text
        assert read and dense not in read
    assert farm.env.scalar("SELECT count(*) FROM corrected_ranges WHERE added > 0") == 1


async def test_an_approval_is_refused_when_the_groups_wind_speed_changed(farm):
    """A computed power curve was built from the wind speed it recorded. When the group has
    another one by the time of the approval, or none, the approval is 409
    `wind_speed_changed` and nothing enters the corrected layer; with the group as it was,
    the approval goes through. The same for a precedence with a power-curve step."""
    steps = [{"method": "impute.power_curve"}, {"method": "impute.linear"}]
    async with farm.client() as c:
        other = await farm.upload(c, "other-wind", {h: speed(h) for h in range(HOURS)})
        group = await farm.group(c, "WT 1", farm.power, farm.wind)

        async def members(wind_id: str) -> None:
            body = [{"series_id": farm.power, "role": "power"}, {"series_id": wind_id, "role": "wind_speed"}]
            r = await c.patch(f"/api/series-groups/{group}", json={"members": body})
            assert r.status_code == 200, r.text

        async def refused(correction_id: str) -> None:
            r = await c.post(f"/api/corrections/{correction_id}/approve")
            assert (r.status_code, r.json()) == (409, {"detail": "wind_speed_changed"}), r.text
            assert (await c.get(f"/api/corrections/{correction_id}")).json()["status"] == "computed"
            assert farm.env.scalar("SELECT count(*) FROM corrections WHERE status = 'approved'") == 0
            assert await farm.layer(farm.power, None) == await farm.layer_latest(farm.power)

        made = {}
        for name, body in (
            ("curve", farm.body(56, 68)),
            ("precedence", farm.body(56, 68, "impute.precedence", steps=steps)),
            ("legacy", farm.body(70, 72)),
        ):
            r = await farm.propose(c, farm.power, **body)
            assert r.status_code == 201 and r.json()["status"] == "computed", r.text
            made[name] = r.json()["id"]
        # The group gets another wind speed: the reviewer's preview is computed from it,
        # the stored rows were not, and neither correction can be approved.
        await members(other)
        assert (await farm.preview(c, farm.power, **farm.body(56, 68))).status_code == 200
        await refused(made["curve"])
        await refused(made["precedence"])
        # A correction stored before the series was recorded has nothing to compare with.
        farm.env.sql(
            "UPDATE corrections SET params = params - 'wind_speed_series_id' WHERE id = :id",
            id=made["legacy"],
        )
        legacy = await c.post(f"/api/corrections/{made['legacy']}/approve")
        assert legacy.status_code == 200, legacy.text
        farm.env.sql("UPDATE corrections SET status = 'rejected' WHERE id = :id", id=made["legacy"])
        # No group at all.
        assert (await c.delete(f"/api/series-groups/{group}")).status_code == 204
        await refused(made["curve"])
        await refused(made["precedence"])
        # As it was when they were computed: the precedence is approved and fills the gap.
        group = await farm.group(c, "WT 1", farm.power, farm.wind)
        approved = await c.post(f"/api/corrections/{made['precedence']}/approve")
        assert approved.status_code == 200, approved.text
        layer = await farm.layer_latest(farm.power)
        assert {h: layer[h] for h in MISSING} == {h: (power(h), ESTIMATED) for h in MISSING}
        # A refusal that is not about the wind speed keeps its own code.
        stale = await c.post(f"/api/corrections/{made['curve']}/approve")
        assert (stale.status_code, stale.json()) == (409, {"detail": "stale"})
