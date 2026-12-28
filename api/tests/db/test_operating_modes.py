"""Operating modes (spec 090): the PATCH that defines them, the modes route, and that runs,
baselines and re-scoring honour them."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from admin_support import ALICE, MIA
from tabayyun import core
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID, SeriesBaseline
from tabayyun.routers import series as series_router
from tabayyun.services import baselines, rescoring
from tabayyun.services.timeconv import datetime_to_ns

T0 = datetime(2026, 3, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
MINUTE_NS = 60 * 10**9
DAY = 1440
N = 3 * DAY
# The pump stands still from 01:00 to 07:00 of the second day; a seal is changed on the third.
STOP = (DAY + 60, DAY + 420)
SERVICE = (2 * DAY + 600, 2 * DAY + 720)
# Three samples are missing on the first day (a gap a correction can fill).
GAP = (500, 503)
# The level steps up by 30 for half an hour on the first day, while the pump runs.
STEP = (900, 930)
IDLE = {"below": 0.5, "min_duration": "10m"}
MODE_AWARE = {c["id"] for c in core.check_catalogue() if c["mode_aware"]}


def at(index: int) -> datetime:
    return T0 + index * MINUTE


def ns(index: int) -> str:
    return str(datetime_to_ns(at(index)))


def stamp(index: int) -> str:
    return at(index).isoformat().replace("+00:00", "Z")


def _noise(i: int) -> float:
    """Deterministic noise in [-0.5, 0.5)."""
    return ((i * 2654435761) % 2**32) / 2**32 - 0.5  # Knuth's multiplicative hash


def pump_csv() -> bytes:
    """Three days at one minute around 50 bar, with the stop, the service, the gap and the step."""
    lines = ["ts,value"]
    for i in range(N):
        if GAP[0] <= i < GAP[1]:
            continue
        value = 50 + _noise(i)
        if STOP[0] <= i < STOP[1]:
            value = 0.2
        elif SERVICE[0] <= i < SERVICE[1]:
            value = 120.0
        elif STEP[0] <= i < STEP[1]:
            value += 30
        lines.append(f"{at(i).isoformat()},{value:.4f}")
    return ("\n".join(lines) + "\n").encode()


def maintenance(note: str | None = "seal change") -> dict:
    window = {"from": stamp(SERVICE[0]), "to": stamp(SERVICE[1])}
    return window if note is None else window | {"note": note}


class Lab:
    """Alice with a local cache and inline jobs, and the worker's calls for her series."""

    def __init__(self, admin_env, tmp_path) -> None:
        self.env, self.settings = admin_env, {"cache_url": str(tmp_path)}
        self.client = admin_env.client(ALICE, **self.settings)
        self.app = admin_env.apps[-1]
        self.factory = for_org(self.app.state.session_factory, DEFAULT_ORG_ID)
        self.sid = ""

    async def upload(self, name: str = "pump") -> dict:
        """A single-series run of the pump's file; the finished run."""
        r = await self.client.post(
            "/api/runs", files={"file": ("f.csv", pump_csv(), "text/csv")}, data={"series_id": name}
        )
        assert r.status_code == 202, r.text
        run = (await self.client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        return run

    async def patch(self, metadata: dict, status: int = 200) -> dict:
        r = await self.client.patch(f"/api/series/{self.sid}", json={"metadata": metadata})
        assert r.status_code == status, r.text
        return r.json()

    async def findings(self, run: dict) -> list[dict]:
        """The findings the run reported for the series."""
        r = await self.client.get(
            "/api/findings", params={"series_id": self.sid, "status": "all", "limit": 200}
        )
        assert r.status_code == 200 and r.json()["next_cursor"] is None, r.text
        return [f for f in r.json()["items"] if f["last_run_id"] == run["id"]]

    async def dataset(self) -> str:
        window = {"start": T0.isoformat(), "end": at(N).isoformat()}
        r = await self.client.post(
            "/api/datasets", json={"name": "D", "series_ids": [self.sid], "window": window}
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]

    async def run(self, dataset_id: str) -> dict:
        r = await self.client.post("/api/runs", json={"dataset_id": dataset_id})
        assert r.status_code == 202, r.text
        run = (await self.client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        return run

    async def modes(self, client=None, **params: str):
        return await (client or self.client).get(f"/api/series/{self.sid}/modes", params=params)

    def due(self) -> bool:
        """Whether the scheduler's next tick claims the series first."""
        return self.env.scalar("SELECT baseline_checked_at IS NULL FROM series WHERE id = :s", s=self.sid)

    def checked(self) -> None:
        self.env.sql("UPDATE series SET baseline_checked_at = now() WHERE id = :s", s=self.sid)


@pytest.fixture
async def lab(admin_env, tmp_path):
    lab = Lab(admin_env, tmp_path)
    async with lab.client:
        lab.sid = (await lab.upload())["series"][0]["id"]
        yield lab


def checks_of(findings: list[dict]) -> set[str]:
    return {f["check_id"] for f in findings}


@pytest.mark.parametrize(
    ("modes", "field", "message"),
    [
        ("idle", "metadata.operating_modes", "must be an object"),
        ({"standby": {}}, "metadata.operating_modes.standby", "unknown key"),
        ({"idle": {}}, "metadata.operating_modes.idle", "exactly one of below and above"),
        ({"idle": {"below": 1, "above": 2}}, "metadata.operating_modes.idle", "exactly one"),
        ({"idle": {"below": "low"}}, "metadata.operating_modes.idle.below", "finite number"),
        ({"idle": {"below": 1, "hold": 1}}, "metadata.operating_modes.idle.hold", "unknown key"),
        (
            {"idle": {"below": 1, "min_duration": "5s"}},
            "metadata.operating_modes.idle.min_duration",
            "from 30s to 30d",
        ),
        (
            {"maintenance": [maintenance(), {"from": "2026-03-03", "to": stamp(N)}]},
            "metadata.operating_modes.maintenance[1].from",
            "RFC 3339 instant with an offset",
        ),
        (
            {"maintenance": [{"from": stamp(10), "to": stamp(10)}]},
            "metadata.operating_modes.maintenance[0].to",
            "later than from",
        ),
        (
            {"maintenance": [maintenance("x" * 201)]},
            "metadata.operating_modes.maintenance[0].note",
            "at most 200 characters",
        ),
        (
            {"maintenance": [maintenance() | {"by": "Ali"}]},
            "metadata.operating_modes.maintenance[0].by",
            "unknown key",
        ),
    ],
)
async def test_patch_refuses_a_definition_that_is_not_valid(lab, modes, field, message):
    stored = await lab.patch({"tag": "P-1"})
    lab.checked()
    r = await lab.client.patch(f"/api/series/{lab.sid}", json={"metadata": {"operating_modes": modes}})
    assert r.status_code == 422, r.text
    [detail] = r.json()["detail"]
    assert detail["loc"] == ["body", field] and message in detail["msg"]
    # Nothing was stored and the baseline is not due.
    assert (await lab.client.get(f"/api/series/{lab.sid}")).json()["metadata"] == stored["metadata"]
    assert not lab.due()


async def test_the_metadata_limit_comes_before_the_limit_of_windows(lab):
    """A series' metadata holds 8 KiB: about 120 windows fit, fewer with notes. More are
    refused as metadata that is too large, before the limit of 200 windows is reached."""
    windows = [{"from": stamp(10 * i), "to": stamp(10 * i + 5)} for i in range(201)]
    await lab.patch({"operating_modes": {"maintenance": windows[:100]}})
    r = await lab.client.patch(
        f"/api/series/{lab.sid}", json={"metadata": {"operating_modes": {"maintenance": windows}}}
    )
    assert r.status_code == 422
    assert (
        r.json()["detail"][0]["loc"] == ["body", "metadata"] and "larger than" in r.json()["detail"][0]["msg"]
    )


async def test_patch_stores_the_definition_and_makes_the_baseline_due(lab):
    modes = {"idle": IDLE, "maintenance": [maintenance()]}
    lab.checked()
    stored = await lab.patch({"tag": "P-1", "operating_modes": modes})
    assert stored["metadata"] == {"tag": "P-1", "operating_modes": modes}
    assert lab.due()
    # The same definition again, another key beside it or another note: nothing to recompute.
    for metadata in (
        {"tag": "P-1", "operating_modes": modes},
        {"tag": "P-2", "operating_modes": modes},
        {"operating_modes": {"idle": IDLE | {"below": 0.50}, "maintenance": [maintenance("new seal")]}},
    ):
        lab.checked()
        await lab.patch(metadata)
        assert not lab.due(), metadata
    r = await lab.client.patch(f"/api/series/{lab.sid}", json={"unit": "bar"})
    assert r.status_code == 200 and not lab.due()
    # Another threshold, another duration, another window, no definition: each is a change.
    for metadata in (
        {"operating_modes": {"idle": IDLE | {"below": 0.4}, "maintenance": [maintenance()]}},
        {"operating_modes": {"idle": {"below": 0.4, "min_duration": "20m"}, "maintenance": [maintenance()]}},
        {"operating_modes": {"idle": {"below": 0.4, "min_duration": "20m"}}},
        {"operating_modes": {}},
    ):
        lab.checked()
        await lab.patch(metadata)
        assert lab.due(), metadata
    # An empty definition is none, and so is its removal: no change.
    lab.checked()
    await lab.patch({})
    assert not lab.due()
    # A change that is refused for another field leaves the baseline alone.
    r = await lab.client.patch(
        f"/api/series/{lab.sid}",
        json={"metadata": {"operating_modes": modes}, "physical_min": 5, "physical_max": 1},
    )
    assert r.status_code == 422 and not lab.due()


async def test_the_modes_of_a_window(lab, admin_env):
    none = {"running": 0.0, "idle": 0.0, "maintenance": 0.0}
    r = await lab.modes()
    assert (r.status_code, r.json()) == (
        200,
        {"defined": False, "window": None, "shares": none, "windows": [], "truncated": False},
    )
    await lab.patch({"operating_modes": {"idle": IDLE, "maintenance": [maintenance()]}})
    samples = N - (GAP[1] - GAP[0])
    idle, service = STOP[1] - STOP[0], SERVICE[1] - SERVICE[0]
    whole = (await lab.modes()).json()
    # The default window is the chart's: all the cache holds of this small series.
    chart = (await lab.client.get(f"/api/series/{lab.sid}/chart")).json()
    assert whole["window"] == chart["window"] and whole["window"]["from"] == ns(0)
    assert whole == {
        "defined": True,
        "window": chart["window"],
        "shares": {
            "running": pytest.approx((samples - idle - service) / samples),
            "idle": idle / samples,
            "maintenance": service / samples,
        },
        # The newest first.
        "windows": [
            {"mode": "maintenance", "from": ns(SERVICE[0]), "to": ns(SERVICE[1])},
            {"mode": "idle", "from": ns(STOP[0]), "to": ns(STOP[1])},
        ],
        "truncated": False,
    }
    # A window of the second night: the stop is cut to it, and idle is decided on its samples.
    night = (await lab.modes(**{"from": ns(STOP[0] + 60), "to": ns(STOP[1] + 60)})).json()
    assert night["window"] == {"from": ns(STOP[0] + 60), "to": ns(STOP[1] + 60)}
    assert night["shares"] == {"running": pytest.approx(60 / 360), "idle": 300 / 360, "maintenance": 0.0}
    assert night["windows"] == [{"mode": "idle", "from": ns(STOP[0] + 60), "to": ns(STOP[1])}]
    # RFC 3339 bounds, and a window the cache holds nothing of: the maintenance in it remains.
    later = (await lab.modes(**{"from": stamp(SERVICE[0] + 30), "to": stamp(SERVICE[0] + 40)})).json()
    assert later["shares"]["maintenance"] == 1.0
    assert later["windows"] == [
        {"mode": "maintenance", "from": ns(SERVICE[0] + 30), "to": ns(SERVICE[0] + 40)}
    ]
    await lab.patch(
        {"operating_modes": {"maintenance": [{"from": stamp(N + 60), "to": stamp(N + 120)}, maintenance()]}}
    )
    ahead = (await lab.modes(**{"from": stamp(N + 30), "to": stamp(N + 90)})).json()
    assert (ahead["defined"], ahead["shares"]) == (True, none)
    assert ahead["windows"] == [{"mode": "maintenance", "from": ns(N + 60), "to": ns(N + 90)}]

    # The window's errors are the chart's.
    for params, detail in (
        ({"from": ns(0)}, "give both from and to, or neither"),
        ({"from": ns(10), "to": ns(10)}, "to must be later than from"),
    ):
        r = await lab.modes(**params)
        assert (r.status_code, r.json()["detail"]) == (422, detail)
    assert (await lab.modes(**{"from": "soon", "to": ns(10)})).status_code == 422
    for missing in (uuid.uuid4(), "nope"):
        assert (await lab.client.get(f"/api/series/{missing}/modes")).status_code == 404
    # A viewer reads them; a window with more rows than a chart may read is refused.
    async with admin_env.client(MIA, **lab.settings) as mia:
        r = await lab.modes(mia)
        assert r.status_code == 200 and r.json()["defined"] is True
    async with admin_env.client(ALICE, chart_max_rows=100, **lab.settings) as small:
        r = await lab.modes(small)
        assert (r.status_code, r.json()["detail"]) == (422, "window_too_large")


async def test_more_windows_than_the_route_lists(lab, monkeypatch):
    """The route lists the newest windows up to its limit and says that there are more."""
    await lab.patch({"operating_modes": {"idle": IDLE, "maintenance": [maintenance()]}})
    monkeypatch.setattr(series_router, "MODE_WINDOWS_MAX", 1)
    found = (await lab.modes()).json()
    assert found["truncated"] is True
    assert found["windows"] == [{"mode": "maintenance", "from": ns(SERVICE[0]), "to": ns(SERVICE[1])}]
    monkeypatch.setattr(series_router, "MODE_WINDOWS_MAX", 2)
    found = (await lab.modes()).json()
    assert found["truncated"] is False and [w["mode"] for w in found["windows"]] == ["maintenance", "idle"]


async def test_a_series_without_data_has_its_maintenance_only(lab):
    source = await lab.client.post("/api/sources", json={"type": "synthetic", "name": "plant"})
    r = await lab.client.post(
        f"/api/sources/{source.json()['id']}/series", json=[{"external_id": "p1", "name": "p1"}]
    )
    assert r.status_code in (200, 201), r.text
    lab.sid = str(lab.env.scalar("SELECT id FROM series WHERE external_id = 'p1'"))
    await lab.patch({"operating_modes": {"idle": IDLE, "maintenance": [maintenance()]}})
    none = {"running": 0.0, "idle": 0.0, "maintenance": 0.0}
    assert (await lab.modes()).json() == {
        "defined": True,
        "window": None,
        "shares": none,
        "windows": [],
        "truncated": False,
    }
    asked = (await lab.modes(**{"from": ns(0), "to": ns(N)})).json()
    assert asked["shares"] == none
    assert asked["windows"] == [{"mode": "maintenance", "from": ns(SERVICE[0]), "to": ns(SERVICE[1])}]


async def test_runs_honour_the_modes(lab):
    """A dataset run and a single-series run with and without modes: the stop and the service
    are findings of the value checks without them, and of none of them with them."""
    dataset = await lab.dataset()
    plain_run = await lab.run(dataset)
    plain = await lab.findings(plain_run)
    stop = [f for f in plain if f["check_id"] == "tby.flatline" and f["evidence"]["value"] == 0.2]
    assert len(stop) == 1
    # The steps into and out of the stop and the service make large steps usual in this
    # window, so the step of the running level is not a finding yet.
    assert "tby.rate_of_change" not in checks_of(plain)
    assert all("mode" not in f["evidence"] for f in plain)
    r = await lab.client.get(f"/api/series/{lab.sid}/metrics", params={"limit": 1000})
    assert all(m["check_id"] != "tby.operating_modes" for m in r.json()["items"])

    await lab.patch({"operating_modes": {"idle": IDLE, "maintenance": [maintenance()]}})
    run = await lab.run(dataset)
    found = await lab.findings(run)
    assert found and all(f["evidence"]["mode"] in ("running", "idle", "maintenance") for f in found)
    # The stop and the service are gone. The step of the running level is found now: by its
    # rate, and by the days without it, whose distribution differs from a window that has it.
    in_modes = [f for f in found if f["check_id"] in MODE_AWARE]
    assert checks_of(in_modes) == {"tby.rate_of_change", "tby.distribution_drift"}, in_modes
    assert all(f["evidence"]["mode"] == "running" for f in in_modes)
    rate = sorted(f["window"]["start"] for f in in_modes if f["check_id"] == "tby.rate_of_change")
    assert rate == [datetime_to_ns(at(i)) for i in (STEP[0] - 1, STEP[1] - 1)]
    # The checks that are not mode-aware report what they reported, and say the mode too.
    others = checks_of(found) - MODE_AWARE
    assert others and others == checks_of(plain) - MODE_AWARE
    samples = N - (GAP[1] - GAP[0])
    r = await lab.client.get(f"/api/series/{lab.sid}/metrics", params={"limit": 1000})
    shares = {m["name"]: m["value"] for m in r.json()["items"] if m["check_id"] == "tby.operating_modes"}
    assert shares == {
        "idle_fraction": (STOP[1] - STOP[0]) / samples,
        "maintenance_fraction": (SERVICE[1] - SERVICE[0]) / samples,
    }

    # The single-series run reads the modes from the series as it is now.
    again = await lab.findings(await lab.upload())
    assert again and all("mode" in f["evidence"] for f in again)
    assert checks_of(f for f in again if f["check_id"] in MODE_AWARE) == checks_of(in_modes)

    # Without the definition the series is checked as before.
    await lab.patch({})
    back = await lab.findings(await lab.run(dataset))
    assert all("mode" not in f["evidence"] for f in back)
    assert checks_of(back) == checks_of(plain) and len(back) == len(plain)


async def test_the_baseline_holds_a_profile_per_mode_and_runs_use_the_running_one(lab):
    dataset = await lab.dataset()
    compute = lambda: baselines.compute_baseline(  # noqa: E731
        lab.factory, lab.app.state.run_cache, uuid.UUID(lab.sid), trigger="schedule", max_rows=5_000_000
    )
    # A baseline from before the modes: no profile of a mode.
    assert (await compute()).status == "stored"
    [first] = (await lab.client.get(f"/api/series/{lab.sid}/baselines")).json()["items"]
    assert first["profile"]["by_mode"] == {} and first["profile"]["modes"] is None

    lab.checked()
    await lab.patch({"operating_modes": {"idle": IDLE, "maintenance": [maintenance()]}})
    assert lab.due()
    assert await compute() == baselines.Outcome("stored", 2)
    current = (await lab.client.get(f"/api/series/{lab.sid}/baselines")).json()["items"][0]
    profile = current["profile"]
    assert sorted(profile["by_mode"]) == ["idle", "running"]
    running, idle = profile["by_mode"]["running"], profile["by_mode"]["idle"]
    # The whole profile is what it was; the running one knows neither the stop nor the service.
    assert (profile["min"], profile["max"]) == (0.2, 120.0)
    assert 49 < running["min"] and running["max"] < 81 and running["p001"] > 49
    assert (idle["min"], idle["max"], idle["n_finite"]) == (0.2, 0.2, STOP[1] - STOP[0])
    assert profile["modes"]["idle"] == {"below": 0.5, "above": None, "min_duration_ns": 10 * MINUTE_NS}
    # Nothing new: no new version.
    assert await compute() == baselines.Outcome("unchanged", 2)

    async def limit() -> tuple[str, float]:
        """Where the rate limit of the run's findings comes from, and the limit."""
        run = await lab.run(dataset)
        assert run["stats"]["baselines"] == {lab.sid: 2}
        rate = [f for f in await lab.findings(run) if f["check_id"] == "tby.rate_of_change"]
        [found] = {(f["evidence"]["limit_source"], f["evidence"]["limit"]) for f in rate}
        return found

    # The run judges the running samples against the baseline's running profile.
    assert await limit() == ("baseline", pytest.approx(3 * running["rate_p999"]))
    # The running profile alone decides: with a calmer one stored, the limit follows it.
    calm = running["rate_p999"] / 1000
    async with lab.factory() as session, session.begin():
        row = (await session.execute(select(SeriesBaseline).where(SeriesBaseline.version == 2))).scalar_one()
        changed = dict(
            row.profile, by_mode=dict(row.profile["by_mode"], running=dict(running, rate_p999=calm))
        )
        await session.execute(
            text("UPDATE series_baselines SET profile = CAST(:p AS jsonb) WHERE id = :id"),
            {"p": json.dumps(changed), "id": row.id},
        )
    assert await limit() == ("baseline", pytest.approx(3 * calm))

    # The modes are redefined: until the baseline is recomputed its running profile is of
    # another definition, and the run takes the running profile of its own window.
    await lab.patch({"operating_modes": {"idle": IDLE | {"min_duration": "20m"}}})
    assert lab.due()
    source, own = await limit()
    assert source == "self" and own > 100 * calm
    assert (await compute()).status == "stored"
    newest = (await lab.client.get(f"/api/series/{lab.sid}/baselines")).json()["items"][0]
    assert (newest["version"], newest["profile"]["modes"]["maintenance"]) == (3, [])
    assert newest["profile"]["modes"]["idle"]["min_duration_ns"] == 20 * MINUTE_NS


async def test_rescoring_honours_the_modes(lab):
    """The corrected layer and the raw one beside it are scored with the modes of the series
    as it is now (spec 090, behaviour 6)."""
    r = await lab.client.post(
        f"/api/series/{lab.sid}/corrections",
        json={
            "method": "impute.linear",
            "params": {"max_gap_ns": str(10 * MINUTE_NS)},
            "from": ns(GAP[0] - 5),
            "to": ns(GAP[1] + 5),
            "reason": "test",
        },
    )
    assert r.status_code == 201 and r.json()["status"] == "computed", r.text
    r = await lab.client.post(f"/api/corrections/{r.json()['id']}/approve")
    assert r.status_code == 200, r.text
    scores = "SELECT overall, n_findings, baseline FROM scores WHERE layer = 'corrected' ORDER BY computed_at"
    [without] = lab.env.sql(scores)

    await lab.patch({"operating_modes": {"idle": IDLE, "maintenance": [maintenance()]}})
    outcome = await rescoring.rescore(lab.factory, uuid.UUID(lab.sid), lab.app.state.run_cache, 5_000_000)
    assert outcome.status == "scored"
    [_, with_modes] = lab.env.sql(scores)
    # The stop and the service no longer count against either layer.
    assert with_modes.n_findings < without.n_findings
    assert with_modes.baseline["n_findings"] < without.baseline["n_findings"]
    assert with_modes.overall > without.overall
    assert with_modes.baseline["overall"] > without.baseline["overall"]
    # The correction still counts: the corrected layer has no gap, the raw one has.
    assert with_modes.n_findings < with_modes.baseline["n_findings"]
