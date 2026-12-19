"""Repair flows against the database, a cache folder and a publish root (spec 059): the API
of a flow, running it by hand, the approval policies, the pipeline, publishing, the schedule
and the trigger after a suite run."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import SQLAlchemyError

from admin_support import BOB, MIA
from db.test_corrections_api import ESTIMATED, GOOD, HOUR, HOUR0, HOURS, MISSING, RAW, Lab
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, Correction
from tabayyun.routers.publishing import deps_of
from tabayyun.services import repair_flows
from tabayyun.services.timeconv import datetime_to_ns
from tenancy import org_session

WS = str(DEFAULT_WORKSPACE_ID)
FILLED = sorted(RAW + [(h, float(h), ESTIMATED) for h in MISSING])
WINDOW = {
    "start": (HOUR0 - timedelta(hours=1)).isoformat(),
    "end": (HOUR0 + timedelta(hours=HOURS + 1)).isoformat(),
}
STEPS = [{"op": "impute.linear", "params": {"max_gap_ns": str(6 * HOUR)}}]
# A series of half-hourly rows over the same two days: 96 rows, over a `correction_max_rows`
# that the hourly series fits.
DENSE = [(h / 2, float(h), GOOD) for h in range(2 * HOURS)]
# `WINDOW` reads 45 raw rows of the hourly series; after `impute.linear` fills its three gaps
# the corrected layer holds 48 rows, so the step after it reads more than these.
ROWS_BEFORE_GAPS = len(RAW)


class FlowLab(Lab):
    """The corrections lab with a dataset, publish targets of its own and flow helpers."""

    def __init__(self, env, tmp_path: Path) -> None:
        super().__init__(env, tmp_path / "cache")
        self.root = tmp_path / "published"
        self.did = ""
        self.fid = ""

    def client(self, user: uuid.UUID | None = None, **settings):
        return super().client(user, **({"publish_root": str(self.root)} | settings))

    @property
    def factory(self):
        return for_org(self.app.state.session_factory, DEFAULT_ORG_ID)

    async def dataset(self, client, name: str = "flow-set", series: list[str] | None = None) -> str:
        r = await client.post(
            "/api/datasets",
            json={"name": name, "series_ids": series or [self.sid], "window": WINDOW},
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]

    async def target(self, client, name: str = "out", folder: str = "out") -> str:
        r = await client.post(
            "/api/publish-targets",
            json={"name": name, "type": "parquet", "config": {"folder": folder}},
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]

    async def upload_rows(self, client, name: str, rows: list[tuple[float, float, int]]) -> str:
        """Upload a series of its own from `(hour, value, quality)` rows."""
        body = "ts,value\n" + "".join(f"{(HOUR0 + timedelta(hours=h)).isoformat()},{v}\n" for h, v, _ in rows)
        r = await client.post(
            "/api/runs", files={"file": ("f.csv", body.encode(), "text/csv")}, data={"series_id": name}
        )
        assert r.status_code == 202, r.text
        run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        return run["series"][0]["id"]

    async def flow(self, client, **body) -> dict:
        given = {
            "name": "Nightly gaps",
            "dataset_id": self.did,
            "schedule": "0 2 * * *",
            "enabled": True,
            "steps": STEPS,
            "approval_policy": "auto",
            **body,
        }
        r = await client.post("/api/repair-flows", json=given)
        assert r.status_code == 201, r.text
        return r.json()

    async def start(self, client, flow_id: str) -> dict:
        r = await client.post(f"/api/repair-flows/{flow_id}/run")
        assert r.status_code == 202, r.text
        return r.json()

    def file(self, folder: str = "out") -> Path:
        return self.root / WS / folder / f"{self.sid}.parquet"

    async def flow_version(self, correction_id: str) -> tuple[str, str | None, uuid.UUID | None]:
        """The correction's status, note and the user who proposed it."""
        async with org_session(self.app) as session:
            row = await session.get(Correction, uuid.UUID(correction_id))
            assert row is not None
            return row.status, row.decision_note, row.proposed_by


@pytest.fixture
async def lab(admin_env, tmp_path):
    made = FlowLab(admin_env, tmp_path)
    async with made.client() as owner:
        made.sid = await made.upload(owner)
        made.did = await made.dataset(owner)
    return made


async def test_flow_crud_and_validation(lab):
    """A flow is created, listed, read, changed and deleted; its fields are validated like
    reports' and a viewer can read but not write."""
    async with lab.client() as c:
        target = await lab.target(c)
        made = await lab.flow(
            c,
            steps=[*STEPS, {"op": "publish", "params": {"target_ids": [target]}}],
        )
        flow_id = made["id"]
        assert made["name"] == "Nightly gaps" and made["schedule"] == "0 2 * * *"
        assert made["approval_policy"] == "auto" and made["enabled"] is True
        assert made["dataset_id"] == lab.did and made["after_suite_id"] is None
        assert made["steps"] == [
            {"op": "impute.linear", "params": {"max_gap_ns": str(6 * HOUR)}},
            {"op": "publish", "params": {"target_ids": [target]}},
        ]
        assert made["next_run_at"] is not None and made["created_by"] is not None

        listed = (await c.get("/api/repair-flows")).json()
        assert [f["id"] for f in listed["items"]] == [flow_id] and listed["next_cursor"] is None
        one = (await c.get(f"/api/repair-flows/{flow_id}")).json()
        for key in ("next_run_at", "created_at", "updated_at"):
            # The create answer echoes the request's UTC time; a read has the database's zone.
            assert datetime.fromisoformat(one.pop(key)) == datetime.fromisoformat(made.pop(key))
        assert one == made

        # Case-insensitive names are one name per workspace.
        body = {
            "name": "nightly GAPS",
            "dataset_id": lab.did,
            "schedule": "0 2 * * *",
            "steps": STEPS,
            "approval_policy": "auto",
        }
        again = await c.post("/api/repair-flows", json=body)
        assert (again.status_code, again.json()) == (409, {"detail": "name_taken"})

        # A patch is validated as a whole; a null in a field without one is refused.
        bad = await c.patch(f"/api/repair-flows/{flow_id}", json={"steps": []})
        assert bad.status_code == 422 and bad.json()["detail"][0]["field"] == "steps"
        null = await c.patch(f"/api/repair-flows/{flow_id}", json={"name": None})
        assert null.status_code == 422 and null.json()["detail"][0]["field"] == "name"
        policy = await c.patch(f"/api/repair-flows/{flow_id}", json={"approval_policy": "dual"})
        assert policy.status_code == 422 and policy.json()["detail"][0]["field"] == "approval_policy"
        pipeline = await c.post(
            "/api/repair-flows",
            json={
                "name": "editor-pipeline",
                "dataset_id": lab.did,
                "steps": [{"op": "mask"}, STEPS[0]],
                "approval_policy": "editor",
            },
        )
        assert pipeline.status_code == 422 and pipeline.json()["detail"][0]["field"] == "steps"

        off = await c.patch(f"/api/repair-flows/{flow_id}", json={"enabled": False})
        assert off.status_code == 200, off.text
        assert off.json()["enabled"] is False and off.json()["next_run_at"] is None
        on = await c.patch(f"/api/repair-flows/{flow_id}", json={"enabled": True, "name": "Renamed"})
        assert on.json()["next_run_at"] is not None and on.json()["name"] == "Renamed"
        # A changed step (same count, other values) is a change: it is audited too.
        other_steps = [{"op": "impute.linear", "params": {"max_gap_ns": str(3 * HOUR)}}]
        changed = await c.patch(f"/api/repair-flows/{flow_id}", json={"steps": other_steps})
        assert changed.status_code == 200, changed.text
        assert changed.json()["steps"] == other_steps
        updates = [e for e in lab.env.events() if e.action == "repair_flow.updated"]
        assert (
            len(updates) == 3
            and updates[-1].details["before"]["steps"] != updates[-1].details["after"]["steps"]
        )

        # References that do not exist are refused with their field.
        unknown = await c.post(
            "/api/repair-flows", json={"name": "x", "dataset_id": str(uuid.uuid4()), "steps": STEPS}
        )
        assert unknown.status_code == 422 and unknown.json()["detail"][0]["field"] == "dataset_id"
        no_target = await c.post(
            "/api/repair-flows",
            json={
                "name": "y",
                "dataset_id": lab.did,
                "steps": [{"op": "mask"}, {"op": "publish", "params": {"target_ids": [str(uuid.uuid4())]}}],
            },
        )
        assert no_target.status_code == 422 and no_target.json()["detail"][0]["field"] == "steps"

        # Audit: the create, the changes that changed something.
        actions = [e.action for e in lab.env.events() if e.action.startswith("repair_flow.")]
        assert actions[:2] == ["repair_flow.created", "repair_flow.updated"]

        deleted = await c.delete(f"/api/repair-flows/{flow_id}")
        assert deleted.status_code == 204
        assert (await c.get(f"/api/repair-flows/{flow_id}")).status_code == 404
        assert (await c.delete(f"/api/repair-flows/{flow_id}")).status_code == 404

    async with lab.client(MIA) as viewer:
        assert (await viewer.get("/api/repair-flows")).status_code == 200
        refused = await viewer.post("/api/repair-flows", json={"name": "v", "steps": STEPS})
        assert refused.status_code == 403
    async with lab.client(BOB) as other:
        assert (await other.get("/api/repair-flows")).status_code == 404


async def test_manual_run_auto_approves_and_publishes(lab):
    """Under `auto` a run repairs the series, approves its own correction, re-scores and
    publishes the corrected layer to the publish step's target; a second run makes the next
    version."""
    async with lab.client() as c:
        target = await lab.target(c)
        made = await lab.flow(c, steps=[*STEPS, {"op": "publish", "params": {"target_ids": [target]}}])
        started = await lab.start(c, made["id"])
        assert started["trigger"] == "manual" and started["status"] == "done"
        assert started["created_by"] is not None and started["finished_at"] is not None
        assert started["summary"] == {
            "window": {
                "from": str(datetime_to_ns(HOUR0 - timedelta(hours=1))),
                "to": str(datetime_to_ns(HOUR0 + timedelta(hours=HOURS + 1))),
            },
            "series": [
                {
                    "id": lab.sid,
                    "external_id": "flow",
                    "corrections": [
                        {
                            "id": started["summary"]["series"][0]["corrections"][0]["id"],
                            "version": 1,
                            "method": "impute.linear",
                            "status": "approved",
                        }
                    ],
                    "approved": 1,
                    "publications": 1,
                    "error": None,
                }
            ],
            "publish_errors": [],
            "corrections": 1,
            "approved": 1,
            "publications": 1,
            "failed": 0,
        }
        correction_id = started["summary"]["series"][0]["corrections"][0]["id"]
        status, note, proposed_by = await lab.flow_version(correction_id)
        assert (status, note, proposed_by) == ("approved", "RepairFlow Nightly gaps", None)
        assert await lab.layer("latest") == FILLED

        # The publication: recorded against the approved correction and written to the root.
        pubs = (await c.get(f"/api/series/{lab.sid}/publications")).json()["items"]
        assert len(pubs) == 1 and pubs[0]["status"] == "published"
        assert pubs[0]["target"]["id"] == target and pubs[0]["correction_id"] == correction_id
        assert pubs[0]["version"] == 1 and pubs[0]["requested_by"] is None
        assert lab.file().exists()

        # The run history: the list without summary, the one run with it.
        runs = (await c.get(f"/api/repair-flows/{made['id']}/runs")).json()
        assert [r["id"] for r in runs["items"]] == [started["id"]] and "summary" not in runs["items"][0]
        detail = (await c.get(f"/api/repair-flows/{made['id']}/runs/{started['id']}")).json()
        assert detail == started

        # The flow remembers when it last ran; a second run makes version 2 the same way.
        flow = (await c.get(f"/api/repair-flows/{made['id']}")).json()
        assert flow["last_run_at"] is not None
        second = await lab.start(c, made["id"])
        assert second["status"] == "done" and second["summary"]["approved"] == 1
        assert second["summary"]["series"][0]["corrections"][0]["version"] == 2
        assert await lab.layer("latest") == FILLED
        assert len((await c.get(f"/api/series/{lab.sid}/publications")).json()["items"]) == 2

        # A run is done once: executing its job again leaves it alone.
        assert (
            await repair_flows.execute_run(
                lab.factory,
                uuid.UUID(second["id"]),
                lab.app.state.run_cache,
                deps_of(lab.app.state),
                1000,
            )
            == "done"
        )
        assert lab.env.scalar("SELECT count(*) FROM corrections") == 2
        assert (await c.get(f"/api/repair-flows/{made['id']}/runs/{uuid.uuid4()}")).status_code == 404


async def test_editor_policy_leaves_computed_for_an_editor(lab):
    """Under `editor` nothing is approved, re-scored or published by the flow: the editor
    approves the computed correction through the corrections API as any correction."""
    async with lab.client() as c:
        made = await lab.flow(c, approval_policy="editor")
        started = await lab.start(c, made["id"])
        assert started["status"] == "done"
        entry = started["summary"]["series"][0]
        assert entry["approved"] == 0 and entry["publications"] == 0 and entry["error"] is None
        record = entry["corrections"][0]
        assert record["status"] == "computed"
        assert (started["summary"]["approved"], started["summary"]["corrections"]) == (0, 1)
        assert await lab.layer("latest") == RAW

        r = await c.post(f"/api/corrections/{record['id']}/approve")
        assert r.status_code == 200 and r.json()["status"] == "approved", r.text
        assert await lab.layer("latest") == FILLED


async def test_two_steps_and_the_publish_step(lab):
    """A pipeline runs its steps as versions 1, 2 in order, and publishes only to the targets
    its publish step names; a publish step without ids writes to every enabled target."""
    async with lab.client() as c:
        out = await lab.target(c, name="named", folder="named")
        other = await lab.target(c, name="other", folder="other")
        steps = [
            STEPS[0],
            {"op": "align.resample", "params": {"grid_ns": str(2 * HOUR)}},
            {"op": "publish", "params": {"target_ids": [out]}},
        ]
        made = await lab.flow(c, name="Fold hours", steps=steps)
        started = await lab.start(c, made["id"])
        entry = started["summary"]["series"][0]
        assert [x["version"] for x in entry["corrections"]] == [1, 2]
        assert [x["method"] for x in entry["corrections"]] == ["impute.linear", "align.resample"]
        assert [x["status"] for x in entry["corrections"]] == ["approved", "approved"]
        assert entry["approved"] == 2 and entry["publications"] == 1 and entry["error"] is None
        pubs = (await c.get(f"/api/series/{lab.sid}/publications")).json()["items"]
        assert {p["target"]["id"] for p in pubs} == {out}
        assert lab.file("named").exists() and not lab.file("other").exists()

        # A publish step with an empty list publishes to every enabled target.
        every = await lab.flow(c, name="Everywhere", steps=[*STEPS, {"op": "publish", "params": {}}])
        reported = await lab.start(c, every["id"])
        assert reported["summary"]["publications"] == 2
        pubs = (await c.get(f"/api/series/{lab.sid}/publications")).json()["items"]
        assert {p["target"]["id"] for p in pubs} == {out, other}
        assert lab.file("other").exists()


async def test_failed_step_keeps_earlier_approval_and_publishes_nothing(lab):
    """A step that fails stops the series' later steps: the approved step before it stays in
    the layer, the series is not published, and the run (its only series) is `failed` with
    the step's error."""
    # 45 raw rows fit `correction_max_rows`; the layer after the imputed step holds 48 rows,
    # so the second step's read is refused as too large.
    async with lab.client(correction_max_rows=ROWS_BEFORE_GAPS) as c:
        target = await lab.target(c)
        steps = [
            STEPS[0],
            {"op": "align.resample", "params": {"grid_ns": str(2 * HOUR)}},
            {"op": "publish", "params": {"target_ids": [target]}},
        ]
        made = await lab.flow(c, name="Fails mid-way", steps=steps)
        started = await lab.start(c, made["id"])
        assert started["status"] == "failed" and started["error"] == "window too large"
        summary = started["summary"]
        entry = summary["series"][0]
        assert [x["status"] for x in entry["corrections"]] == ["approved", "failed"]
        assert entry["corrections"][1]["error"] == "window too large"
        assert (entry["approved"], entry["publications"], entry["error"]) == (1, 0, "window too large")
        assert (
            summary["corrections"],
            summary["approved"],
            summary["publications"],
            summary["failed"],
        ) == (2, 1, 0, 1)
        # The first step's repair stays in the layer; nothing was published.
        assert await lab.layer("latest") == FILLED
        pubs = (await c.get(f"/api/series/{lab.sid}/publications")).json()["items"]
        assert pubs == [] and not lab.file().exists()


async def test_one_series_failing_leaves_the_others(lab):
    """One series' failure never stops the others: the run is `done`, the error is on that
    series' entry and the other series is approved and published."""
    async with lab.client() as c:
        target = await lab.target(c)
        dense = await lab.upload_rows(c, "dense", DENSE)
        lab.did = await lab.dataset(c, name="two-series", series=[lab.sid, dense])
    async with lab.client(correction_max_rows=ROWS_BEFORE_GAPS) as c:
        made = await lab.flow(
            c, name="One fails", steps=[*STEPS, {"op": "publish", "params": {"target_ids": [target]}}]
        )
        started = await lab.start(c, made["id"])
        assert started["status"] == "done" and started["error"] is None
        summary = started["summary"]
        assert [s["external_id"] for s in summary["series"]] == ["dense", "flow"]
        failed, fine = summary["series"]
        assert failed["error"] == "window too large" and failed["approved"] == 0
        assert [x["status"] for x in failed["corrections"]] == ["failed"]
        assert (fine["error"], fine["approved"], fine["publications"]) == (None, 1, 1)
        assert (summary["failed"], summary["approved"], summary["publications"]) == (1, 1, 1)
        pubs = (await c.get(f"/api/series/{lab.sid}/publications")).json()["items"]
        assert len(pubs) == 1 and lab.file().exists()


async def test_an_unexpected_error_in_a_series_keeps_its_earlier_step_and_the_others(lab, monkeypatch):
    """A database error that escapes a step stays on that series' entry: its approved earlier
    step is kept, the other series still runs, and the run finishes `done`."""
    async with lab.client() as c:
        dense = await lab.upload_rows(c, "dense", DENSE)
        lab.did = await lab.dataset(c, name="surprise", series=[lab.sid, dense])
    real = repair_flows._propose_step

    async def boom(factory, plan, step, series_id):
        if str(series_id) == lab.sid and step["op"] == "align.resample":
            raise SQLAlchemyError("server closed the connection unexpectedly")
        return await real(factory, plan, step, series_id)

    monkeypatch.setattr(repair_flows, "_propose_step", boom)
    async with lab.client() as c:
        steps = [STEPS[0], {"op": "align.resample", "params": {"grid_ns": str(2 * HOUR)}}]
        made = await lab.flow(c, name="Unexpected", steps=steps)
        started = await lab.start(c, made["id"])
        assert started["status"] == "done" and started["error"] is None
        summary = started["summary"]
        assert [s["external_id"] for s in summary["series"]] == ["dense", "flow"]
        fine, failed = summary["series"]
        assert failed["error"] == "server closed the connection unexpectedly"
        assert [x["status"] for x in failed["corrections"]] == ["approved"]
        assert failed["approved"] == 1
        assert fine["error"] is None and fine["approved"] == 2
        assert (summary["failed"], summary["approved"]) == (1, 3)


async def test_a_flow_that_cannot_be_queued_leaves_the_others_their_tick(lab, monkeypatch):
    """One flow whose queueing fails does not stop the tick: the other due flow is queued
    and the failed one keeps no run (its claim's lease makes it due again)."""
    async with lab.client() as c:
        first = await lab.flow(c, name="First")
        second = await lab.flow(c, name="Second")
    now = datetime.now(UTC)
    lab.env.sql(
        "UPDATE repair_flows SET next_run_at = now() - interval '2 minutes' WHERE id = :id",
        id=uuid.UUID(first["id"]),
    )
    lab.env.sql(
        "UPDATE repair_flows SET next_run_at = now() - interval '1 minute' WHERE id = :id",
        id=uuid.UUID(second["id"]),
    )
    real = repair_flows.queue_due_flow

    async def flaky(factory, flow_id, when):
        if str(flow_id) == first["id"]:
            raise RuntimeError("the database is busy")
        return await real(factory, flow_id, when)

    monkeypatch.setattr(repair_flows, "queue_due_flow", flaky)
    queued = await repair_flows.fire_due_flows(lab.factory, now)
    assert queued == [uuid.UUID(second["id"])]
    runs = lab.env.sql(
        "SELECT flow_id FROM repair_flow_runs ORDER BY created_at",
    )
    assert [str(r.flow_id) for r in runs] == [second["id"]]


async def test_run_is_failed_only_when_every_series_fails(lab):
    """Every series ending in an error makes the run `failed` with the first series' error;
    each series keeps its own error on its entry."""
    async with lab.client() as c:
        one = await lab.upload_rows(c, "dense-a", DENSE)
        two = await lab.upload_rows(c, "dense-b", DENSE)
        lab.did = await lab.dataset(c, name="both-fail", series=[one, two])
    async with lab.client(correction_max_rows=ROWS_BEFORE_GAPS) as c:
        made = await lab.flow(c, name="Both fail")
        started = await lab.start(c, made["id"])
        assert started["status"] == "failed" and started["error"] == "window too large"
        summary = started["summary"]
        assert [s["error"] for s in summary["series"]] == ["window too large", "window too large"]
        assert (summary["failed"], summary["approved"], summary["corrections"]) == (2, 0, 2)


async def test_publish_targets_disabled_or_deleted_after_the_flow_was_written(lab):
    """A publish target disabled or deleted after the flow was written is named in
    `publish_errors`; the flow still publishes to the other targets."""
    async with lab.client() as c:
        gone = await lab.target(c, name="gone", folder="gone")
        off = await lab.target(c, name="off", folder="off")
        live = await lab.target(c, name="live", folder="live")
        made = await lab.flow(
            c,
            name="Targets move",
            steps=[*STEPS, {"op": "publish", "params": {"target_ids": [gone, off, live]}}],
        )
        assert (await c.patch(f"/api/publish-targets/{off}", json={"enabled": False})).status_code == 200
        assert (await c.delete(f"/api/publish-targets/{gone}")).status_code == 204
        started = await lab.start(c, made["id"])
        assert started["status"] == "done"
        summary = started["summary"]
        assert summary["publish_errors"] == [
            f"publish target {gone} not found",
            "publish target off is disabled",
        ]
        assert summary["publications"] == 1 and summary["series"][0]["publications"] == 1
        pubs = (await c.get(f"/api/series/{lab.sid}/publications")).json()["items"]
        assert [p["target"]["id"] for p in pubs] == [live]
        assert lab.file("live").exists()
        assert not lab.file("off").exists() and not lab.file("gone").exists()


async def test_run_fails_when_the_dataset_is_gone(lab):
    """A flow without a dataset starts and fails its run with `dataset_missing`."""
    async with lab.client() as c:
        made = await lab.flow(c, name="No data", dataset_id=None)
        started = await lab.start(c, made["id"])
        assert started["status"] == "failed" and started["error"] == "dataset_missing"
        assert started["summary"] == {}
        runs = (await c.get(f"/api/repair-flows/{made['id']}/runs")).json()["items"]
        assert [r["status"] for r in runs] == ["failed"]


async def test_schedule_claim_and_execute(lab):
    """The minute tick claims a due flow through the SECURITY DEFINER function, sets its next
    firing and queues its run; the job runs it once."""
    async with lab.client() as c:
        made = await lab.flow(c, name="Scheduled")
    flow_id = uuid.UUID(made["id"])
    lab.env.sql(
        "UPDATE repair_flows SET next_run_at = now() - interval '1 minute' WHERE id = :id", id=flow_id
    )
    now = datetime.now(UTC)
    queued = await repair_flows.fire_due_flows(lab.factory, now)
    assert queued == [flow_id]
    next_run = lab.env.scalar("SELECT next_run_at FROM repair_flows WHERE id = :id", id=flow_id)
    assert next_run > now
    rows = lab.env.sql(
        "SELECT id, trigger, status, created_by FROM repair_flow_runs WHERE flow_id = :f", f=flow_id
    )
    assert [(r.trigger, r.status, r.created_by) for r in rows] == [("schedule", "running", None)]
    run_id = rows[0].id
    [job] = lab.env.sql("SELECT queue_name, task_name, args FROM procrastinate_jobs")
    assert (job.queue_name, job.task_name) == ("runs", "tabayyun.run_repair_flow")
    assert job.args == {"run_id": str(run_id), "org_id": str(DEFAULT_ORG_ID)}

    status = await repair_flows.execute_run(
        lab.factory, run_id, lab.app.state.run_cache, deps_of(lab.app.state), 1000, now=now
    )
    assert status == "done"
    again = await repair_flows.execute_run(
        lab.factory, run_id, lab.app.state.run_cache, deps_of(lab.app.state), 1000, now=now
    )
    assert again == "done"
    assert lab.env.scalar("SELECT count(*) FROM corrections") == 1
    assert lab.env.scalar("SELECT count(*) FROM repair_flow_runs") == 1

    # The same tick right after claims nothing: next_run_at is in the future.
    assert await repair_flows.fire_due_flows(lab.factory, now) == []


async def test_after_suite_flow_runs_after_a_suite(lab):
    """A flow that names a suite runs when a run of that suite succeeds; the run belongs to
    the flow's history with trigger `after_suite`."""
    async with lab.client() as c:
        suite = await c.post("/api/suites", json={"name": "nightly-suite", "dataset_id": lab.did})
        assert suite.status_code == 201, suite.text
        suite_id = suite.json()["id"]
        other_suite = await c.post("/api/suites", json={"name": "other-suite", "dataset_id": lab.did})
        assert other_suite.status_code == 201, other_suite.text
        made = await lab.flow(c, name="After suite", schedule=None, after_suite_id=suite_id)
        elsewhere = await lab.flow(
            c, name="After other", schedule=None, after_suite_id=other_suite.json()["id"]
        )
        r = await c.post(f"/api/suites/{suite_id}/runs")
        assert r.status_code == 202, r.text
        runs = lab.env.sql(
            "SELECT flow_id, trigger, status FROM repair_flow_runs ORDER BY created_at",
        )
        assert [(str(x.flow_id), x.trigger, x.status) for x in runs] == [
            (made["id"], "after_suite", "running")
        ]
        run_id = lab.env.scalar("SELECT id FROM repair_flow_runs WHERE flow_id = :f", f=uuid.UUID(made["id"]))
        status = await repair_flows.execute_run(
            lab.factory, run_id, lab.app.state.run_cache, deps_of(lab.app.state), 1000
        )
        assert status == "done"
        summary = lab.env.scalar("SELECT summary FROM repair_flow_runs WHERE id = :id", id=run_id)
        assert summary["approved"] == 1 and summary["failed"] == 0
        assert (
            lab.env.scalar(
                "SELECT count(*) FROM repair_flow_runs WHERE flow_id = :f", f=uuid.UUID(elsewhere["id"])
            )
            == 0
        )
