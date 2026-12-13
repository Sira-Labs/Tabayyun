"""Runs of a suite with rules per series (spec 047): each series gets the parameters of the
first rule that matches it or is left out, `stats.rules` counts the series per rule, a
plugin check gets its parameters per series, and re-scoring resolves the rules for its
series."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from admin_support import ALICE
from db.test_corrections_api import HOUR, lab  # noqa: F401  (`lab` is a fixture)
from db.test_corrections_api import HOUR0 as LAB_HOUR0
from db.test_corrections_api import HOURS as LAB_HOURS
from db.test_layer_reads import approve
from db.test_plugins_runs import _findings, _run, _score
from db.test_rescoring import corrected_rows
from plugin_support import write_plugin
from tabayyun.plugins import sandbox

SPIKES = "tby.spikes"
HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
MINUTES = 360
WINDOW = {"start": HOUR0.isoformat(), "end": (HOUR0 + timedelta(minutes=MINUTES)).isoformat()}
# The example of the spec, with the parameter `tby.spikes` has.
EXAMPLE = """\
suite: Plant A, hourly
dataset: Plant A
checks:
  - check: tby.completeness
  - check: tby.spikes
    params: {t: 6}
    for_each:
      - where: {name: "feeder-*", unit: [kW, MW]}
        params: {t: 8}
      - where: {kind: status}
        skip: true
  - check: tby.flatline
    enabled: false
"""

needs_sandbox = pytest.mark.skipif(
    not sandbox.probe().complete, reason=f"no complete sandbox here: {sandbox.probe().errors}"
)


def _csv() -> bytes:
    """Six hours of minute values with two spikes: one of 7.4 robust standard deviations
    (found at a threshold of 6, not of 8) and one of 23.6 (found at both)."""
    rows = ["ts,value"]
    for minute in range(MINUTES):
        value = 50 + ((minute * 37) % 11 - 5) * 0.1 + {100: 3.5, 250: 10.0}.get(minute, 0.0)
        rows.append(f"{(HOUR0 + timedelta(minutes=minute)).isoformat()},{value:.3f}")
    return ("\n".join(rows) + "\n").encode()


async def _series(client, external_id: str, **fields) -> str:
    """An uploaded series with the two spikes; `fields` are patched onto it."""
    r = await client.post(
        "/api/runs", files={"file": ("f.csv", _csv(), "text/csv")}, data={"series_id": external_id}
    )
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded", run
    series_id = run["series"][0]["id"]
    if fields:
        r = await client.patch(f"/api/series/{series_id}", json=fields)
        assert r.status_code == 200, r.text
    return series_id


async def _plant(client) -> tuple[str, str, str]:
    """The dataset `Plant A`: a feeder in kW, a second measurement and a status series."""
    # The feeder is named differently: the glob finds it by its external id.
    feeder = await _series(client, "feeder-1", name="Main incomer", unit="kW")
    pump = await _series(client, "pump-7", unit="bar")
    status = await _series(client, "breaker-1", kind="status")
    body = {"name": "Plant A", "series_ids": [feeder, pump, status], "window": WINDOW}
    r = await client.post("/api/datasets", json=body)
    assert r.status_code == 201, r.text
    return feeder, pump, status


async def _spikes(client, series_id: str, run_id: str) -> list[dict]:
    return [f for f in await _findings(client, series_id, run_id) if f["check_id"] == SPIKES]


async def test_each_series_runs_with_the_parameters_of_its_rule(admin_env, tmp_path):
    """The first acceptance criterion."""
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as client:
        feeder, pump, status = await _plant(client)
        r = await client.post("/api/suites/yaml", json={"yaml": EXAMPLE})
        assert r.status_code == 201, r.text
        suite = r.json()
        run = await _run(client, suite["id"])
        assert run["status"] == "succeeded", run

        # The feeder's spike findings are those of a threshold of 8: the big spike only.
        found = await _spikes(client, feeder, run["id"])
        assert [(f["evidence"]["t"], round(f["evidence"]["peak_z"], 1)) for f in found] == [(8.0, 23.6)]
        # The other measurement's are those of the check's own threshold of 6: both spikes.
        found = await _spikes(client, pump, run["id"])
        assert sorted((f["evidence"]["t"], round(f["evidence"]["peak_z"], 1)) for f in found) == [
            (6.0, 7.4),
            (6.0, 23.6),
        ]
        # The status series has no result of the check: no finding and no metric.
        assert await _spikes(client, status, run["id"]) == []
        metrics = admin_env.sql("SELECT series_id, check_id FROM metrics WHERE run_id = :r", r=run["id"])
        by_series: dict[str, set[str]] = {}
        for row in metrics:
            by_series.setdefault(str(row.series_id), set()).add(row.check_id)
        assert SPIKES in by_series[feeder] and SPIKES in by_series[pump]
        assert SPIKES not in by_series.get(status, set())
        # It is checked and scored all the same, by the checks no rule skips.
        assert sorted(s["id"] for s in run["series"]) == sorted([feeder, pump, status])
        assert (await _score(client, status, run["id"]))["overall"] is not None

        # One series per rule.
        assert run["stats"]["rules"] == [
            {"check": SPIKES, "rule": 0, "series": 1, "skip": False},
            {"check": SPIKES, "rule": 1, "series": 1, "skip": True},
        ]
        assert run["stats"]["skipped_checks"] == [] and run["stats"]["n_series"] == 3
        # The run carries a copy of the suite's checks with their rules.
        [copied] = admin_env.sql("SELECT checks FROM runs WHERE id = :r", r=run["id"])
        [stored] = admin_env.sql("SELECT checks FROM check_suites")
        assert copied.checks == stored.checks and copied.checks[1]["rules"][0]["params"] == {"t": 8}

        # The same suite without the rules: both spikes on every series, the status series too.
        plain = (await client.get(f"/api/suites/{suite['id']}/yaml")).json()["yaml"]
        start, end = plain.index("  for_each:"), plain.index("- check: tby.flatline")
        r = await client.put(f"/api/suites/{suite['id']}/yaml", json={"yaml": plain[:start] + plain[end:]})
        assert r.status_code == 200, r.text
        again = await _run(client, suite["id"])
        assert again["status"] == "succeeded" and "rules" not in again["stats"], again
        for series_id in (feeder, pump, status):
            found = await _spikes(client, series_id, again["id"])
            assert sorted(round(f["evidence"]["peak_z"], 1) for f in found) == [7.4, 23.6], series_id

        # A manual run of the dataset has no suite, no rules and no `stats.rules`.
        r = await client.post("/api/runs", json={"dataset_id": suite["dataset_id"]})
        manual = (await client.get(f"/api/runs/{r.json()['id']}")).json()
        assert manual["status"] == "succeeded" and "rules" not in manual["stats"], manual


async def test_a_series_with_every_check_skipped_still_gets_a_report_and_a_score(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as client:
        feeder, pump, status = await _plant(client)
        everything = {"where": {"name": "*"}, "skip": True}
        by_site = {"where": {"metadata": {"site": "north"}}, "params": {"t": 8}}
        checks = [
            {"id": "tby.completeness", "rules": [{"where": {"kind": "status"}, "skip": True}]},
            {
                "id": SPIKES,
                "params": {"t": 6},
                "rules": [{"where": {"kind": "status"}, "skip": True}, by_site],
            },
            # A disabled check's rules are kept and not applied.
            {"id": "tby.flatline", "enabled": False, "rules": [everything]},
        ]
        r = await client.patch(f"/api/series/{pump}", json={"metadata": {"site": "north"}})
        assert r.status_code == 200, r.text
        dataset = (await client.get("/api/datasets")).json()["items"][0]["id"]
        r = await client.post("/api/suites", json={"name": "s", "dataset_id": dataset, "checks": checks})
        assert r.status_code == 201, r.text
        assert r.json()["checks"][2]["rules"] == [{"where": {"name": "*"}, "skip": True}]
        run = await _run(client, r.json()["id"])
        assert run["status"] == "succeeded", run
        assert run["stats"]["rules"] == [
            {"check": "tby.completeness", "rule": 0, "series": 1, "skip": True},
            {"check": SPIKES, "rule": 0, "series": 1, "skip": True},
            {"check": SPIKES, "rule": 1, "series": 1, "skip": False},
        ]
        assert await _findings(client, status, run["id"]) == []
        score = await _score(client, status, run["id"])
        assert (score["overall"], score["n_findings"]) == (100.0, 0)
        assert sorted(s["id"] for s in run["series"]) == sorted([feeder, pump, status])
        # The metadata condition gave the pump the higher threshold; the feeder keeps 6.
        assert [f["evidence"]["t"] for f in await _spikes(client, pump, run["id"])] == [8.0]
        assert sorted(f["evidence"]["t"] for f in await _spikes(client, feeder, run["id"])) == [6.0, 6.0]


# A check that says which parameters it got, and fails loudly if it is called for a status series.
ECHO = """
    if context["series"]["kind"] == "status":
        raise RuntimeError("called for a series a rule skips")
    return [finding(context, summary=f"step={params['step']} label={params['label']}")]
"""


@needs_sandbox
async def test_a_plugin_check_gets_the_rules_parameters_and_is_not_called_for_skipped_series(
    admin_env, tmp_path
):
    plugin_dir = tmp_path / "plugins"
    write_plugin(plugin_dir, "echo", {"params": ECHO}, defaults={"step": 1.0, "label": "plain"})
    echo = "plugin.echo.params"
    settings = {"cache_url": str(tmp_path / "cache"), "plugin_dir": str(plugin_dir)}
    async with admin_env.client(ALICE, **settings) as client:
        feeder, pump, status = await _plant(client)
        text = (
            "suite: plugged\ndataset: Plant A\nchecks:\n  - check: plugin.echo.params\n"
            "    params: {label: suite}\n    for_each:\n"
            "      - where: {unit: kW}\n        params: {step: 2.5}\n"
            "      - where: {kind: status}\n        skip: true\n"
        )
        # A parameter the manifest does not have is refused with its place.
        r = await client.post("/api/suites/yaml", json={"yaml": text.replace("step: 2.5", "stride: 2")})
        assert r.status_code == 422, r.text
        assert r.json()["detail"][0]["msg"].startswith("checks[0].for_each[0].params.stride: ")
        r = await client.post("/api/suites/yaml", json={"yaml": text.replace("step: 2.5", "step: wide")})
        assert r.json()["detail"][0]["msg"].startswith("checks[0].for_each[0].params: "), r.text

        r = await client.post("/api/suites/yaml", json={"yaml": text})
        assert r.status_code == 201, r.text
        assert r.json()["checks"][0]["rules"][0] == {"where": {"unit": ["kW"]}, "params": {"step": 2.5}}
        run = await _run(client, r.json()["id"])
        assert run["status"] == "succeeded", run

        async def said(series_id: str) -> list[str]:
            return [
                f["summary"] for f in await _findings(client, series_id, run["id"]) if f["check_id"] == echo
            ]

        # The rule's parameters over the suite's over the manifest's defaults.
        assert await said(feeder) == ["step=2.5 label=suite"]
        assert await said(pump) == ["step=1.0 label=suite"]
        # Not called for the status series: it would have raised, and the run would list it.
        assert await said(status) == []
        assert run["stats"]["skipped_checks"] == []
        assert run["stats"]["rules"] == [
            {"check": echo, "rule": 0, "series": 1, "skip": False},
            {"check": echo, "rule": 1, "series": 1, "skip": True},
        ]

        # Without the skipping rule the check is called for the status series and fails there.
        r = await client.post(
            "/api/suites/yaml",
            json={"yaml": text.replace("plugged", "unruly")[: text.index("      - where: {kind")]},
        )
        assert r.status_code == 201, r.text
        unruly = await _run(client, r.json()["id"])
        [skipped] = unruly["stats"]["skipped_checks"]
        assert (skipped["series_id"], skipped["check"]) == (status, echo)
        assert "called for a series a rule skips" in skipped["reason"]


async def test_rescoring_uses_the_rules_parameters_for_its_series(lab):  # noqa: F811
    """The lab's series misses three hours. A suite's rule for it makes completeness tolerant
    of that, so its run scores the series 100; the re-scoring after a correction scores the
    raw layer with the same rule, not with the check's own parameters."""
    window = {"start": LAB_HOUR0.isoformat(), "end": (LAB_HOUR0 + timedelta(hours=LAB_HOURS)).isoformat()}
    tolerant = {"gap_factor": 100, "min_completeness": 0.5}
    async with lab.client() as c:
        r = await c.post("/api/datasets", json={"name": "flows", "series_ids": [lab.sid], "window": window})
        assert r.status_code == 201, r.text
        dataset = r.json()["id"]

        async def run_of(name: str, rules: list[dict]) -> dict:
            checks = [{"id": "tby.completeness", "rules": rules}, {"id": "tby.balance_residual"}]
            r = await c.post("/api/suites", json={"name": name, "dataset_id": dataset, "checks": checks})
            assert r.status_code == 201, r.text
            return await _run(c, r.json()["id"])

        # A rule for another series changes nothing: the gap is found.
        plain = await run_of("plain", [{"where": {"name": "other-*"}, "params": tolerant}])
        assert plain["series"][0]["score"] < 100.0 and plain["stats"]["n_findings"] > 0
        ruled = await run_of("ruled", [{"where": {"name": "flo?"}, "params": tolerant}])
        assert ruled["series"][0]["score"] == 100.0 and ruled["stats"]["n_findings"] == 0
        assert ruled["stats"]["rules"] == [
            {"check": "tby.completeness", "rule": 0, "series": 1, "skip": False}
        ]

        await approve(lab, c, max_gap_ns=str(6 * HOUR))
        [row] = corrected_rows(lab)
        assert str(row.run_id) == ruled["id"]
        # The raw layer re-scored under the rule is the run's own score; without the rule it
        # would be the plain run's.
        assert row.baseline["overall"] == 100.0 and row.baseline["n_findings"] == 0
        assert row.overall == 100.0

        # A rule that skips the check for the series: the re-scoring runs no check on it.
        skipped = await run_of("skipped", [{"where": {"name": "flow"}, "skip": True}])
        assert skipped["series"][0]["score"] == 100.0
        await approve(lab, c, method="mask", start=20, end=22)
        newest = corrected_rows(lab)[-1]
        assert str(newest.run_id) == skipped["id"] and newest.baseline["overall"] == 100.0
