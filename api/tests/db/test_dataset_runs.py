"""Dataset runs over cached uploads (spec 008), with the cache in a temporary directory."""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.main import create_app
from tabayyun.services import dataset_runs, execution
from tabayyun.services.timeconv import datetime_to_ns
from tenancy import app_settings

HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR_NS = 3600 * 10**9
WINDOW = {"start": HOUR0.isoformat(), "end": (HOUR0 + timedelta(hours=96)).isoformat()}


@pytest.fixture
def app(db_url, fresh_schema, tmp_path):
    """App on a fresh schema with inline jobs and a local cache."""
    fresh_schema("auto")
    return create_app(app_settings(db_url, inline_jobs=True, cache_url=str(tmp_path)))


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        yield c
    await app.state.engine.dispose()


def _csv(hours: int, *, offset_h: int = 0, phase: float = 0.0) -> bytes:
    rows = ["ts,value"]
    for h in range(hours):
        ts = HOUR0 + timedelta(hours=offset_h + h)
        rows.append(f"{ts.isoformat()},{50 + 10 * math.sin((h + phase) / 24 * 2 * math.pi):.3f}")
    return ("\n".join(rows) + "\n").encode()


async def _upload(client, name: str, csv: bytes) -> str:
    """Upload `csv` as series `name` (written to the cache) and return the series id."""
    r = await client.post("/api/runs", files={"file": ("f.csv", csv, "text/csv")}, data={"series_id": name})
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded" and run["stats"]["cache"]["written"], run
    return run["series"][0]["id"]


async def _run(client, dataset_id: str, **extra) -> dict:
    """Start a dataset run and return it once finished (inline jobs)."""
    r = await client.post("/api/runs", json={"dataset_id": dataset_id, **extra})
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "queued"
    return (await client.get(f"/api/runs/{r.json()['id']}")).json()


async def _group(client, name: str, kind: str, members: list[str]) -> str:
    body = {"name": name, "kind": kind, "members": [{"series_id": m} for m in members]}
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


@pytest.fixture
async def setup(client) -> dict[str, str]:
    """Four cached series in a dataset over four days, and three groups.

    a, b and c hold 72 h from HOUR0; d holds data only after the window; e is outside the
    dataset. g-ab can run, g-ad has a member without data, g-ae a member outside the dataset.
    """
    ids = {
        "a": await _upload(client, "pt-a", _csv(72)),
        "b": await _upload(client, "pt-b", _csv(72, phase=0.5)),
        "c": await _upload(client, "pt-c", _csv(72, phase=3)),
        "d": await _upload(client, "pt-d", _csv(24, offset_h=200)),
        "e": await _upload(client, "pt-e", _csv(72)),
    }
    ids["g-ab"] = await _group(client, "g-ab", "redundant", [ids["a"], ids["b"]])
    ids["g-ad"] = await _group(client, "g-ad", "related", [ids["a"], ids["d"]])
    ids["g-ae"] = await _group(client, "g-ae", "related", [ids["a"], ids["e"]])
    body = {"name": "PT", "series_ids": [ids[k] for k in "abcd"], "window": WINDOW}
    r = await client.post("/api/datasets", json=body)
    assert r.status_code == 201, r.text
    ids["dataset"] = r.json()["id"]
    return ids


async def test_dataset_run_over_cached_uploads(client, setup):
    ids = setup
    run = await _run(client, ids["dataset"], now=WINDOW["end"])
    assert run["status"] == "succeeded", run
    assert (run["trigger"], run["dataset_id"]) == ("manual", ids["dataset"])
    start, end = datetime_to_ns(HOUR0), datetime_to_ns(HOUR0 + timedelta(hours=96))
    assert run["window"] == {"start": start, "end": end}
    stats = run["stats"]
    assert stats["n_series"] == 3 and stats["n_samples"] == 3 * 72
    assert sorted(s["external_id"] for s in run["series"]) == ["pt-a", "pt-b", "pt-c"]
    assert stats["series_skipped"] == [
        {"series_id": ids["d"], "external_id": "pt-d", "reason": "no cached data"}
    ]
    # A write covers [first sample, last sample + 1 ns), stored to the microsecond: a, b and c
    # are covered up to just after hour 71, d not at all inside the window.
    gap = [[start + 71 * HOUR_NS + 1000, end]]
    assert stats["missing"] == {ids["a"]: gap, ids["b"]: gap, ids["c"]: gap, ids["d"]: [[start, end]]}
    assert stats["groups"] == [ids["g-ab"]]
    skipped = {g["group_id"]: (g["reason"], g["missing"]) for g in stats["groups_skipped"]}
    assert skipped == {
        ids["g-ad"]: ("members without data", [ids["d"]]),
        ids["g-ae"]: ("members not in dataset", [ids["e"]]),
    }
    # Completeness is judged against the dataset window: the last 24 h are missing.
    findings = (await client.get("/api/findings", params={"series_id": ids["a"], "status": "all"})).json()[
        "items"
    ]
    completeness = [
        f for f in findings if f["check_id"] == "tby.completeness" and f["last_run_id"] == run["id"]
    ]
    assert completeness, findings
    scores = (await client.get(f"/api/series/{ids['a']}/scores", params={"run_id": run["id"]})).json()[
        "items"
    ]
    assert len(scores) == 1 and scores[0]["overall"] < 100
    assert stats["n_findings"] == stats["n_findings_new"] + stats["n_findings_merged"] > 0


async def test_dataset_run_with_a_metering_group_gives_a_reconciliation_finding(client):
    """Spec 042: hourly kWh (stamped at the hour's end) and a register read once a day, as a
    metering group. The intervals of the second day are 10 % low: that reading period does not
    reconcile, the others do, and the finding is on the interval series."""
    kwh = [2 + h % 5 for h in range(96)]

    def stamp(hours: int) -> str:
        return (HOUR0 + timedelta(hours=hours)).isoformat()

    reads = [f"{stamp(24 * d)},{5000 + sum(kwh[: 24 * d])}" for d in range(5)]
    low = [v * 0.9 if 24 <= h < 48 else v for h, v in enumerate(kwh)]
    intervals = [f"{stamp(h + 1)},{v}" for h, v in enumerate(low)]
    interval = await _upload(client, "m7-kwh", ("\n".join(["ts,value", *intervals]) + "\n").encode())
    register = await _upload(client, "m7-register", ("\n".join(["ts,value", *reads]) + "\n").encode())
    body = {
        "name": "Meter 7",
        "kind": "metering",
        "members": [
            {"series_id": interval, "role": "interval"},
            {"series_id": register, "role": "register"},
        ],
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert (await client.get(f"/api/series-groups/{group['id']}")).json() == group
    window = {"start": stamp(0), "end": stamp(97)}
    r = await client.post(
        "/api/datasets", json={"name": "Meters", "series_ids": [interval, register], "window": window}
    )
    assert r.status_code == 201, r.text
    run = await _run(client, r.json()["id"], now=window["end"])
    assert run["status"] == "succeeded", run
    assert run["stats"]["groups"] == [group["id"]] and run["stats"]["groups_skipped"] == []

    async def findings(series_id: str) -> list[dict]:
        r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
        return [
            f
            for f in r.json()["items"]
            if f["last_run_id"] == run["id"] and f["check_id"].startswith("energy.metering.")
        ]

    [finding] = await findings(interval)
    assert finding["check_id"] == "energy.metering.register_reconciliation"
    assert (finding["dimension"], finding["severity"]) == ("consistency", "high")
    day = 24 * HOUR_NS
    start = datetime_to_ns(HOUR0)
    assert finding["window"] == {"start": start + day, "end": start + 2 * day}
    evidence = finding["evidence"]
    assert (evidence["group_id"], evidence["group_name"]) == (group["id"], "Meter 7")
    assert evidence["members"] == [interval, register]
    [period] = evidence["periods"]
    advance = sum(kwh[24:48])
    assert (period["advance"], period["tolerance"]) == (advance, 2.0)
    assert period["interval_sum"] == pytest.approx(0.9 * advance)
    assert evidence["skipped_periods"] == {"incomplete_intervals": 0, "backwards": 0}
    assert "does not reconcile with its register" in finding["summary"]
    assert await findings(register) == []
    # Neither series says it is energy (no unit): check 26 reports why it did not run.
    skipped = [s for s in run["stats"]["skipped_checks"] if s["check_id"].startswith("energy.metering.")]
    assert sorted(s["series_id"] for s in skipped) == sorted([interval, register])
    assert {s["missing"] for s in skipped} == {"not a metering series"}


async def test_dataset_run_with_an_irradiance_group_and_a_location(client):
    """Spec 043: ten-minute GHI and DHI of a site near the equator on the Greenwich meridian,
    as an irradiance group. The location is in the GHI series' metadata. GHI reads 3000 W/m²
    for half an hour of the second day, and DHI twice GHI for the two hours before that: the
    limits finding and the consistency finding are both on the GHI series."""

    def stamp(steps: int) -> str:
        return (HOUR0 + timedelta(minutes=10 * steps)).isoformat()

    # A half sine from 06:00 to 18:00 UTC, 800 W/m² at noon; a third of it diffuse.
    ghi = [800 * max(0.0, math.sin(((i % 144) / 6 - 6) / 12 * math.pi)) for i in range(3 * 144)]
    dhi = [v / 3 for v in ghi]
    at = 144 + 48  # 08:00 of the second day
    dhi[at : at + 12] = [2 * v for v in ghi[at : at + 12]]
    ghi[at + 12 : at + 15] = [3000.0] * 3

    async def upload(name: str, values: list[float]) -> str:
        rows = ["ts,value", *(f"{stamp(i)},{v:.3f}" for i, v in enumerate(values))]
        r = await client.post(
            "/api/runs",
            files={"file": ("f.csv", ("\n".join(rows) + "\n").encode(), "text/csv")},
            data={"series_id": name, "unit": "W/m2"},
        )
        assert r.status_code == 202, r.text
        run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded" and run["stats"]["cache"]["written"], run
        return run["series"][0]["id"]

    ghi_id, dhi_id = await upload("s3-ghi", ghi), await upload("s3-dhi", dhi)
    site = {"latitude": -1.3, "longitude": 0.0}
    r = await client.patch(f"/api/series/{ghi_id}", json={"metadata": site})
    assert r.status_code == 200 and r.json()["metadata"] == site, r.text
    body = {
        "name": "Site 3",
        "kind": "irradiance",
        "members": [{"series_id": ghi_id, "role": "ghi"}, {"series_id": dhi_id, "role": "dhi"}],
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert (await client.get(f"/api/series-groups/{group['id']}")).json() == group
    window = {"start": stamp(0), "end": stamp(3 * 144)}
    r = await client.post(
        "/api/datasets", json={"name": "Site", "series_ids": [ghi_id, dhi_id], "window": window}
    )
    assert r.status_code == 201, r.text
    run = await _run(client, r.json()["id"], now=window["end"])
    assert run["status"] == "succeeded", run
    assert run["stats"]["groups"] == [group["id"]] and run["stats"]["groups_skipped"] == []

    async def findings(series_id: str) -> list[dict]:
        r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
        found = [
            f
            for f in r.json()["items"]
            if f["last_run_id"] == run["id"] and f["check_id"].startswith("energy.pv.")
        ]
        return sorted(found, key=lambda f: f["check_id"], reverse=True)

    ghi_findings = await findings(ghi_id)
    assert len(ghi_findings) == 3, [f["check_id"] for f in ghi_findings]
    by_check = {f["check_id"]: f for f in ghi_findings}
    # Spec 064: the hour of 3000 W/m² is above the clear-sky model as well.
    assert set(by_check) == {
        "energy.pv.irradiance_limits",
        "energy.pv.irradiance_consistency",
        "energy.pv.clearsky",
    }
    limits = by_check["energy.pv.irradiance_limits"]
    consistency = by_check["energy.pv.irradiance_consistency"]
    clearsky = by_check["energy.pv.clearsky"]
    start = datetime_to_ns(HOUR0)
    ten = 600 * 10**9
    assert limits["check_id"] == "energy.pv.irradiance_limits"
    assert (limits["dimension"], limits["severity"]) == ("validity", "high")
    assert limits["window"] == {"start": start + (at + 12) * ten, "end": start + (at + 15) * ten}
    evidence = limits["evidence"]
    assert (evidence["rule"], evidence["component"], evidence["samples"]) == ("possible_max", "ghi", 3)
    # The location of the series' metadata reached the core.
    assert (evidence["latitude"], evidence["longitude"], evidence["worst_value"]) == (-1.3, 0.0, 3000.0)
    # Check 31: three samples of the 3000 W/m² hour are the first clear-sky exceedance.
    assert (clearsky["dimension"], clearsky["severity"]) == ("validity", "high")
    assert clearsky["window"] == {"start": start + (at + 12) * ten, "end": start + (at + 15) * ten}
    evidence = clearsky["evidence"]
    assert (evidence["rule"], evidence["samples"], evidence["limit"]) == ("clearsky_exceedance", 3, 1.1)
    assert evidence["worst_value"] == 3000.0 and evidence["worst_ratio"] > 2.0
    assert (evidence["latitude"], evidence["longitude"]) == (-1.3, 0.0)
    assert "times the clear-sky GHI" in clearsky["summary"]
    assert consistency["check_id"] == "energy.pv.irradiance_consistency"
    assert (consistency["dimension"], consistency["severity"]) == ("consistency", "medium")
    assert consistency["window"] == {"start": start + at * ten, "end": start + (at + 12) * ten}
    evidence = consistency["evidence"]
    assert (evidence["group_id"], evidence["group_name"]) == (group["id"], "Site 3")
    assert evidence["members"] == [ghi_id, dhi_id]
    assert (evidence["rule"], evidence["samples"], evidence["limit"]) == ("diffuse_ratio", 12, 1.05)
    assert evidence["worst_ratio"] == pytest.approx(2.0, abs=1e-3)
    assert "times the global irradiance" in consistency["summary"]
    assert await findings(dhi_id) == []
    # The diffuse series has no location of its own (its component is not in the metadata, so
    # the clear-sky check reads it as GHI and misses the location). Neither series is a power
    # series: clipping (spec 044) and capacity shifts (spec 064) are not for them.
    skipped = [s for s in run["stats"]["skipped_checks"] if s["check_id"].startswith("energy.pv.")]
    assert sorted((s["series_id"], s["check_id"], s["missing"]) for s in skipped) == sorted(
        [
            (dhi_id, "energy.pv.irradiance_limits", "latitude"),
            (dhi_id, "energy.pv.time_shift", "latitude"),
            (dhi_id, "energy.pv.clipping", "not a power series"),
            (dhi_id, "energy.pv.clearsky", "latitude"),
            (dhi_id, "energy.pv.capacity_shift", "not a power series"),
            (ghi_id, "energy.pv.clipping", "not a power series"),
            (ghi_id, "energy.pv.capacity_shift", "not a power series"),
        ]
    )


async def test_dataset_run_with_a_turbine_group(client):
    """Spec 044: eight days of ten-minute power and wind speed of a turbine on a cubic power
    curve, as a turbine group whose params give the rated power. For an hour of the second day
    the turbine gives no power at 8 m/s: one finding on the power series."""

    def stamp(steps: int) -> str:
        return (HOUR0 + timedelta(minutes=10 * steps)).isoformat()

    n = 8 * 144
    wind = [8.5 + 5.5 * math.sin(math.tau * i / 97) for i in range(n)]
    at = 144 + 12  # 02:00 of the second day
    wind[at : at + 6] = [8.0] * 6
    power = [2000 * min(max((w - 3) / 9, 0.0), 1.0) ** 3 for w in wind]
    power[at : at + 6] = [0.0] * 6

    async def upload(name: str, values: list[float], unit: str) -> str:
        rows = ["ts,value", *(f"{stamp(i)},{v:.3f}" for i, v in enumerate(values))]
        r = await client.post(
            "/api/runs",
            files={"file": ("f.csv", ("\n".join(rows) + "\n").encode(), "text/csv")},
            data={"series_id": name, "unit": unit},
        )
        assert r.status_code == 202, r.text
        run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded" and run["stats"]["cache"]["written"], run
        return run["series"][0]["id"]

    power_id, wind_id = await upload("wt1-power", power, "kW"), await upload("wt1-wind", wind, "m/s")
    body = {
        "name": "WT 1",
        "kind": "turbine",
        "members": [{"series_id": power_id, "role": "power"}, {"series_id": wind_id, "role": "wind_speed"}],
        "params": {"rated_power": 2050},
    }
    r = await client.post("/api/series-groups", json=body)
    assert r.status_code == 201, r.text
    group = r.json()
    assert (await client.get(f"/api/series-groups/{group['id']}")).json() == group
    window = {"start": stamp(0), "end": stamp(n)}
    r = await client.post(
        "/api/datasets", json={"name": "Turbine", "series_ids": [power_id, wind_id], "window": window}
    )
    assert r.status_code == 201, r.text
    run = await _run(client, r.json()["id"], now=window["end"])
    assert run["status"] == "succeeded", run
    assert run["stats"]["groups"] == [group["id"]] and run["stats"]["groups_skipped"] == []

    async def findings(series_id: str) -> list[dict]:
        r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
        return [
            f
            for f in r.json()["items"]
            if f["last_run_id"] == run["id"]
            and f["check_id"].startswith(("energy.wind.", "energy.pv.clipping"))
        ]

    [stopped] = await findings(power_id)
    start = datetime_to_ns(HOUR0)
    ten = 600 * 10**9
    assert stopped["check_id"] == "energy.wind.power_curve_outlier"
    assert (stopped["dimension"], stopped["severity"]) == ("plausibility", "medium")
    assert stopped["window"] == {"start": start + at * ten, "end": start + (at + 6) * ten}
    evidence = stopped["evidence"]
    assert (evidence["group_id"], evidence["group_name"]) == (group["id"], "WT 1")
    assert evidence["members"] == [power_id, wind_id]
    assert (evidence["rule"], evidence["samples"], evidence["unflagged_samples"]) == ("stopped", 6, 6)
    # The group's params reached the core: the rated power is the group's, not the data's 2000.
    assert (evidence["rated_power"], evidence["cut_in"], evidence["cut_out"]) == (2050, 3.0, 25.0)
    assert evidence["wind_speed_mean"] == pytest.approx(8.0)
    assert "gives no power for 1h" in stopped["summary"] and "not flagged" in stopped["summary"]
    assert await findings(wind_id) == []
    # Neither series is a PV plant's: the clipping check says why it did not run on each.
    skipped = [s for s in run["stats"]["skipped_checks"] if s["check_id"] == "energy.pv.clipping"]
    assert sorted((s["series_id"], s["missing"]) for s in skipped) == sorted(
        [(power_id, "ac_capacity"), (wind_id, "not a power series")]
    )
    # Wind speed in km/h: the check is skipped for the group with the member's name and unit.
    r = await client.patch(f"/api/series/{wind_id}", json={"unit": "km/h"})
    assert r.status_code == 200, r.text
    run = await _run(client, run["dataset_id"], now=window["end"])
    assert run["status"] == "succeeded", run
    assert await findings(power_id) == []
    reasons = [
        s["missing"] for s in run["stats"]["skipped_checks"] if s["check_id"].startswith("energy.wind.")
    ]
    # The power-curve check names the unit; the icing check (spec 065) has no temperature,
    # the event-log check (spec 072) has no event log, and the wind-speed limits (spec 065)
    # are skipped on the power series and on the wind series whose unit the patch just changed.
    assert sorted(reasons) == [
        "no event log in the group",
        "no temperature series in the group",
        "not a wind-speed series",
        "not a wind-speed series",
        "wt1-wind is in km/h, not m/s",
    ]


async def test_a_window_past_the_core_range_reaches_its_last_instant(client):
    """A fixed window ending in 2300 runs over the core's end of time (issue #42).

    The series' last sample is `i64::MAX`, the latest instant the core holds; the window is
    clamped to the core's range, so the run reads that sample and reports no gap after it.
    """
    last = "2262-04-11T23:47:16.854775807Z"  # i64::MAX ns
    csv = f"ts,value\n2262-04-11T23:47:16.854775806Z,1.0\n{last},2.0\n".encode()
    series = await _upload(client, "pt-end", csv)
    window = {"start": "2262-04-11T00:00:00Z", "end": "2300-01-01T00:00:00Z"}
    r = await client.post("/api/datasets", json={"name": "End", "series_ids": [series], "window": window})
    assert r.status_code == 201, r.text
    run = await _run(client, r.json()["id"], now=window["end"])
    assert run["status"] == "succeeded", run
    start = datetime_to_ns(datetime(2262, 4, 11, tzinfo=UTC))
    assert run["window"] == {"start": start, "end": 2**63 - 1}
    assert run["stats"]["n_samples"] == 2
    first = (2**63 - 2) // 1000 * 1000  # the first sample, stored to the microsecond
    assert run["stats"]["missing"] == {series: [[start, first]]}


async def test_rerun_merges_instead_of_doubling(client, setup):
    first = await _run(client, setup["dataset"], now=WINDOW["end"])
    second = await _run(client, setup["dataset"], now=WINDOW["end"])
    assert second["status"] == "succeeded"
    assert second["stats"]["n_findings_new"] == 0
    assert (
        second["stats"]["n_findings_merged"] == second["stats"]["n_findings"] == first["stats"]["n_findings"]
    )
    for key in "abc":
        items = (await client.get("/api/findings", params={"series_id": setup[key], "status": "all"})).json()[
            "items"
        ]
        from_datasets = [f for f in items if f["last_run_id"] == second["id"]]
        assert from_datasets and all(f["first_run_id"] != second["id"] for f in from_datasets)


async def test_relative_window_and_deleted_dataset(client, setup):
    body = {"name": "last", "series_ids": [setup["a"]], "window": {"last": "48h"}}
    dataset = (await client.post("/api/datasets", json=body)).json()
    now = HOUR0 + timedelta(hours=60)
    run = await _run(client, dataset["id"], now=str(datetime_to_ns(now)))
    assert run["status"] == "succeeded", run
    assert run["window"] == {"start": datetime_to_ns(now - timedelta(hours=48)), "end": datetime_to_ns(now)}
    assert run["stats"]["n_samples"] == 48 and run["stats"]["missing"] == {}
    assert run["now_ns"] == datetime_to_ns(now)
    # Deleting the dataset keeps the run, with its dataset cleared.
    assert (await client.delete(f"/api/datasets/{dataset['id']}")).status_code == 204
    kept = (await client.get(f"/api/runs/{run['id']}")).json()
    assert kept["status"] == "succeeded" and kept["dataset_id"] is None


async def test_dataset_without_cached_data_fails(client, setup):
    body = {"name": "empty", "series_ids": [setup["d"]], "window": WINDOW}
    dataset = (await client.post("/api/datasets", json=body)).json()
    run = await _run(client, dataset["id"])
    assert (run["status"], run["error"]) == ("failed", "no cached data in window")


async def test_request_errors(client, setup):
    r = await client.post("/api/runs", json={"dataset_id": str(uuid.uuid4())})
    assert r.status_code == 404
    assert (await client.post("/api/runs", json={"dataset": setup["dataset"]})).status_code == 422
    assert (await client.post("/api/runs", json={"dataset_id": "nope"})).status_code == 422
    r = await client.post("/api/runs", json={"dataset_id": setup["dataset"], "now": "someday"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "now"]
    # A relative window resolved at a `now` far past 2262 lies wholly outside the core's range.
    body = {"name": "future", "series_ids": [setup["a"]], "window": {"last": "48h"}}
    future = (await client.post("/api/datasets", json=body)).json()["id"]
    r = await client.post("/api/runs", json={"dataset_id": future, "now": "2300-01-01T00:00:00Z"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "now"]
    assert "outside the supported range" in r.json()["detail"][0]["msg"]
    r = await client.post("/api/runs", json={"dataset_id": future, "now": "0001-01-01T00:00:00Z"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "now"]
    r = await client.post("/api/runs", content=b"{", headers={"content-type": "application/json"})
    assert r.status_code == 422
    r = await client.post("/api/runs", data={"series_id": "x"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "file"]


async def test_worker_dispatches_dataset_runs(db_url, fresh_schema, tmp_path):
    """Queued (not inline) dataset runs are executed by the job through `execution.execute`."""
    fresh_schema("auto")
    inline = create_app(app_settings(db_url, inline_jobs=True, cache_url=str(tmp_path)))
    async with AsyncClient(
        transport=ASGITransport(app=inline), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        series_id = await _upload(c, "pt-w", _csv(24))
        body = {"name": "W", "series_ids": [series_id], "window": {"last": "24h"}}
        dataset_id = (await c.post("/api/datasets", json=body)).json()["id"]
    await inline.state.engine.dispose()
    queued = create_app(app_settings(db_url, inline_jobs=False, cache_url=str(tmp_path)))
    async with AsyncClient(
        transport=ASGITransport(app=queued), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        now = (HOUR0 + timedelta(hours=24)).isoformat()
        r = await c.post("/api/runs", json={"dataset_id": dataset_id, "now": now})
        run_id = uuid.UUID(r.json()["id"])
        assert (await c.get(f"/api/runs/{run_id}")).json()["status"] == "queued"
        factory = for_org(queued.state.session_factory, DEFAULT_ORG_ID)
        await execution.execute(factory, run_id, queued.state.run_cache)
        run = (await c.get(f"/api/runs/{run_id}")).json()
    await queued.state.engine.dispose()
    assert run["status"] == "succeeded", run
    assert run["stats"]["n_samples"] == 24 and run["trigger"] == "manual"


async def test_planning_error_fails_the_run(client, setup, monkeypatch):
    """An unexpected error while planning fails the run instead of leaving it queued."""

    async def broken(session, run):
        raise RuntimeError("boom")

    monkeypatch.setattr(dataset_runs, "_plan", broken)
    run = await _run(client, setup["dataset"])
    assert (run["status"], run["error"]) == ("failed", "plan error: boom")
