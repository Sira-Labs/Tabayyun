"""Series and sources from uploads, metadata precedence and PATCH (spec 004)."""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from tabayyun.main import create_app
from tenancy import app_settings

HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def app(db_url, fresh_schema):
    """App on a fresh schema, executing jobs inline in the request's background task."""
    fresh_schema("auto")
    return create_app(app_settings(db_url, inline_jobs=True))


@pytest.fixture
async def client(app):
    """HTTP client whose requests complete their background tasks before returning."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        yield c
    await app.state.engine.dispose()


def sine_csv(hours: int = 72, *, epoch_seconds: bool = False) -> bytes:
    """Hourly sine between 40 and 60."""
    rows = ["ts,value"]
    for h in range(hours):
        ts = HOUR0 + timedelta(hours=h)
        stamp = str(int(ts.timestamp())) if epoch_seconds else ts.isoformat()
        rows.append(f"{stamp},{50 + 10 * math.sin(h / 24 * 2 * math.pi):.3f}")
    return ("\n".join(rows) + "\n").encode()


async def _upload(client, series_id: str = "demo", csv: bytes | None = None, **form: str) -> dict:
    """Post an upload and return the finished run."""
    r = await client.post(
        "/api/runs",
        files={"file": ("f.csv", csv or sine_csv(), "text/csv")},
        data={"series_id": series_id, **form},
    )
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded", run
    return run


async def _series_id(client, run: dict) -> str:
    """Id of the run's series."""
    return run["series"][0]["id"]


async def _physical_limit_max(client, series_id: str) -> float | None:
    """`limit_max` of the open physical-range finding of a series, if any."""
    r = await client.get("/api/findings", params={"series_id": series_id, "check_id": "tby.physical_range"})
    items = r.json()["items"]
    return items[0]["evidence"]["limit_max"] if items else None


async def test_upload_creates_source_and_series_once(client):
    """Two uploads of `demo` make one Uploads source and one series with two runs."""
    first = await _upload(client)
    second = await _upload(client)
    assert await _series_id(client, first) == await _series_id(client, second)
    sources = (await client.get("/api/sources")).json()["items"]
    assert [(s["type"], s["name"], s["n_series"]) for s in sources] == [("upload", "Uploads", 1)]
    [row] = (await client.get("/api/series")).json()["items"]
    assert (row["external_id"], row["name"], row["source_id"]) == ("demo", "demo", sources[0]["id"])
    detail = (await client.get(f"/api/series/{row['id']}")).json()
    assert detail["n_runs"] == 2


async def test_patch_partial_update(client):
    """PATCH changes only the fields it names; null clears a field; unknown ids are 404."""
    series_id = await _series_id(client, await _upload(client, unit="bar"))
    r = await client.patch(
        f"/api/series/{series_id}",
        json={"name": "Pump 1 pressure", "physical_min": 0, "physical_max": 100, "metadata": {"tag": "P1"}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["name"], body["unit"], body["physical_min"], body["physical_max"]) == (
        "Pump 1 pressure",
        "bar",
        0,
        100,
    )
    assert body["metadata"] == {"tag": "P1"}
    before = body["updated_at"]
    cleared = (await client.patch(f"/api/series/{series_id}", json={"physical_max": None})).json()
    assert (
        cleared["physical_max"] is None
        and cleared["physical_min"] == 0
        and cleared["name"] == "Pump 1 pressure"
    )
    assert cleared["updated_at"] >= before
    assert (await client.patch(f"/api/series/{uuid.uuid4()}", json={"unit": "bar"})).status_code == 404
    assert (await client.patch("/api/series/nope", json={"unit": "bar"})).status_code == 404


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"physical_min": 10, "physical_max": 5}, "physical_max"),
        ({"physical_max": -1}, "physical_max"),
        ({"operational_min": 5, "operational_max": 1}, "operational_max"),
        ({"operational_max": 150}, "operational_max"),
        ({"operational_min": -5}, "operational_min"),
        ({"resolution": 0}, "resolution"),
        ({"expected_interval_ns": -1}, "expected_interval_ns"),
        ({"kind": "weird"}, "kind"),
        ({"unit": "x" * 33}, "unit"),
        ({"metadata": {"blob": "x" * 9000}}, "metadata"),
        ({"bogus": 1}, "bogus"),
        ({"name": None}, "name"),
        ({"physical_min": "NaN"}, "physical_min"),
        # Spec 043: a location is both keys, as numbers on the globe.
        ({"metadata": {"latitude": 48.1}}, "metadata.longitude"),
        ({"metadata": {"longitude": 11.6}}, "metadata.latitude"),
        ({"metadata": {"latitude": "48.1", "longitude": 11.6}}, "metadata.latitude"),
        ({"metadata": {"latitude": 48.1, "longitude": None}}, "metadata.longitude"),
        ({"metadata": {"latitude": True, "longitude": 11.6}}, "metadata.latitude"),
        ({"metadata": {"latitude": 90.5, "longitude": 11.6}}, "metadata.latitude"),
        ({"metadata": {"latitude": 48.1, "longitude": -180.5}}, "metadata.longitude"),
        # An integer too large for a float is out of range like any other, not a server error.
        ({"metadata": {"latitude": 10**400, "longitude": 11.6}}, "metadata.latitude"),
        ({"metadata": {"latitude": 48.1, "longitude": -(10**400)}}, "metadata.longitude"),
        # Spec 043: the irradiance component is one of four words.
        ({"metadata": {"irradiance_component": "tilted"}}, "metadata.irradiance_component"),
        ({"metadata": {"irradiance_component": None}}, "metadata.irradiance_component"),
        ({"metadata": {"irradiance_component": ["ghi"]}}, "metadata.irradiance_component"),
        ({"metadata": {"irradiance_component": "GHI"}}, "metadata.irradiance_component"),
        # Spec 044: a capacity is a number above 0 that a float can hold.
        ({"metadata": {"ac_capacity": 0}}, "metadata.ac_capacity"),
        ({"metadata": {"ac_capacity": -5.5}}, "metadata.ac_capacity"),
        ({"metadata": {"ac_capacity": "100"}}, "metadata.ac_capacity"),
        ({"metadata": {"ac_capacity": None}}, "metadata.ac_capacity"),
        ({"metadata": {"ac_capacity": True}}, "metadata.ac_capacity"),
        ({"metadata": {"ac_capacity": [100]}}, "metadata.ac_capacity"),
        ({"metadata": {"ac_capacity": 10**400}}, "metadata.ac_capacity"),
        (
            {"metadata": {"latitude": 48.1, "longitude": 11.6, "ac_capacity": -(10**400)}},
            "metadata.ac_capacity",
        ),
    ],
)
async def test_patch_partial_update_and_validation(client, body, field):
    """Invalid values and combinations (checked on the merged metadata) are 422 naming the field."""
    series_id = await _series_id(client, await _upload(client))
    ok = await client.patch(f"/api/series/{series_id}", json={"physical_min": 0, "physical_max": 100})
    assert ok.status_code == 200
    r = await client.patch(f"/api/series/{series_id}", json=body)
    assert r.status_code == 422, r.text
    locs = [e["loc"] for e in r.json()["detail"]]
    assert any(field in loc for loc in locs), locs
    unchanged = (await client.get(f"/api/series/{series_id}")).json()
    assert (unchanged["physical_min"], unchanged["physical_max"]) == (0, 100)


def pv_csv(days: int = 12, *, late_hours: float = 2.0) -> bytes:
    """Half-hourly PV power on the Greenwich meridian: a half sine of 12 hours around noon UTC,
    stamped `late_hours` late."""
    rows = ["ts,value"]
    for i in range(days * 48):
        ts = HOUR0 + timedelta(minutes=30 * i)
        hours = (i % 48) / 2 - late_hours
        rows.append(f"{ts.isoformat()},{5 * max(0.0, math.sin((hours - 6) / 12 * math.pi)):.4f}")
    return ("\n".join(rows) + "\n").encode()


async def test_location_in_metadata_is_stored_and_reaches_the_core(client):
    """Spec 043: `latitude` and `longitude` of a series' `metadata` object are the site's
    location. Without them the PV checks are skipped by name; with them the next run finds that
    the plant's curve is two hours late against the sun."""

    def pv(run: dict) -> tuple[list[dict], list[dict]]:
        skipped = [s for s in run["stats"]["skipped_checks"] if s["check_id"].startswith("energy.pv.")]
        return skipped, [f for f in run["findings"] if f["check_id"].startswith("energy.pv.")]

    async def run_again() -> dict:
        run = await _upload(client, "plant", pv_csv(), unit="kW")
        r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
        return run | {"findings": [f for f in r.json()["items"] if f["last_run_id"] == run["id"]]}

    series_id = await _series_id(client, await _upload(client, "plant", pv_csv(), unit="kW"))
    skipped, findings = pv(await run_again())
    assert findings == []
    assert {"check_id": "energy.pv.time_shift", "missing": "latitude"} in skipped
    assert {"check_id": "energy.pv.irradiance_limits", "missing": "not an irradiance series"} in skipped

    site = {"latitude": 0.0, "longitude": 0, "tag": "PV-1"}
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": site})
    assert r.status_code == 200, r.text
    assert r.json()["metadata"] == site
    # A location that is refused leaves the stored one alone.
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": {"latitude": 95, "longitude": 0}})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "metadata.latitude"]
    assert "within -90..90" in r.json()["detail"][0]["msg"]
    assert (await client.get(f"/api/series/{series_id}")).json()["metadata"] == site

    skipped, findings = pv(await run_again())
    # (Clipping, spec 044, is for a plant that states its capacity; the clear-sky check wants
    # irradiance, and capacity shifts a capacity, spec 064.)
    assert [(s["check_id"], s["missing"]) for s in skipped] == [
        ("energy.pv.irradiance_limits", "not an irradiance series"),
        ("energy.pv.clipping", "ac_capacity"),
        ("energy.pv.clearsky", "not an irradiance series"),
        ("energy.pv.capacity_shift", "ac_capacity"),
    ]
    [shift] = findings
    assert shift["check_id"] == "energy.pv.time_shift"
    assert (shift["dimension"], shift["severity"]) == ("integrity", "critical")
    evidence = shift["evidence"]
    assert (evidence["latitude"], evidence["longitude"], evidence["pattern"]) == (0.0, 0.0, "time_zone")
    # Solar noon is a few minutes after 12:00 UTC in January (equation of time).
    assert abs(evidence["offset_minutes"] - 120) < 10 and evidence["days"] == 12
    assert "late against the sun" in shift["summary"] and "wrong time zone" in shift["summary"]
    # Without the keys the series has no location again.
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": {"tag": "PV-1"}})
    assert r.status_code == 200
    skipped, _ = pv(await run_again())
    assert {"check_id": "energy.pv.time_shift", "missing": "latitude"} in skipped


def clipped_pv_csv(days: int = 12, *, cut: float = 80.0) -> bytes:
    """Half-hourly PV power of a plant of 100 kW: a half sine of 12 hours around noon UTC, cut
    off at `cut` kW."""
    rows = ["ts,value"]
    for i in range(days * 48):
        ts = HOUR0 + timedelta(minutes=30 * i)
        dc = 100 * max(0.0, math.sin(((i % 48) / 2 - 6) / 12 * math.pi))
        rows.append(f"{ts.isoformat()},{min(dc, cut):.4f}")
    return ("\n".join(rows) + "\n").encode()


async def test_capacity_in_metadata_is_stored_and_reaches_the_core(client):
    """Spec 044: `ac_capacity` of a series' `metadata` object is the AC capacity of the plant.
    Without it the clipping check is skipped by name; with it the next run finds the level the
    inverters cut the power at."""

    def clipping(run: dict) -> tuple[list[dict], list[dict]]:
        skipped = [s for s in run["stats"]["skipped_checks"] if s["check_id"] == "energy.pv.clipping"]
        return skipped, [f for f in run["findings"] if f["check_id"] == "energy.pv.clipping"]

    async def run_again() -> dict:
        run = await _upload(client, "plant", clipped_pv_csv(), unit="kW")
        r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
        return run | {"findings": [f for f in r.json()["items"] if f["last_run_id"] == run["id"]]}

    series_id = await _series_id(client, await _upload(client, "plant", clipped_pv_csv(), unit="kW"))
    skipped, findings = clipping(await run_again())
    assert findings == []
    assert skipped == [{"check_id": "energy.pv.clipping", "missing": "ac_capacity"}]

    plant = {"ac_capacity": 100, "tag": "PV-1"}
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": plant})
    assert r.status_code == 200, r.text
    assert r.json()["metadata"] == plant
    # A capacity that is refused leaves the stored one alone.
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": {"ac_capacity": 0}})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "metadata.ac_capacity"]
    assert "must be a number above 0" in r.json()["detail"][0]["msg"]
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": {"ac_capacity": 10**400}})
    assert r.status_code == 422
    assert "too large for a float" in r.json()["detail"][0]["msg"]
    assert (await client.get(f"/api/series/{series_id}")).json()["metadata"] == plant

    skipped, findings = clipping(await run_again())
    assert skipped == []
    [found] = findings
    assert (found["dimension"], found["severity"]) == ("plausibility", "low")
    evidence = found["evidence"]
    assert evidence["level"] == pytest.approx(80.0) and evidence["level_share"] == pytest.approx(0.8)
    assert (evidence["ac_capacity"], evidence["days"]) == (100.0, 12)
    assert evidence["clipped_samples"] == evidence["unflagged_samples"] == 12 * 11
    assert "Power is cut off at 80 kW" in found["summary"] and "not flagged" in found["summary"]
    # Without the key the series is no plant's again.
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": {"tag": "PV-1"}})
    assert r.status_code == 200
    skipped, _ = clipping(await run_again())
    assert skipped == [{"check_id": "energy.pv.clipping", "missing": "ac_capacity"}]


def test_meta_for_core_reads_the_capacity_and_ignores_a_stored_one_that_is_not_valid():
    """Rows written before the key was validated may hold anything: such a capacity is none,
    and the clipping check is skipped rather than the run failed."""
    from tabayyun.services import series as series_service
    from tabayyun.services.series import MetadataError

    def capacity(metadata: object) -> float | None:
        return series_service.meta_for_core("s", {"metadata": metadata}).ac_capacity

    assert capacity({"ac_capacity": 100, "pi_web_api": {"x": 1}}) == 100.0
    assert capacity({"ac_capacity": 0.5}) == 0.5
    assert capacity({"ac_capacity": 10**300}) == 1e300
    for stored in (
        None,
        {},
        {"ac_capacity": 0},
        {"ac_capacity": -3},
        {"ac_capacity": "100"},
        {"ac_capacity": None},
        {"ac_capacity": True},
        {"ac_capacity": float("nan")},
        {"ac_capacity": float("inf")},
        {"ac_capacity": 10**400},
        {"ac_capacity": -(10**400)},
        ["ac_capacity"],
    ):
        assert capacity(stored) is None, stored
        if isinstance(stored, dict) and stored:
            with pytest.raises(MetadataError) as refused:
                series_service.validate_capacity(stored)
            assert refused.value.field == "metadata.ac_capacity"
    series_service.validate_capacity({"ac_capacity": 2.5})
    series_service.validate_capacity({"latitude": 1})
    # The capacity does not depend on the location, and the other way round.
    meta = series_service.meta_for_core(
        "s", {"metadata": {"ac_capacity": 80, "latitude": 95, "longitude": 0}}
    )
    assert (meta.ac_capacity, meta.latitude, meta.longitude) == (80.0, None, None)
    meta = series_service.meta_for_core("s", {"metadata": {"ac_capacity": -1, "latitude": 5, "longitude": 0}})
    assert (meta.ac_capacity, meta.latitude, meta.longitude) == (None, 5.0, 0.0)
    dumped = series_service.meta_for_core("s", {"metadata": {"ac_capacity": 80}}).model_dump(
        exclude_none=True
    )
    assert dumped["ac_capacity"] == 80.0 and "latitude" not in dumped


def quiet_pressure_csv() -> bytes:
    """A day of a pressure at one minute that varies, except for three hours without a change."""
    rows = ["ts,value"]
    for i in range(1440):
        value = 183.0 if 300 <= i < 480 else 180 + 0.7 * math.sin(1.7 * i) + 0.4 * math.sin(0.31 * i)
        rows.append(f"{(HOUR0 + timedelta(minutes=i)).isoformat()},{value:.4f}")
    return ("\n".join(rows) + "\n").encode()


async def test_pi_compression_in_metadata_reaches_the_core(client):
    """Spec 075: the point attributes the PI connector's metadata import stores say how the
    archive compressed the tag. With them a flat run within CompMax is said once, at low
    severity, as what the compression explains; the user's own `compression` key wins."""

    async def flatline() -> list[dict]:
        run = await _upload(client, "wellhead", quiet_pressure_csv(), unit="bar")
        r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
        mine = [f for f in r.json()["items"] if f["last_run_id"] == run["id"]]
        return [f for f in mine if f["check_id"] == "tby.flatline"]

    series_id = await _series_id(client, await _upload(client, "wellhead", quiet_pressure_csv(), unit="bar"))
    [stuck] = await flatline()
    assert (stuck["severity"], stuck["evidence"]["run_samples"]) == ("high", 180)
    assert "compression" not in stuck["evidence"]

    # As the metadata import of a `pi_web_api` source stores a point with PI's defaults.
    pi = {"excdev": 0.1, "excdevpercent": 0.05, "compdev": 0.2, "compdevpercent": 0.1, "compmax": 28800}
    imported = {"pi_web_api": {**pi, "compressing": 1, "description": "Wellhead pressure"}}
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": imported})
    assert r.status_code == 200, r.text
    [found] = await flatline()
    assert (found["dimension"], found["severity"]) == ("plausibility", "low")
    assert found["evidence"] == {
        "rule": "compressed",
        "explained_by_compression": True,
        "compression": {"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_ns": 28800 * 10**9},
        "compressed_runs": 1,
        "run_samples": 180,
        "longest_run_ns": 3 * 3600 * 10**9,
    }
    assert found["summary"].startswith("1 flat run (180 samples, the longest 3h) within CompMax")
    assert "CompDev 0.2, ExcDev 0.1, CompMax 8h" in found["summary"]

    # The user's key wins: a CompMax of two hours, and the run is stuck, longer than CompMax.
    own = {"compression": {"comp_dev": 0.2, "comp_max_s": 7200}}
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": imported | own})
    assert r.status_code == 200, r.text
    [stuck] = await flatline()
    assert (stuck["severity"], stuck["evidence"]["run_samples"]) == ("high", 180)
    assert stuck["evidence"]["compression"] == {"exc_dev": None, "comp_dev": 0.2, "comp_max_ns": 7200 * 10**9}
    assert "longer than CompMax (CompDev 0.2, CompMax 2h)" in stuck["summary"]

    # An empty object says the series is not compressed, whatever PI's attributes say; a value
    # the core would refuse is dropped and the run does not fail.
    for not_compressed in ({"compression": {}}, {"compression": {"comp_dev": -1, "comp_max_s": 0}}):
        r = await client.patch(f"/api/series/{series_id}", json={"metadata": imported | not_compressed})
        assert r.status_code == 200, r.text
        [stuck] = await flatline()
        assert stuck["severity"] == "high" and "compression" not in stuck["evidence"]


def test_meta_for_core_reads_the_location_and_ignores_a_stored_one_that_is_not_valid():
    """Rows written before the keys were validated may hold anything: such a location is none."""
    from tabayyun.services import series as series_service

    def location(metadata: object) -> tuple[float | None, float | None]:
        meta = series_service.meta_for_core("s", {"metadata": metadata})
        return meta.latitude, meta.longitude

    assert location({"latitude": 48.1, "longitude": 11.6, "pi_web_api": {"x": 1}}) == (48.1, 11.6)
    assert location({"latitude": -90, "longitude": 180}) == (-90.0, 180.0)
    assert location({"latitude": 0, "longitude": 0.0}) == (0.0, 0.0)
    for stored in (
        None,
        {},
        {"latitude": 48.1},
        {"latitude": "48.1", "longitude": 11.6},
        {"latitude": 91, "longitude": 0},
        {"latitude": 0, "longitude": float("nan")},
        {"latitude": True, "longitude": 1},
        {"latitude": 10**400, "longitude": 1},
        {"latitude": 1, "longitude": -(10**400)},
        ["latitude", "longitude"],
    ):
        assert location(stored) == (None, None), stored
    dumped = series_service.meta_for_core("s", {"metadata": {"latitude": 0, "longitude": 0}}).model_dump(
        exclude_none=True
    )
    assert (dumped["latitude"], dumped["longitude"]) == (0.0, 0.0)
    assert "irradiance_component" not in dumped

    def component(metadata: object) -> str | None:
        return series_service.meta_for_core("s", {"metadata": metadata}).irradiance_component

    assert [component({"irradiance_component": c}) for c in ("ghi", "dni", "dhi", "poa")] == [
        "ghi",
        "dni",
        "dhi",
        "poa",
    ]
    for stored in (None, {}, {"irradiance_component": "tilted"}, {"irradiance_component": 3}, ["poa"]):
        assert component(stored) is None, stored


async def test_irradiance_component_in_metadata_is_stored_and_reaches_the_core(client):
    """Spec 043: `irradiance_component` of a series' `metadata` object says which irradiance a
    W/m² series measures. An hour of 1200 W/m² in the morning passes as global
    irradiance and not as diffuse; irradiance in the plane of the array is not judged."""
    rows = ["ts,value"]
    for i in range(3 * 144):
        hours = (i % 144) / 6
        value = (
            1200.0
            if i // 144 == 1 and 9 <= hours < 10
            else 100 * max(0.0, math.sin((hours - 6) / 12 * math.pi))
        )
        rows.append(f"{(HOUR0 + timedelta(minutes=10 * i)).isoformat()},{value:.3f}")
    csv = ("\n".join(rows) + "\n").encode()

    async def run_again() -> tuple[list[dict], list[dict]]:
        run = await _upload(client, "site-dhi", csv, unit="W/m2")
        r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
        check = "energy.pv.irradiance_limits"
        findings = [f for f in r.json()["items"] if f["last_run_id"] == run["id"] and f["check_id"] == check]
        return findings, [s for s in run["stats"]["skipped_checks"] if s["check_id"] == check]

    series_id = await _series_id(client, await _upload(client, "site-dhi", csv, unit="W/m2"))
    site = {"latitude": 0.0, "longitude": 0.0}
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": site})
    assert r.status_code == 200, r.text
    assert await run_again() == ([], [])

    diffuse = {**site, "irradiance_component": "dhi"}
    r = await client.patch(f"/api/series/{series_id}", json={"metadata": diffuse})
    assert r.status_code == 200 and r.json()["metadata"] == diffuse, r.text
    [finding], skipped = await run_again()
    assert skipped == []
    evidence = finding["evidence"]
    assert (evidence["component"], evidence["rule"], evidence["samples"]) == ("dhi", "possible_max", 6)
    assert finding["summary"].startswith("DHI of 1200 W/m²")

    r = await client.patch(
        f"/api/series/{series_id}", json={"metadata": {**site, "irradiance_component": "poa"}}
    )
    assert r.status_code == 200, r.text
    assert await run_again() == (
        [],
        [{"check_id": "energy.pv.irradiance_limits", "missing": "plane-of-array irradiance is not judged"}],
    )
    # A word that is no component is refused, and the stored one stays.
    r = await client.patch(
        f"/api/series/{series_id}", json={"metadata": {**site, "irradiance_component": "x"}}
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "metadata.irradiance_component"]
    assert "ghi, dni, dhi, poa" in r.json()["detail"][0]["msg"]
    assert (await client.get(f"/api/series/{series_id}")).json()["metadata"]["irradiance_component"] == "poa"


async def test_stored_metadata_used_on_next_run(client):
    """A stored physical_max applies to the next upload that does not pass one."""
    series_id = await _series_id(client, await _upload(client))
    assert await _physical_limit_max(client, series_id) is None
    r = await client.patch(f"/api/series/{series_id}", json={"physical_max": 55})
    assert r.status_code == 200
    await _upload(client)
    assert await _physical_limit_max(client, series_id) == 55


async def test_form_overrides_and_persists(client):
    """A limit passed with the upload is used for that run and saved on the series."""
    series_id = await _series_id(client, await _upload(client))
    await client.patch(f"/api/series/{series_id}", json={"physical_min": 30, "physical_max": 55})
    await _upload(client, physical_max="58")
    assert await _physical_limit_max(client, series_id) == 58
    stored = (await client.get(f"/api/series/{series_id}")).json()
    assert (stored["physical_min"], stored["physical_max"]) == (30, 58)
    # A form limit that contradicts the stored series is refused before a run exists.
    r = await client.post(
        "/api/runs",
        files={"file": ("f.csv", sine_csv(), "text/csv")},
        data={"series_id": "demo", "physical_max": "20"},
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "physical_max"]


async def test_patch_during_a_run_fails_the_run_instead_of_saving_bad_limits(client, app, monkeypatch):
    """A PATCH that lands while the core runs is re-checked on the locked row: the run fails."""
    import asyncio

    from tabayyun.services import runs as runs_service

    series_id = await _series_id(client, await _upload(client))
    real_run_checks = runs_service.core.run_checks
    loop = asyncio.get_running_loop()

    def run_checks_while_patched(*args, **kwargs):
        report = real_run_checks(*args, **kwargs)

        async def patch() -> None:
            r = await client.patch(f"/api/series/{series_id}", json={"physical_min": 60})
            assert r.status_code == 200, r.text

        asyncio.run_coroutine_threadsafe(patch(), loop).result()
        return report

    monkeypatch.setattr(runs_service.core, "run_checks", run_checks_while_patched)
    r = await client.post(
        "/api/runs",
        files={"file": ("f.csv", sine_csv(), "text/csv")},
        data={"series_id": "demo", "physical_max": "58"},
    )
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "failed"
    assert run["error"].startswith("invalid series metadata: physical_max")
    stored = (await client.get(f"/api/series/{series_id}")).json()
    assert (stored["physical_min"], stored["physical_max"], stored["n_runs"]) == (60, None, 1)


async def test_series_summary_has_latest_score_and_open_findings(client):
    """Summary and detail carry the newest score, unresolved findings and the last run time."""
    first = await _upload(client, physical_max="55")
    second = await _upload(client, physical_max="55")
    series_id = await _series_id(client, second)
    findings = (await client.get("/api/findings", params={"series_id": series_id})).json()["items"]
    assert findings
    [row] = (await client.get("/api/series")).json()["items"]
    assert row["latest_score"]["overall"] == second["series"][0]["score"]
    assert row["open_findings"] == len(findings)
    assert row["last_run_at"] is not None
    await client.patch(f"/api/findings/{findings[0]['id']}", json={"status": "resolved", "reason": "fixed"})
    detail = (await client.get(f"/api/series/{series_id}")).json()
    assert detail["open_findings"] == len(findings) - 1
    assert detail["n_runs"] == 2 and first["id"] != second["id"]


async def test_series_search_and_pagination(client):
    """`q` matches name or external id case-insensitively; pages are stable and disjoint."""
    for external_id in ("pump-1", "pump-2", "valve-a", "meter_%"):
        await _upload(client, external_id, csv=sine_csv(30))
    valve = next(
        s for s in (await client.get("/api/series")).json()["items"] if s["external_id"] == "valve-a"
    )
    await client.patch(f"/api/series/{valve['id']}", json={"name": "Main PUMP valve"})
    hits = (await client.get("/api/series", params={"q": "pump"})).json()["items"]
    assert sorted(s["external_id"] for s in hits) == ["pump-1", "pump-2", "valve-a"]
    literal = (await client.get("/api/series", params={"q": "_%"})).json()["items"]
    assert [s["external_id"] for s in literal] == ["meter_%"]
    pages, cursor = [], None
    while True:
        params = {"limit": 1, **({"cursor": cursor} if cursor else {})}
        body = (await client.get("/api/series", params=params)).json()
        pages.extend(s["name"] for s in body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert pages == sorted(pages) and len(pages) == 4
    assert len((await client.get("/api/series", params={"kind": "measurement"})).json()["items"]) == 4
    assert (await client.get("/api/series", params={"kind": "other"})).status_code == 422
    assert (await client.get("/api/series", params={"cursor": "garbage"})).status_code == 422


async def test_epoch_seconds_upload_records_the_unit(client):
    """Epoch seconds give the same window as RFC 3339 text and the run records the unit."""
    text_run = await _upload(client, "a", csv=sine_csv())
    epoch_run = await _upload(client, "b", csv=sine_csv(epoch_seconds=True))
    assert epoch_run["window"] == text_run["window"]
    assert (text_run["stats"]["ts_unit"], epoch_run["stats"]["ts_unit"]) == ("text", "s")
    r = await client.post(
        "/api/runs",
        files={"file": ("f.csv", sine_csv(epoch_seconds=True), "text/csv")},
        data={"series_id": "c", "ts_unit": "ns"},
    )
    assert r.status_code == 422 and "1970" in r.json()["detail"]


async def test_unit_and_score_filters_and_units(client):
    """`unit` and `score_max` filter; `/units` counts units ignoring case (spec 024)."""
    runs = {name: await _upload(client, name, csv=sine_csv(30)) for name in ("flow-a", "flow-b", "level")}
    ids = {name: await _series_id(client, run) for name, run in runs.items()}
    await client.patch(f"/api/series/{ids['flow-a']}", json={"unit": "m3/h"})
    await client.patch(f"/api/series/{ids['flow-b']}", json={"unit": "M3/H"})
    await client.patch(f"/api/series/{ids['level']}", json={"unit": "m"})
    flows = (await client.get("/api/series", params={"unit": "m3/h"})).json()["items"]
    assert sorted(s["external_id"] for s in flows) == ["flow-a", "flow-b"]
    units = (await client.get("/api/series/units")).json()["items"]
    # Spellings that the filter treats as one unit are counted as one.
    assert [(u["unit"].lower(), u["n"]) for u in units] == [("m3/h", 2), ("m", 1)]
    scores = {
        s["external_id"]: s["latest_score"]["overall"]
        for s in (await client.get("/api/series")).json()["items"]
    }
    lowest = min(scores.values())
    below = (await client.get("/api/series", params={"score_max": lowest})).json()["items"]
    assert {s["external_id"] for s in below} == {k for k, v in scores.items() if v <= lowest}
    assert (await client.get("/api/series", params={"score_max": 101})).status_code == 422
    combined = (await client.get("/api/series", params={"score_max": 100, "unit": "m"})).json()["items"]
    assert [s["external_id"] for s in combined] == ["level"]
