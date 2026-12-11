"""Plugin checks end to end (spec 046): the catalogue, `GET /api/plugins`, suite validation,
the queue a run is put on, a run with the example plugin and its score, a failing plugin
beside a working one, a plugin that was removed, and re-scoring without plugin checks."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from admin_support import ALICE
from plugin_support import write_plugin
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.plugins import sandbox
from tabayyun.services import suites as suites_service

EXAMPLES = Path(__file__).resolve().parents[3] / "deploy" / "examples" / "plugins"
ROUND = "plugin.example.round_numbers"
HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
HOURS = 6
HOUR_NS = 3_600_000_000_000
WINDOW = {"start": HOUR0.isoformat(), "end": (HOUR0 + timedelta(hours=HOURS)).isoformat()}
# Minutes of hour 2 that are missing: something for completeness and for a correction.
GAP = range(130, 150)
# Weights of the scorer's dimensions (`tabayyun_core::score`): validity 1.5, the six others 1.
WEIGHT_SUM = 7.5

needs_sandbox = pytest.mark.skipif(
    not sandbox.probe().complete, reason=f"no complete sandbox here: {sandbox.probe().errors}"
)


def _csv(whole: bool = True) -> bytes:
    """Six hours of minute values, whole numbers unless told otherwise, with a 20-minute gap."""
    rows = ["ts,value"]
    for minute in range(HOURS * 60):
        if minute in GAP:
            continue
        value = 50 + minute % 5 if whole else 50.25 + minute % 5
        rows.append(f"{(HOUR0 + timedelta(minutes=minute)).isoformat()},{value}")
    return ("\n".join(rows) + "\n").encode()


async def _series(client, name: str, whole: bool = True) -> str:
    r = await client.post(
        "/api/runs", files={"file": ("f.csv", _csv(whole), "text/csv")}, data={"series_id": name}
    )
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded", run
    return run["series"][0]["id"]


async def _dataset(client, series_ids: list[str], name: str = "Feeders") -> str:
    r = await client.post("/api/datasets", json={"name": name, "series_ids": series_ids, "window": WINDOW})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _suite(client, dataset_id: str, checks: list[dict], name: str = "hourly") -> dict:
    r = await client.post("/api/suites", json={"name": name, "dataset_id": dataset_id, "checks": checks})
    assert r.status_code == 201, r.text
    return r.json()


async def _run(client, suite_id: str) -> dict:
    r = await client.post(f"/api/suites/{suite_id}/runs")
    assert r.status_code == 202, r.text
    return (await client.get(f"/api/runs/{r.json()['id']}")).json()


async def _findings(client, series_id: str, run_id: str) -> list[dict]:
    r = await client.get("/api/findings", params={"series_id": series_id, "status": "all"})
    return [f for f in r.json()["items"] if f["last_run_id"] == run_id]


async def _score(client, series_id: str, run_id: str) -> dict:
    r = await client.get(f"/api/series/{series_id}/scores", params={"run_id": run_id})
    [score] = [s for s in r.json()["items"] if s["layer"] == "raw"]
    return score


async def test_catalogue_lists_plugin_checks_only_with_the_directory(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as plain:
        catalogue = (await plain.get("/api/checks/catalogue")).json()
        assert len(catalogue) == 32 and {c["origin"] for c in catalogue} == {"builtin"}
        assert all(not c["id"].startswith("plugin.") for c in catalogue)
        assert (await plain.get("/api/plugins")).json() == {
            "dir_configured": False,
            "sandbox": sandbox.probe().to_json("required"),
            "plugins": [],
            "errors": [],
        }

    async with admin_env.client(ALICE, cache_url=str(tmp_path), plugin_dir=str(EXAMPLES)) as client:
        catalogue = (await client.get("/api/checks/catalogue")).json()
        assert len(catalogue) == 33 and [c["origin"] for c in catalogue[:32]] == ["builtin"] * 32
        assert catalogue[32] == {
            "id": ROUND,
            "scope": "series",
            "defaults": {"step": 1.0, "max_share": 0.8, "severity": "medium"},
            "auto": {},
            "origin": "plugin",
            "dimension": "plausibility",
            "summary": "Flags windows where most values are whole multiples of a step.",
            "plugin": {"id": "example", "name": "Example checks", "version": "1.0.0"},
        }
        listed = (await client.get("/api/plugins")).json()
        assert listed["dir_configured"] is True and listed["errors"] == []
        assert listed["plugins"] == [
            {"id": "example", "name": "Example checks", "version": "1.0.0", "checks": [ROUND]}
        ]
        assert set(listed["sandbox"]) == {"mode", "layers", "landlock_abi", "usable"}
        # Without `checks` a new suite gets the built-in checks; the plugin's is added by hand.
        dataset = await _dataset(client, [await _series(client, "PT-a")])
        r = await client.post("/api/suites", json={"name": "defaults", "dataset_id": dataset})
        assert r.status_code == 201 and len(r.json()["checks"]) == 32
        assert all(c["origin"] == "builtin" and c["installed"] for c in r.json()["checks"])


async def test_plugins_endpoint_lists_folders_that_did_not_load(admin_env, tmp_path):
    plugins = tmp_path / "plugins"
    shutil.copytree(EXAMPLES / "example", plugins / "example")
    broken = plugins / "broken"
    broken.mkdir()
    (broken / "plugin.yaml").write_text("id: broken\nname: Broken\nversion: '1'\nchecks: []\nextra: 1\n")
    (plugins / "empty").mkdir()
    async with admin_env.client(ALICE, cache_url=str(tmp_path), plugin_dir=str(plugins)) as client:
        listed = (await client.get("/api/plugins")).json()
        assert [p["id"] for p in listed["plugins"]] == ["example"]
        assert listed["errors"] == [
            {"dir": "broken", "error": "plugin.yaml has an unknown key `extra`"},
            {"dir": "empty", "error": "cannot read plugin.yaml: No such file or directory"},
        ]
        assert [c["id"] for c in (await client.get("/api/checks/catalogue")).json()][-1] == ROUND


async def test_suite_validation_of_plugin_checks(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path), plugin_dir=str(EXAMPLES)) as client:
        dataset = await _dataset(client, [await _series(client, "PT-a")])
        completeness = {"id": "tby.completeness"}
        for params, message in [
            ({"other": 1}, f"`{ROUND}` has no parameter `other`"),
            ({"step": "wide"}, f"`{ROUND}`: `step` must be a finite number"),
            ({"step": True}, f"`{ROUND}`: `step` must be a finite number"),
            ({"step": None}, f"`{ROUND}`: `step` must be a finite number"),
            ({"step": [1]}, f"`{ROUND}`: `step` must be a finite number"),
            ({"max_share": {"a": 1}}, f"`{ROUND}`: `max_share` must be a finite number"),
            ({"severity": "urgent"}, f"`{ROUND}`: `severity` must be one of low, medium, high, critical"),
            ({"severity": 2}, f"`{ROUND}`: `severity` must be text"),
        ]:
            body = {
                "name": "s",
                "dataset_id": dataset,
                "checks": [completeness, {"id": ROUND, "params": params}],
            }
            r = await client.post("/api/suites", json=body)
            assert r.status_code == 422, (params, r.text)
            [error] = r.json()["detail"]
            assert error["loc"] == ["body", "checks"] and error["msg"] == message
        for missing in ("plugin.example.other", "plugin.gone.round_numbers", "plugin.", "plugin.example"):
            body = {"name": "s", "dataset_id": dataset, "checks": [completeness, {"id": missing}]}
            r = await client.post("/api/suites", json=body)
            assert r.status_code == 422, r.text
            assert r.json()["detail"][0]["msg"] == f"plugin check `{missing}` is not installed"
        r = await client.post(
            "/api/suites",
            json={"name": "s", "dataset_id": dataset, "checks": [{"id": ROUND}, {"id": ROUND}]},
        )
        assert r.status_code == 422 and "listed twice" in r.json()["detail"][0]["msg"]

        suite = await _suite(
            client, dataset, [completeness, {"id": ROUND, "params": {"step": 5, "severity": "high"}}]
        )
        plugin_check = suite["checks"][1]
        assert (plugin_check["id"], plugin_check["scope"], plugin_check["origin"]) == (
            ROUND,
            "series",
            "plugin",
        )
        assert plugin_check["installed"] is True and suite["checks"][0]["origin"] == "builtin"
        assert plugin_check["thresholds"] == [
            {"param": "step", "value": 5, "source": "override", "note": None},
            {"param": "max_share", "value": 0.8, "source": "default", "note": None},
            {"param": "severity", "value": "high", "source": "override", "note": None},
        ]
        # A change is validated the same way.
        r = await client.patch(
            f"/api/suites/{suite['id']}", json={"checks": [{"id": ROUND, "params": {"step": "x"}}]}
        )
        assert r.status_code == 422
        r = await client.patch(f"/api/suites/{suite['id']}", json={"checks": [{"id": ROUND}]})
        assert r.status_code == 200 and [c["id"] for c in r.json()["checks"]] == [ROUND]

    # An API without the plugin directory does not know the check.
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as plain:
        r = await plain.post(
            "/api/suites", json={"name": "t", "dataset_id": dataset, "checks": [{"id": ROUND}]}
        )
        assert r.status_code == 422
        assert r.json()["detail"][0]["msg"] == f"plugin check `{ROUND}` is not installed"


async def test_run_with_an_enabled_plugin_check_is_queued_on_plugins(admin_env, tmp_path):
    settings = {"cache_url": str(tmp_path), "plugin_dir": str(EXAMPLES)}
    async with admin_env.client(ALICE, **settings) as inline:
        dataset = await _dataset(inline, [await _series(inline, "PT-a")])
        with_plugin = await _suite(inline, dataset, [{"id": "tby.completeness"}, {"id": ROUND}], "with")
        switched_off = await _suite(
            inline, dataset, [{"id": "tby.completeness"}, {"id": ROUND, "enabled": False}], "off"
        )
        without = await _suite(inline, dataset, [{"id": "tby.completeness"}], "without")

    def queues() -> dict[str, str]:
        rows = admin_env.sql(
            "SELECT args->>'run_id' AS run_id, queue_name, task_name FROM procrastinate_jobs"
        )
        assert all(r.task_name == "tabayyun.run_checks" for r in rows)
        return {r.run_id: r.queue_name for r in rows}

    async with admin_env.client(ALICE, inline_jobs=False, **settings) as queued:
        started = {}
        for name, suite in (("with", with_plugin), ("off", switched_off), ("without", without)):
            r = await queued.post(f"/api/suites/{suite['id']}/runs")
            assert r.status_code == 202 and r.json()["status"] == "queued", r.text
            started[name] = r.json()["id"]
        r = await queued.post("/api/runs", json={"dataset_id": dataset})
        assert r.status_code == 202, r.text
        started["manual"] = r.json()["id"]
        assert queues() == {
            started["with"]: "plugins",
            started["off"]: "runs",
            started["without"]: "runs",
            started["manual"]: "runs",
        }
        args = admin_env.scalar(
            "SELECT args FROM procrastinate_jobs WHERE args->>'run_id' = :id", id=started["with"]
        )
        assert args == {"run_id": started["with"], "org_id": str(DEFAULT_ORG_ID)}


async def test_scheduled_suite_with_a_plugin_check_is_queued_on_plugins(admin_env, tmp_path):
    settings = {"cache_url": str(tmp_path), "plugin_dir": str(EXAMPLES)}
    async with admin_env.client(ALICE, **settings) as client:
        dataset = await _dataset(client, [await _series(client, "PT-a")])
        r = await client.post(
            "/api/suites",
            json={"name": "due", "dataset_id": dataset, "schedule": "*/5 * * * *", "checks": [{"id": ROUND}]},
        )
        assert r.status_code == 201, r.text
        admin_env.sql("UPDATE check_suites SET next_run_at = now() - interval '1 minute'")
        app = admin_env.apps[-1]
        [run_id] = await suites_service.fire_due_suites(app.state.session_factory, datetime.now(UTC))
    [job] = admin_env.sql("SELECT queue_name, args->>'run_id' AS run_id FROM procrastinate_jobs")
    assert (job.queue_name, job.run_id) == ("plugins", str(run_id))


@needs_sandbox
async def test_run_with_the_example_plugin_scores_its_finding(admin_env, tmp_path):
    settings = {"cache_url": str(tmp_path), "plugin_dir": str(EXAMPLES)}
    async with admin_env.client(ALICE, **settings) as client:
        whole = await _series(client, "PT-whole")
        fractional = await _series(client, "PT-fractional", whole=False)
        dataset = await _dataset(client, [whole, fractional])
        plain = await _suite(client, dataset, [{"id": "tby.completeness"}], "plain")
        plugged = await _suite(client, dataset, [{"id": "tby.completeness"}, {"id": ROUND}], "plugged")

        before = await _run(client, plain["id"])
        assert before["status"] == "succeeded", before
        assert not [f for f in await _findings(client, whole, before["id"]) if f["check_id"] == ROUND]
        score_before = await _score(client, whole, before["id"])
        assert score_before["dimensions"]["plausibility"] == 100.0

        after = await _run(client, plugged["id"])
        assert after["status"] == "succeeded", after
        assert after["stats"]["skipped_checks"] == [] and after["suite_id"] == plugged["id"]
        [found] = [f for f in await _findings(client, whole, after["id"]) if f["check_id"] == ROUND]
        start = int(HOUR0.timestamp()) * 1_000_000_000
        # The manifest's dimension and the severity of its `severity` parameter.
        assert (found["dimension"], found["severity"], found["series_id"]) == (
            "plausibility",
            "medium",
            whole,
        )
        assert found["window"] == {"start": start, "end": start + HOURS * HOUR_NS}
        assert found["evidence"] == {
            "step": 1.0,
            "max_share": 0.8,
            "n_round": HOURS * 60 - len(GAP),
            "n_values": HOURS * 60 - len(GAP),
            "share": 1.0,
        }
        assert found["summary"] == "100% of 340 values are whole multiples of 1 over 6 h"
        # Medium weighs 0.3 and the whole window is affected.
        assert found["score_impact"] == pytest.approx(0.3)
        assert found["status"] == "open" and found["first_run_id"] == after["id"]

        score_after = await _score(client, whole, after["id"])
        impact = found["score_impact"]
        assert score_after["dimensions"]["plausibility"] == pytest.approx(100 * (1 - impact))
        others = {d: v for d, v in score_after["dimensions"].items() if d != "plausibility"}
        assert others == {d: v for d, v in score_before["dimensions"].items() if d != "plausibility"}
        # The series' score differs by what the scorer gives the finding: its impact on a
        # dimension of weight 1 among the 7.5 of all dimensions.
        assert score_before["overall"] - score_after["overall"] == pytest.approx(100 * impact / WEIGHT_SUM)
        assert score_after["n_findings"] == score_before["n_findings"] + 1

        # The other series has no whole numbers: no finding, the same score as without the plugin.
        assert not [f for f in await _findings(client, fractional, after["id"]) if f["check_id"] == ROUND]
        assert (await _score(client, fractional, after["id"]))["overall"] == (
            await _score(client, fractional, before["id"])
        )["overall"]

        # Parameters of the suite reach the check: with a step of 0.25 both series are flagged,
        # with the suite's severity.
        strict = await _suite(
            client, dataset, [{"id": ROUND, "params": {"step": 0.25, "severity": "critical"}}], "strict"
        )
        third = await _run(client, strict["id"])
        assert third["status"] == "succeeded", third
        for series_id in (whole, fractional):
            [flagged] = [f for f in await _findings(client, series_id, third["id"]) if f["check_id"] == ROUND]
            assert flagged["severity"] == "critical" and flagged["evidence"]["step"] == 0.25
        # A suite of plugin checks only runs no built-in check.
        assert {f["check_id"] for f in await _findings(client, whole, third["id"])} == {ROUND}


FAILING = {
    "raises": "raise RuntimeError('no good\\nsecond line')",
    "exits": "os._exit(9)",
    "nonsense": "return [{'window': context['window'], 'summary': 'x'}]",
    "works": "return [finding(context, summary='from the other plugin')]",
}


@needs_sandbox
async def test_failing_plugin_beside_a_working_one(admin_env, tmp_path):
    plugins = tmp_path / "plugins"
    shutil.copytree(EXAMPLES / "example", plugins / "example")
    write_plugin(plugins, "faulty", FAILING, dimension="integrity")
    settings = {"cache_url": str(tmp_path / "cache"), "plugin_dir": str(plugins)}
    async with admin_env.client(ALICE, **settings) as client:
        one, two = await _series(client, "PT-1"), await _series(client, "PT-2")
        dataset = await _dataset(client, [one, two])
        checks = [{"id": "tby.completeness"}, {"id": ROUND}] + [{"id": f"plugin.faulty.{c}"} for c in FAILING]
        suite = await _suite(client, dataset, checks)
        run = await _run(client, suite["id"])
        assert run["status"] == "succeeded" and run["error"] is None, run
        expected = [
            {"series_id": series_id, "check": f"plugin.faulty.{check}", "reason": reason}
            for series_id in sorted((one, two))
            for check, reason in (
                ("raises", "RuntimeError: no good"),
                ("exits", "plugin process ended (exit code 9)"),
                ("nonsense", "invalid answer: finding 0: `affected_fraction` must be a number"),
            )
        ]
        skipped = run["stats"]["skipped_checks"]
        assert sorted(skipped, key=lambda s: (s["series_id"], s["check"])) == sorted(
            expected, key=lambda s: (s["series_id"], s["check"])
        )
        assert run["stats"]["skipped"] == 6
        for series_id in (one, two):
            found = {f["check_id"]: f for f in await _findings(client, series_id, run["id"])}
            # The built-in check, the example plugin and the faulty plugin's working check.
            assert set(found) == {"tby.completeness", ROUND, "plugin.faulty.works"}
            assert found["plugin.faulty.works"]["dimension"] == "integrity"
            assert found["plugin.faulty.works"]["summary"] == "from the other plugin"
            score = await _score(client, series_id, run["id"])
            assert score["dimensions"]["integrity"] < 100 and score["dimensions"]["plausibility"] < 100


@needs_sandbox
async def test_removed_plugin_is_skipped_and_the_suite_still_reads(admin_env, tmp_path):
    plugins = tmp_path / "plugins"
    shutil.copytree(EXAMPLES / "example", plugins / "example")
    cache = str(tmp_path / "cache")
    async with admin_env.client(ALICE, cache_url=cache, plugin_dir=str(plugins)) as client:
        series_id = await _series(client, "PT-a")
        dataset = await _dataset(client, [series_id])
        checks = [{"id": "tby.completeness"}, {"id": ROUND, "params": {"step": 2}}]
        suite = await _suite(client, dataset, checks)

    shutil.rmtree(plugins / "example")
    async with admin_env.client(ALICE, cache_url=cache, plugin_dir=str(plugins)) as client:
        read = (await client.get(f"/api/suites/{suite['id']}")).json()
        assert [c["id"] for c in read["checks"]] == ["tby.completeness", ROUND]
        gone = read["checks"][1]
        assert (gone["origin"], gone["installed"], gone["enabled"]) == ("plugin", False, True)
        assert gone["params"] == {"step": 2}
        assert gone["thresholds"] == [{"param": "step", "value": 2, "source": "override", "note": None}]
        assert (await client.get("/api/suites")).json()["items"][0]["checks"][1]["installed"] is False

        run = await _run(client, suite["id"])
        assert run["status"] == "succeeded", run
        assert run["stats"]["skipped_checks"] == [
            {"series_id": series_id, "check": ROUND, "reason": "not installed"}
        ]
        assert {f["check_id"] for f in await _findings(client, series_id, run["id"])} == {"tby.completeness"}
        # Saving the suite with the check still in it is refused; without it, it saves.
        r = await client.patch(f"/api/suites/{suite['id']}", json={"checks": checks})
        assert r.status_code == 422 and "is not installed" in r.json()["detail"][0]["msg"]
        r = await client.patch(f"/api/suites/{suite['id']}", json={"name": "renamed"})
        assert r.status_code == 200 and [c["id"] for c in r.json()["checks"]] == ["tby.completeness", ROUND]


@needs_sandbox
async def test_rescoring_a_correction_leaves_plugin_checks_out(admin_env, tmp_path):
    settings = {"cache_url": str(tmp_path), "plugin_dir": str(EXAMPLES)}
    async with admin_env.client(ALICE, **settings) as client:
        series_id = await _series(client, "PT-a")
        dataset = await _dataset(client, [series_id])
        suite = await _suite(client, dataset, [{"id": "tby.completeness"}, {"id": ROUND}])
        run = await _run(client, suite["id"])
        assert run["status"] == "succeeded", run
        raw = await _score(client, series_id, run["id"])
        assert raw["dimensions"]["plausibility"] == pytest.approx(70.0)
        assert raw["dimensions"]["completeness"] < 100

        start = int(HOUR0.timestamp()) * 1_000_000_000
        at = [str(start + m * 60_000_000_000) for m in (GAP.start - 10, GAP.stop + 10)]
        r = await client.post(
            f"/api/series/{series_id}/corrections",
            json={
                "method": "impute.linear",
                "params": {"max_gap_ns": str(HOUR_NS)},
                "from": at[0],
                "to": at[1],
                "reason": "modem down",
            },
        )
        assert r.status_code == 201 and r.json()["status"] == "computed", r.text
        r = await client.post(f"/api/corrections/{r.json()['id']}/approve")
        assert r.status_code == 200, r.text

        # The corrected layer was scored with the run's built-in checks alone: a run's checks
        # handed to the core as they are would have been refused (`unknown check id`).
        series = (await client.get(f"/api/series/{series_id}")).json()
        corrected = series["corrected_score"]
        assert corrected is not None and corrected["version"] == 1
        [row] = admin_env.sql("SELECT run_id, dimensions, baseline FROM scores WHERE layer = 'corrected'")
        assert str(row.run_id) == run["id"]
        assert row.dimensions["completeness"] == 100.0 > row.baseline["dimensions"]["completeness"]
        # Neither side of the comparison holds the plugin's finding.
        assert row.dimensions["plausibility"] == row.baseline["dimensions"]["plausibility"] == 100.0
        # The raw score of the run and the plugin's finding stand as they were.
        assert (await _score(client, series_id, run["id"])) == raw
        assert [
            f["check_id"] for f in await _findings(client, series_id, run["id"]) if f["check_id"] == ROUND
        ]
