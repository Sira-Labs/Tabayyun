"""Workers on several nodes against the test database (spec 091): two workers share a queue
without running a job twice, a `runs` worker serves the partitions, the jobs of a dead
worker are put back and the worker pruned, a queue nobody serves is named, the jobs of one
object carry its lock and go to their workspace's partition, and what a second execution
of a task does."""

from __future__ import annotations

import asyncio
import uuid
import zlib
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from procrastinate import App, JobContext
from sqlalchemy import create_engine, text
from structlog.testing import capture_logs

from admin_support import ALICE
from db.test_admin_invitations import ADA, mail_settings
from db.test_corrections_api import HOUR
from db.test_fetch_window import DAY0
from db.test_fetch_window import Env as FetchEnv
from db.test_repair_flows import FlowLab
from tabayyun.db import for_org
from tabayyun.db.models import (
    DEFAULT_ORG_ID,
    DEFAULT_WORKSPACE_ID,
    Correction,
    PublishTarget,
    Run,
    Series,
    Source,
    SourceFetch,
)
from tabayyun.jobs import __main__ as worker_main
from tabayyun.jobs import attempt, make_app, partitions, recovery, runtime, tasks
from tabayyun.mail import SmtpConfig
from tabayyun.main import create_app
from tabayyun.routers.publishing import deps_of
from tabayyun.services import corrections, execution, fetches, publishing, repair_flows
from tabayyun.services import runs as runs_service
from tabayyun.services.admin import invitations
from tabayyun.settings import Settings
from tenancy import app_settings, org_session

EXECUTIONS = "spec091_executions"
JOBS = 40


@pytest.fixture
def executions(db_url, fresh_schema) -> Iterator[Any]:
    """A fresh schema and a table in which the test task writes one row per execution; a
    callable that reads it as `(n, worker, attempts)` rows."""
    fresh_schema("auto")
    engine = create_engine(db_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as owner:
        owner.execute(text(f"DROP TABLE IF EXISTS {EXECUTIONS}"))
        owner.execute(text(f"CREATE TABLE {EXECUTIONS} (n integer, worker text, attempts integer)"))
        owner.execute(text(f"GRANT SELECT, INSERT ON {EXECUTIONS} TO PUBLIC"))

    def sql(statement: str, **params: Any) -> list[Any]:
        with engine.connect() as conn:
            result = conn.execute(text(statement), params)
            return list(result.all()) if result.returns_rows else []

    yield sql
    with engine.connect() as owner:
        owner.execute(text(f"DROP TABLE IF EXISTS {EXECUTIONS}"))
    engine.dispose()


@pytest.fixture
async def queue(db_url, executions) -> AsyncIterator[App]:
    """The job app as the worker builds it, open on the test database, with one task that
    records its executions."""
    made = make_app(app_settings(db_url))

    @made.task(name="test.count", queue="runs", pass_context=True)
    async def count(context: JobContext, n: int) -> None:
        await context.app.connector.execute_query_async(
            f"INSERT INTO {EXECUTIONS} (n, worker, attempts) VALUES (%(n)s, %(worker)s, %(attempts)s)",
            n=n,
            worker=context.worker_name,
            attempts=attempt.attempts(),
        )
        # Long enough that neither worker empties the queue before the other has started.
        await asyncio.sleep(0.05)

    async with made.open_async():
        yield made


def worker(app: App, node: str, queues: str, **settings: Any) -> asyncio.Task[None]:
    """A worker as `python -m tabayyun.jobs` starts it for these settings, which ends when it
    finds no job."""
    options = worker_main.worker_options(Settings(node_name=node, worker_queues=queues, **settings))
    return asyncio.ensure_future(
        app.run_worker_async(**options, wait=False, install_signal_handlers=False, listen_notify=False)
    )


async def test_two_workers_share_a_queue_and_run_every_job_once(queue, executions):
    count = queue.tasks["test.count"]
    for n in range(JOBS):
        await count.defer_async(n=n)
    await asyncio.wait_for(
        asyncio.gather(
            worker(queue, "node-a", "runs", worker_concurrency=2),
            worker(queue, "node-b", "runs", worker_concurrency=2),
        ),
        timeout=120,
    )
    rows = executions(f"SELECT n, worker, attempts FROM {EXECUTIONS}")
    # Forty jobs, forty executions, each job once, and both nodes took part.
    assert sorted(r.n for r in rows) == list(range(JOBS))
    assert Counter(r.n for r in rows).most_common(1)[0][1] == 1
    assert {r.worker for r in rows} == {"node-a", "node-b"}
    assert {r.attempts for r in rows} == {0}
    states = executions("SELECT status::text AS status, count(*) AS n FROM procrastinate_jobs GROUP BY 1")
    assert [(s.status, s.n) for s in states] == [("succeeded", JOBS)]
    # Workers that stopped in order unregistered themselves.
    assert executions("SELECT count(*) AS n FROM procrastinate_workers")[0].n == 0


async def test_a_runs_worker_serves_every_partition_and_a_partition_worker_only_its_own(queue, executions):
    count = queue.tasks["test.count"]
    for n, name in enumerate(("runs", "runs.0", "runs.3", "runs.15", "maintenance")):
        await count.configure(queue=name).defer_async(n=n)
    # A worker that names partitions serves those and not `runs`.
    await asyncio.wait_for(worker(queue, "node-p", "runs.3"), timeout=60)
    assert [(r.n, r.worker) for r in executions(f"SELECT n, worker FROM {EXECUTIONS}")] == [(2, "node-p")]
    # A worker that serves `runs` leaves no run job behind, whatever the number of partitions.
    await asyncio.wait_for(worker(queue, "node-r", "runs", run_partitions=4), timeout=60)
    done = executions(f"SELECT n FROM {EXECUTIONS} WHERE worker = 'node-r' ORDER BY n")
    assert [r.n for r in done] == [0, 1, 3]
    left = executions("SELECT queue_name FROM procrastinate_jobs WHERE status = 'todo'")
    assert [r.queue_name for r in left] == ["maintenance"]


async def taken(app: App, n: int, executions: Any, *, heartbeat_s: int, **configure: Any) -> tuple[int, int]:
    """A job in `doing` under a worker row of its own whose last heartbeat is `heartbeat_s`
    old: the worker's id and the job's."""
    worker_id = await app.job_manager.register_worker()
    job_id = await app.tasks["test.count"].configure(**configure).defer_async(n=n)
    job = await app.job_manager.fetch_job(queues=[configure.get("queue", "runs")], worker_id=worker_id)
    assert job is not None and job.id == job_id
    executions(
        "UPDATE procrastinate_workers SET last_heartbeat = now() - make_interval(secs => :s) WHERE id = :id",
        s=heartbeat_s,
        id=worker_id,
    )
    return worker_id, job_id


def job_row(executions: Any, job_id: int) -> Any:
    [row] = executions(
        "SELECT status::text AS status, attempts, worker_id, queue_name, lock FROM procrastinate_jobs "
        "WHERE id = :id",
        id=job_id,
    )
    return row


async def test_a_stalled_job_is_put_back_and_its_worker_pruned(queue, executions):
    """A job whose worker sent no heartbeat for longer than the limit goes back to `todo`
    with one more attempt, the worker's row is deleted, and another worker runs the job; a
    job of a worker that is alive is left alone."""
    dead, lost = await taken(queue, 1, executions, heartbeat_s=600, queue="runs.2", lock="run:lost")
    alive, kept = await taken(queue, 2, executions, heartbeat_s=20)
    behind = await queue.tasks["test.count"].configure(queue="runs.2", lock="run:lost").defer_async(n=3)
    with capture_logs() as logged:
        done = await recovery.requeue_stalled(queue, stalled_after_s=120, unserved_after_s=900)
    assert [(r.job_id, r.task, r.queue, r.worker_id) for r in done.requeued] == [
        (lost, "test.count", "runs.2", dead)
    ]
    assert done.pruned_workers == [dead] and done.unserved == {}
    [line] = [e for e in logged if e["event"] == "jobs.requeued"]
    assert (line["task"], line["queue"], line["job_id"], line["worker_id"], line["attempts"]) == (
        "test.count",
        "runs.2",
        lost,
        dead,
        1,
    )
    assert [e["worker_ids"] for e in logged if e["event"] == "workers.pruned"] == [[dead]]
    back = job_row(executions, lost)
    assert (back.status, back.attempts, back.queue_name, back.lock) == ("todo", 1, "runs.2", "run:lost")
    assert [r.id for r in executions("SELECT id FROM procrastinate_workers")] == [alive]
    assert job_row(executions, kept).status == "doing"

    # A second pass finds nothing to do.
    again = await recovery.requeue_stalled(queue, stalled_after_s=120, unserved_after_s=900)
    assert (again.requeued, again.pruned_workers) == ([], [])

    # Another worker runs it, and the task can tell that it is a second execution. The job
    # deferred behind it under the same lock is not taken beside it: the worker, which ends
    # when it finds no job it may take, ends with that one still waiting.
    await asyncio.wait_for(worker(queue, "node-b", "runs", worker_concurrency=2), timeout=60)
    rows = executions(f"SELECT n, worker, attempts FROM {EXECUTIONS} ORDER BY n")
    assert [(r.n, r.worker, r.attempts) for r in rows] == [(1, "node-b", 1)]
    assert (job_row(executions, lost).status, job_row(executions, behind).status) == ("succeeded", "todo")
    await asyncio.wait_for(worker(queue, "node-c", "runs.2"), timeout=60)
    rows = executions(f"SELECT n, worker, attempts FROM {EXECUTIONS} ORDER BY n")
    assert [(r.n, r.worker, r.attempts) for r in rows] == [(1, "node-b", 1), (3, "node-c", 0)]
    assert job_row(executions, kept).status == "doing"


async def test_a_job_taken_again_by_a_live_worker_is_not_put_back_a_second_time(queue, executions):
    """Two passes overlap: both read the job under its dead worker, the first puts it back, a
    live worker takes it, and then the second pass acts on what it read. It must leave the
    healthy execution alone: the requeue names the worker and the attempts it read."""
    dead, lost = await taken(queue, 1, executions, heartbeat_s=600)
    [snapshot] = await queue.job_manager.get_stalled_jobs(seconds_since_heartbeat=120)
    assert (snapshot.id, snapshot.worker_id, snapshot.attempts) == (lost, dead, 0)
    first = await recovery.requeue_stalled(queue, stalled_after_s=120, unserved_after_s=900)
    assert [r.job_id for r in first.requeued] == [lost]
    # A live worker takes the job that was put back.
    alive = await queue.job_manager.register_worker()
    again = await queue.job_manager.fetch_job(queues=["runs"], worker_id=alive)
    assert again is not None and (again.id, again.attempts) == (lost, 1)
    events = "SELECT type::text AS type FROM procrastinate_events WHERE job_id = :id ORDER BY id"
    before = [e.type for e in executions(events, id=lost)]
    # (`scheduled` is written by a trigger of its own when the job is put back as due now.)
    assert [e for e in before if e != "scheduled"] == ["deferred", "started", "deferred_for_retry", "started"]

    # The second pass still holds the first read.
    async def stale_read(**_: Any) -> list[Any]:
        return [snapshot]

    original = queue.job_manager.get_stalled_jobs
    queue.job_manager.get_stalled_jobs = stale_read  # type: ignore[method-assign]
    try:
        with capture_logs() as logged:
            second = await recovery.requeue_stalled(queue, stalled_after_s=120, unserved_after_s=900)
    finally:
        queue.job_manager.get_stalled_jobs = original  # type: ignore[method-assign]
    assert second.requeued == []
    assert [(e["job_id"], e["worker_id"]) for e in logged if e["event"] == "jobs.requeue_skipped"] == [
        (lost, dead)
    ]
    row = job_row(executions, lost)
    assert (row.status, row.attempts, row.worker_id) == ("doing", 1, alive)
    assert [e.type for e in executions(events, id=lost)] == before
    # Procrastinate's own retry, which asks for the id and the status only, would have put
    # the healthy execution back: the reason the recovery does not use it.
    await queue.job_manager.retry_job(snapshot)
    assert job_row(executions, lost).status == "todo"


async def test_the_requeue_counts_and_records_as_procrastinates_retry(queue, executions):
    """What the conditional requeue writes is what `procrastinate_retry_job_v2` writes: one
    more attempt, due now, the `deferred_for_retry` event; a job whose abort was requested is
    closed as `failed` with its attempts unchanged."""
    _, ours = await taken(queue, 1, executions, heartbeat_s=600, lock="run:a")
    _, theirs = await taken(queue, 2, executions, heartbeat_s=600, lock="run:b")
    _, aborting = await taken(queue, 3, executions, heartbeat_s=600)
    executions("UPDATE procrastinate_jobs SET abort_requested = true WHERE id = :id", id=aborting)
    stalled = {j.id: j for j in await queue.job_manager.get_stalled_jobs(seconds_since_heartbeat=120)}
    await queue.job_manager.retry_job(stalled[theirs])
    done = await recovery.requeue_stalled(queue, stalled_after_s=120, unserved_after_s=900)
    assert sorted(r.job_id for r in done.requeued) == [ours, aborting]
    state = (
        "SELECT status::text AS status, attempts, priority, queue_name, lock, abort_requested, "
        "scheduled_at IS NOT NULL AND scheduled_at <= now() AS due FROM procrastinate_jobs WHERE id = :id"
    )
    [mine], [procrastinates] = executions(state, id=ours), executions(state, id=theirs)
    assert tuple(mine)[:4] == tuple(procrastinates)[:4] == ("todo", 1, 0, "runs")
    assert (mine.lock, procrastinates.lock, mine.due, procrastinates.due) == ("run:a", "run:b", True, True)
    events = "SELECT type::text AS type FROM procrastinate_events WHERE job_id = :id ORDER BY id"

    def kinds(job_id: int) -> list[str]:
        # `scheduled` is written by a trigger of its own, in the same statement.
        return sorted(e.type for e in executions(events, id=job_id))

    assert kinds(ours) == kinds(theirs) and "deferred_for_retry" in kinds(ours)
    [closed] = executions(state, id=aborting)
    assert (closed.status, closed.attempts) == ("failed", 0) and "failed" in kinds(aborting)


async def test_a_job_whose_worker_row_is_gone_is_put_back(queue, executions):
    """Procrastinate prunes dead workers when a worker starts: a job left `doing` without a
    worker is stalled whatever the limit."""
    dead, lost = await taken(queue, 1, executions, heartbeat_s=600)
    executions("DELETE FROM procrastinate_workers WHERE id = :id", id=dead)
    done = await recovery.requeue_stalled(queue, stalled_after_s=3600, unserved_after_s=900)
    assert [(r.job_id, r.worker_id) for r in done.requeued] == [(lost, None)]
    assert job_row(executions, lost).status == "todo"


async def test_a_worker_prunes_at_its_start_only_what_is_dead_by_the_setting(queue, executions):
    """A worker that starts deletes stalled workers itself. It uses the deployment's limit,
    not Procrastinate's 30 seconds, so a worker quiet for a minute keeps its jobs."""
    quiet, kept = await taken(queue, 1, executions, heartbeat_s=60)
    await asyncio.wait_for(worker(queue, "node-b", "mail", worker_stalled_after_s=120), timeout=60)
    assert [r.id for r in executions("SELECT id FROM procrastinate_workers")] == [quiet]
    assert (job_row(executions, kept).status, job_row(executions, kept).worker_id) == ("doing", quiet)


async def test_a_queue_nobody_serves_is_named_by_the_age_of_its_oldest_job(queue, executions):
    count = queue.tasks["test.count"]
    old = await count.configure(queue="runs.7").defer_async(n=1)
    await count.configure(queue="runs.7").defer_async(n=2)
    fresh = await count.configure(queue="fetch").defer_async(n=3)
    later = await count.configure(queue="mail", schedule_in={"hours": 1}).defer_async(n=4)
    # Waiting behind a running job that holds its lock is no sign of a queue without a worker.
    _, holder = await taken(queue, 5, executions, heartbeat_s=1, queue="maintenance", lock="baselines")
    blocked = await count.configure(queue="maintenance", lock="baselines").defer_async(n=6)
    for job_id in (old, later, blocked, holder):
        executions(
            "UPDATE procrastinate_events SET at = now() - interval '20 minutes' WHERE job_id = :id", id=job_id
        )
    with capture_logs() as logged:
        done = await recovery.requeue_stalled(queue, stalled_after_s=120, unserved_after_s=900)
    assert list(done.unserved) == ["runs.7"] and 1190 <= done.unserved["runs.7"] <= 1300
    [line] = [e for e in logged if e["event"] == "queue.unserved"]
    assert line["queue"] == "runs.7" and 1190 <= line["oldest_s"] <= 1300 and line["log_level"] == "warning"
    assert job_row(executions, fresh).status == "todo"
    # A shorter limit names the young queue too; the scheduled and the blocked job never count.
    sooner = await recovery.requeue_stalled(queue, stalled_after_s=120, unserved_after_s=0)
    assert sorted(sooner.unserved) == ["fetch", "runs.7"]


# What a second execution of a task does


DAY = datetime(2026, 1, 1, tzinfo=UTC)
CSV = (
    "ts,value\n" + "".join(f"{(DAY + timedelta(hours=h)).isoformat()},{h % 7}\n" for h in range(48))
).encode()


@pytest.fixture
async def lab(admin_env, tmp_path) -> FlowLab:
    made = FlowLab(admin_env, tmp_path)
    async with made.client() as owner:
        made.sid = await made.upload(owner)
        made.did = await made.dataset(owner)
    made.env.sql("DELETE FROM procrastinate_jobs")
    return made


def partitioned(monkeypatch, count: int) -> None:
    """`TABAYYUN_RUN_PARTITIONS` of this process."""
    monkeypatch.setattr(partitions, "get_settings", lambda: Settings(run_partitions=count))


def stored(lab: FlowLab, run_id: str) -> tuple[Any, ...]:
    """Everything a run stored, to compare before and after a second execution."""
    run = lab.env.sql(
        "SELECT status, started_at, finished_at, stats, error FROM runs WHERE id = :id", id=uuid.UUID(run_id)
    )
    counts = [
        lab.env.scalar(f"SELECT count(*) FROM {table} WHERE run_id = :id", id=uuid.UUID(run_id))  # noqa: S608
        for table in ("scores", "metrics")
    ]
    findings = lab.env.sql("SELECT id, status, last_run_id, occurrences FROM findings ORDER BY id")
    return (tuple(run[0]), counts, [tuple(f) for f in findings], lab.coverage())


async def queued_upload(client, name: str) -> str:
    r = await client.post("/api/runs", files={"file": ("f.csv", CSV, "text/csv")}, data={"series_id": name})
    assert r.status_code == 202 and r.json()["status"] == "queued", r.text
    return str(r.json()["id"])


async def test_a_run_job_executed_again(lab, monkeypatch):
    """A finished run is left alone by a second execution; a run left `running` by a dead
    worker starts from the beginning, but only for a job that was put back."""
    async with lab.client(inline_jobs=False) as c:
        run_id = await queued_upload(c, "again")
        [job] = lab.env.sql("SELECT queue_name, task_name, lock, args FROM procrastinate_jobs")
        assert (job.queue_name, job.task_name) == ("runs", "tabayyun.run_checks")
        assert job.lock == f"run:{run_id}"
        cache = lab.app.state.run_cache
        await execution.execute(lab.factory, uuid.UUID(run_id), cache)
        first = stored(lab, run_id)
        assert first[0][0] == "succeeded" and first[1][0] == 1
        # The same job again, as a first execution and as one put back: nothing changes.
        with capture_logs() as logged:
            await execution.execute(lab.factory, uuid.UUID(run_id), cache)
            await execution.execute(lab.factory, uuid.UUID(run_id), cache, restart=True)
        assert stored(lab, run_id) == first
        assert [e["status"] for e in logged if e["event"] == "run.skipped"] == ["succeeded", "succeeded"]

        # A worker died while it ran the next one: the run stays `running`.
        lost = await queued_upload(c, "lost")
        lab.env.sql(
            "UPDATE runs SET status = 'running', started_at = now() - interval '5 minutes' WHERE id = :id",
            id=uuid.UUID(lost),
        )
        await execution.execute(lab.factory, uuid.UUID(lost), cache)
        assert stored(lab, lost)[0][0] == "running"
        with capture_logs() as logged:
            await execution.execute(lab.factory, uuid.UUID(lost), cache, restart=True)
        done = stored(lab, lost)
        assert done[0][0] == "succeeded" and done[1][0] == 1
        assert [e["event"] for e in logged if e["event"] in ("run.restarted", "run.finished")] == [
            "run.restarted",
            "run.finished",
        ]
        # It started again from the beginning, with a start time of its own.
        assert done[0][1] > datetime.now(UTC) - timedelta(minutes=1)
        # And once more after that: nothing.
        await execution.execute(lab.factory, uuid.UUID(lost), cache, restart=True)
        assert stored(lab, lost) == done


async def test_the_task_restarts_only_a_job_that_was_attempted_before(lab, monkeypatch):
    """`run_checks` hands the job's history to the executor: `attempt.again()`."""
    seen: list[bool] = []

    async def execute(factory, run_id, cache, fetch, alerts, plugins, *, restart):
        seen.append(restart)

    monkeypatch.setattr(execution, "execute", execute)
    for name in ("session_factory", "run_cache", "run_fetch", "plugin_deps"):
        monkeypatch.setattr(runtime, name, lambda: lab.app.state.session_factory)

    async def job() -> None:
        await tasks.run_checks_job.func(str(uuid.uuid4()), org_id=str(DEFAULT_ORG_ID))

    def context(attempts: int) -> Any:
        return type("Context", (), {"job": type("Job", (), {"attempts": attempts})()})()

    await job()
    await attempt.note_attempt(job, context(0), None)  # type: ignore[arg-type]
    await attempt.note_attempt(job, context(1), None)  # type: ignore[arg-type]
    assert seen == [False, False, True]


async def test_jobs_carry_the_lock_of_their_object_and_go_to_their_workspaces_partition(lab, monkeypatch):
    partitioned(monkeypatch, 4)
    partition = f"runs.{zlib.crc32(DEFAULT_WORKSPACE_ID.bytes) % 4}"
    assert partitions.run_queue(DEFAULT_WORKSPACE_ID) == partition
    jobs = "SELECT queue_name, task_name, lock FROM procrastinate_jobs ORDER BY id"
    async with lab.client() as inline:
        target = await lab.target(inline)
        computed = await lab.propose(inline, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
    async with lab.client(inline_jobs=False) as c:
        # Runs of one workspace always land on the same partition, uploads and dataset runs.
        first, second = await queued_upload(c, "p1"), await queued_upload(c, "p2")
        r = await c.post("/api/runs", json={"dataset_id": lab.did})
        assert r.status_code == 202, r.text
        dataset_run = r.json()["id"]
        assert [tuple(j) for j in lab.env.sql(jobs)] == [
            (partition, "tabayyun.run_checks", f"run:{run}") for run in (first, second, dataset_run)
        ]
        lab.env.sql("DELETE FROM procrastinate_jobs")

        # The computation of a correction, and what follows its approval.
        proposed = await lab.propose(c, "mask", 30, 32, expect="proposed")
        assert (await c.post(f"/api/corrections/{computed['id']}/approve")).status_code == 200
        r = await c.post(f"/api/series/{lab.sid}/publish", json={"target_id": target})
        assert r.status_code == 202, r.text
        publication = r.json()["id"]
        assert [tuple(j) for j in lab.env.sql(jobs)] == [
            (partition, "tabayyun.apply_repair", f"correction:{proposed['id']}"),
            (partition, "tabayyun.rescore_corrected", f"rescore:{lab.sid}"),
            (partition, "tabayyun.publish_correction", f"correction:{computed['id']}"),
            (partition, "tabayyun.publish_series", f"publication:{publication}"),
        ]
        lab.env.sql("DELETE FROM procrastinate_jobs")

        # A repair flow's run.
        flow = await lab.flow(c, name="Partitioned")
        r = await c.post(f"/api/repair-flows/{flow['id']}/run")
        assert r.status_code == 202, r.text
        [job] = lab.env.sql(jobs)
        assert tuple(job) == (partition, "tabayyun.run_repair_flow", f"flow_run:{r.json()['id']}")

    # With one partition every name is as it was.
    lab.env.sql("DELETE FROM procrastinate_jobs")
    partitioned(monkeypatch, 1)
    async with lab.client(inline_jobs=False) as c:
        await queued_upload(c, "p3")
        await lab.propose(c, "mask", 40, 42, expect="proposed")
        assert [j.queue_name for j in lab.env.sql(jobs)] == ["runs", "runs"]


async def test_a_correction_whose_job_runs_again_fails_instead_of_writing_its_layer_twice(lab):
    cache = lab.app.state.run_cache
    async with lab.client(inline_jobs=False) as c:
        made = await lab.propose(c, "mask", 20, 22, expect="proposed")
    correction_id = uuid.UUID(made["id"])
    # The job was put back: the dead worker may have written the layer already.
    await corrections.compute(lab.factory, correction_id, cache, 1000, again=True)
    [row] = lab.env.sql("SELECT status, error FROM corrections WHERE id = :id", id=correction_id)
    assert (row.status, row.error) == ("failed", corrections.WORKER_LOST)
    # A correction that is finished is left alone, by either kind of execution.
    async with lab.client() as inline:
        done = await lab.propose(inline, "mask", 24, 26)
    before = lab.env.sql("SELECT status, stats, computed_at FROM corrections ORDER BY version")
    ranges = lab.env.scalar("SELECT count(*) FROM corrected_ranges")
    await corrections.compute(lab.factory, uuid.UUID(done["id"]), cache, 1000, again=True)
    await corrections.compute(lab.factory, uuid.UUID(done["id"]), cache, 1000)
    await corrections.compute(lab.factory, correction_id, cache, 1000)
    assert lab.env.sql("SELECT status, stats, computed_at FROM corrections ORDER BY version") == before
    assert lab.env.scalar("SELECT count(*) FROM corrected_ranges") == ranges


async def test_a_flow_run_whose_job_runs_again_ends_as_worker_lost(lab):
    async with lab.client() as c:
        flow = await lab.flow(c, name="Lost")
    flow_id = uuid.UUID(flow["id"])
    lab.env.sql(
        "UPDATE repair_flows SET next_run_at = now() - interval '1 minute' WHERE id = :id", id=flow_id
    )
    assert await repair_flows.fire_due_flows(lab.factory, datetime.now(UTC)) == [flow_id]
    run_id = lab.env.scalar("SELECT id FROM repair_flow_runs WHERE flow_id = :f", f=flow_id)
    state = lab.app.state
    again = await repair_flows.execute_run(
        lab.factory, run_id, state.run_cache, deps_of(state), 1000, again=True
    )
    assert again == "failed"
    [row] = lab.env.sql("SELECT status, error, finished_at FROM repair_flow_runs WHERE id = :id", id=run_id)
    assert (row.status, row.error) == ("failed", runs_service.WORKER_LOST) and row.finished_at is not None
    # It was not run a second time: the steps proposed nothing.
    assert lab.env.scalar("SELECT count(*) FROM corrections") == 0
    # A run that ended is left as it ended, by either kind of execution.
    for flag in (True, False):
        status = await repair_flows.execute_run(
            lab.factory, run_id, state.run_cache, deps_of(state), 1000, again=flag
        )
        assert status == "failed"
    assert lab.env.scalar("SELECT count(*) FROM corrections") == 0


async def test_publish_correction_run_again_makes_no_publication_twice(lab):
    async with lab.client() as c:
        first_target = await lab.target(c, "one", "one")
        made = await lab.propose(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
    correction_id = uuid.UUID(made["id"])
    async with lab.client(inline_jobs=False) as queued:
        assert (await queued.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
    deps = deps_of(lab.app.state)
    rows = "SELECT id, target_id, status FROM publications ORDER BY created_at, id"
    # The first execution was lost after it had stored its queued publication.
    async with org_session(lab.app) as session, session.begin():
        series = await session.get(Series, uuid.UUID(lab.sid))
        target = await session.get(PublishTarget, uuid.UUID(first_target))
        left = await publishing.request(
            session, series, target, user_id=None, defer=False, correction_id=correction_id
        )
    async with lab.client() as c:
        second_target = await lab.target(c, "two", "two")
    done = await publishing.publish_correction(lab.factory, correction_id, deps, again=True)
    # The publication the dead worker left is done now, and the target without one gets one.
    after = lab.env.sql(rows)
    assert done[0] == left.id and len(done) == 2
    assert sorted((str(r.target_id), r.status) for r in after) == sorted(
        [(first_target, "published"), (second_target, "published")]
    )
    assert (lab.root / str(DEFAULT_WORKSPACE_ID) / "one" / f"{lab.sid}.parquet").is_file()
    # Run yet again, everything is finished: nothing is made and nothing is written.
    assert await publishing.publish_correction(lab.factory, correction_id, deps, again=True) == []
    assert lab.env.sql(rows) == after


@pytest.fixture
async def fetch_env(db_url, fresh_schema, tmp_path) -> AsyncIterator[FetchEnv]:
    """The fetch tests' app with one synthetic source's helpers, on a fresh schema."""
    fresh_schema("auto")
    app = create_app(app_settings(db_url, cache_url=str(tmp_path)))
    yield FetchEnv(app)
    await app.state.engine.dispose()


async def test_a_fetch_left_running_goes_on_when_its_job_runs_again(fetch_env: FetchEnv):
    source_id, (flow, _level) = await fetch_env.source()
    fetch_id = await fetch_env.fetch(source_id)
    done = await fetch_env.run(fetch_id)
    assert done is not None and done.status == "succeeded"
    # A finished fetch is left alone by a second execution of either kind.
    assert await fetch_env.run(fetch_id) is None and await fetch_env.run(fetch_id, resume=True) is None

    # A worker died in the middle of the next day's fetch: its row stays `running`.
    lost = await fetch_env.fetch(source_id, start=DAY0 + timedelta(days=1), end=DAY0 + timedelta(days=2))
    async with fetch_env.factory() as session, session.begin():
        row = await session.get(SourceFetch, lost)
        row.status = "running"
    assert await fetch_env.run(lost) is None
    assert (await fetch_env.row(SourceFetch, lost)).status == "running"
    resumed = await fetch_env.run(lost, resume=True)
    assert resumed is not None and resumed.status == "succeeded" and resumed.rows > 0
    assert (await fetch_env.row(SourceFetch, lost)).status == "succeeded"
    assert len(await fetch_env.covered(flow)) >= 1
    # The other jobs of a source take a row left `running` the same way.
    async with fetch_env.factory() as session, session.begin():
        source = await session.get(Source, source_id)
        now = fetch_env.now
        check = await fetches.create_fetch(
            session, source, trigger="check", start=now, end=now, status="running"
        )
    assert await fetches.execute_task(fetch_env.factory, fetch_env.deps, check.id) is None
    checked = await fetches.execute_task(fetch_env.factory, fetch_env.deps, check.id, resume=True)
    assert checked is not None and checked.status == "succeeded"


async def test_an_invitation_email_is_not_sent_again_by_a_job_that_runs_again(admin_env, smtp):
    async with admin_env.client(ALICE, inline_jobs=False, **mail_settings(smtp)) as alice:
        created = (await alice.post("/api/admin/invitations", json={"email": ADA})).json()
    factory = for_org(admin_env.apps[-1].state.session_factory, DEFAULT_ORG_ID)
    config = SmtpConfig(
        host=smtp.host, port=smtp.port, starttls=False, username=None, password=None, sender="t@example.org"
    )
    invitation = uuid.UUID(created["id"])

    async def deliver() -> None:
        await invitations.deliver(
            factory, config, invitation, public_url=None, final_attempt=False, again=True
        )

    # A job that was attempted before and whose email is still `queued` (a retry, or a worker
    # that died before the send was recorded) sends it.
    await deliver()
    assert len(smtp.messages) == 1 and admin_env.scalar("SELECT email_status FROM invitations") == "sent"
    # Put back once more after that, it sends nothing.
    await deliver()
    assert len(smtp.messages) == 1


def job_of(lab: FlowLab, run_id: str) -> int:
    return int(lab.env.scalar("SELECT id FROM procrastinate_jobs WHERE lock = :lock", lock=f"run:{run_id}"))


def under_worker(lab: FlowLab, run_id: str, *, started_min: int, heartbeat_s: int | None) -> int:
    """The run as a worker left it: `running` since `started_min` minutes, its job `doing`
    under a worker whose last heartbeat is `heartbeat_s` old (None: the worker's row is gone).
    Returns the job's id."""
    job_id = job_of(lab, run_id)
    worker_id = lab.env.scalar("INSERT INTO procrastinate_workers DEFAULT VALUES RETURNING id")
    lab.env.sql(
        "UPDATE procrastinate_jobs SET status = 'doing', worker_id = :w WHERE id = :id",
        w=worker_id,
        id=job_id,
    )
    lab.env.sql(
        "UPDATE runs SET status = 'running', started_at = now() - make_interval(mins => :m) WHERE id = :id",
        m=started_min,
        id=uuid.UUID(run_id),
    )
    if heartbeat_s is None:
        lab.env.sql("DELETE FROM procrastinate_workers WHERE id = :w", w=worker_id)
    else:
        lab.env.sql(
            "UPDATE procrastinate_workers SET last_heartbeat = now() - make_interval(secs => :s) "
            "WHERE id = :w",
            s=heartbeat_s,
            w=worker_id,
        )
    return job_id


async def test_the_reaper_never_fails_a_run_whose_job_waits_for_recovery_or_restart(lab, db_url):
    """A worker takes a run and dies 25 minutes into it. With a stall limit of 30 minutes its
    job comes back at minute 55; the reaper's tick at minute 50 finds a run older than its 30
    minutes. It must leave it: the job is `doing` under a worker that has gone quiet, then
    `todo`, and the restart finishes the run."""
    cache = lab.app.state.run_cache
    plain = lab.app.state.session_factory
    async with lab.client(inline_jobs=False) as c:
        lost, live, old = [await queued_upload(c, name) for name in ("lost", "live", "old")]
        gone, waiting = await queued_upload(c, "gone"), await queued_upload(c, "waiting")
    # Minute 50: the worker of `lost` sent its last heartbeat 25 minutes ago, which is not
    # yet the stall limit; the worker row of `gone` was pruned already.
    job = under_worker(lab, lost, started_min=50, heartbeat_s=25 * 60)
    under_worker(lab, gone, started_min=50, heartbeat_s=None)
    # A run just as old whose worker is alive, and one whose job carries no lock (deferred
    # before spec 091), are reaped by age as before.
    under_worker(lab, live, started_min=50, heartbeat_s=5)
    unlocked = under_worker(lab, old, started_min=50, heartbeat_s=25 * 60)
    lab.env.sql("UPDATE procrastinate_jobs SET lock = NULL WHERE id = :id", id=unlocked)
    # `waiting`: its job was put back and no worker has taken it yet.
    lab.env.sql(
        "UPDATE runs SET status = 'running', started_at = now() - interval '50 minutes' WHERE id = :id",
        id=uuid.UUID(waiting),
    )
    assert await runs_service.reap_stale_runs(plain) == 2
    states = {
        name: stored(lab, run)[0][0] for name, run in (("lost", lost), ("gone", gone), ("waiting", waiting))
    }
    assert states == {"lost": "running", "gone": "running", "waiting": "running"}
    for run in (live, old):
        assert (stored(lab, run)[0][0], stored(lab, run)[0][4]) == ("failed", runs_service.WORKER_LOST)

    # Minute 55: the recovery puts the job back (stall limit 30 minutes) ...
    queue = make_app(app_settings(db_url))
    async with queue.open_async():
        lab.env.sql("UPDATE procrastinate_workers SET last_heartbeat = last_heartbeat - interval '5 minutes'")
        done = await recovery.requeue_stalled(queue, stalled_after_s=1800, unserved_after_s=86_400)
    assert job in [r.job_id for r in done.requeued]
    # ... a reaper tick in between still leaves the run, whose job is `todo` now ...
    assert await runs_service.reap_stale_runs(plain) == 0
    assert stored(lab, lost)[0][0] == "running"
    # ... a live worker takes the job: until it claims the run, the run still shows the dead
    # worker's start, and a tick in that moment leaves it too ...
    lab.env.sql(
        "UPDATE procrastinate_jobs SET status = 'doing', worker_id = "
        "(SELECT id FROM procrastinate_workers ORDER BY last_heartbeat DESC LIMIT 1) WHERE id = :id",
        id=job,
    )
    lab.env.sql("UPDATE procrastinate_workers SET last_heartbeat = now()")
    assert await runs_service.reap_stale_runs(plain) == 0
    assert stored(lab, lost)[0][0] == "running"
    # ... and the second execution restarts the run, which succeeds.
    await execution.execute(lab.factory, uuid.UUID(lost), cache, restart=True)
    assert stored(lab, lost)[0][0] == "succeeded"
    # A worker that was only quiet and sends its heartbeat again holds a run that is reaped
    # by age at the next tick, as any live worker's.
    # (Its job was put back above and counts an attempt; it holds the job since the run's
    # start, not since a moment ago, which would be the restart the reaper waits for.)
    held = under_worker(lab, gone, started_min=50, heartbeat_s=2)
    lab.env.sql(
        "UPDATE procrastinate_events SET at = now() - interval '50 minutes' WHERE job_id = :id", id=held
    )
    assert await runs_service.reap_stale_runs(plain) == 1
    assert stored(lab, gone)[0][0] == "failed"
    # A young run is nobody's business.
    under_worker(lab, waiting, started_min=5, heartbeat_s=2)
    assert await runs_service.reap_stale_runs(plain) == 0


async def test_an_execution_that_read_an_older_state_cannot_take_a_finished_run(lab, monkeypatch):
    """A first execution was stalled after it had read the run and decided to take it; a
    second one restarted the run and finished it. When the first one goes on, its claim is a
    conditional statement and matches nothing: the run stays `succeeded` and nothing is
    stored a second time. Both executors."""
    cache = lab.app.state.run_cache
    async with lab.client(inline_jobs=False) as c:
        upload = await queued_upload(c, "raced")
        r = await c.post("/api/runs", json={"dataset_id": lab.did})
        assert r.status_code == 202, r.text
        dataset = r.json()["id"]
    for run_id in (upload, dataset):
        await execution.execute(lab.factory, uuid.UUID(run_id), cache)
        assert stored(lab, run_id)[0][0] == "succeeded"
    before = {run_id: stored(lab, run_id) for run_id in (upload, dataset)}
    # What the stalled execution decided on the state it read then: it may take the run.
    monkeypatch.setattr(runs_service, "claimable", lambda status, *, restart: True)
    for run_id in (upload, dataset):
        for restart in (False, True):
            with capture_logs() as logged:
                await execution.execute(lab.factory, uuid.UUID(run_id), cache, restart=restart)
            assert [e["status"] for e in logged if e["event"] == "run.skipped"] == [
                "changed since it was read"
            ]
    assert {run_id: stored(lab, run_id) for run_id in (upload, dataset)} == before
    # The claim itself: from `queued` always, from `running` only for a restart.
    async with lab.client(inline_jobs=False) as c:
        fresh = uuid.UUID(await queued_upload(c, "claimed"))
    async with lab.factory() as session, session.begin():
        run = await session.get(Run, fresh)
        assert await runs_service.claim(session, run, restart=False) and run.status == "running"
        assert not await runs_service.claim(session, run, restart=False)
        assert await runs_service.claim(session, run, restart=True)


async def test_a_first_execution_that_goes_on_late_makes_no_second_set_of_publications(lab):
    """The first execution of `publish_correction` was stalled before it made anything; the
    job was put back and the second execution published. When the first goes on (it is no
    execution that runs `again`), it reads the publications that exist and makes none."""
    async with lab.client() as c:
        one, two = await lab.target(c, "one", "one"), await lab.target(c, "two", "two")
        made = await lab.propose(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
    correction_id = uuid.UUID(made["id"])
    async with lab.client(inline_jobs=False) as queued:
        assert (await queued.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
    deps = deps_of(lab.app.state)
    rows = "SELECT id, target_id, status FROM publications ORDER BY created_at, id"
    second = await publishing.publish_correction(lab.factory, correction_id, deps, again=True)
    assert len(second) == 2
    after = lab.env.sql(rows)
    assert sorted((str(r.target_id), r.status) for r in after) == sorted(
        [(one, "published"), (two, "published")]
    )
    # The first execution, late.
    assert await publishing.publish_correction(lab.factory, correction_id, deps) == []
    assert lab.env.sql(rows) == after
    # A first execution does not take over a publication that is queued for another job.
    async with lab.client() as c:
        three = await lab.target(c, "three", "three")
    async with org_session(lab.app) as session, session.begin():
        series = await session.get(Series, uuid.UUID(lab.sid))
        target = await session.get(PublishTarget, uuid.UUID(three))
        by_hand = await publishing.request(
            session, series, target, user_id=None, defer=False, correction_id=correction_id
        )
    assert await publishing.publish_correction(lab.factory, correction_id, deps) == []
    assert lab.env.scalar("SELECT status FROM publications WHERE id = :id", id=by_hand.id) == "queued"
    assert await publishing.publish_correction(lab.factory, correction_id, deps, again=True) == [by_hand.id]


async def test_a_requeued_publish_correction_waits_for_the_first_executions_commit(lab):
    """The first execution has made its publications and not committed yet (its worker only
    seemed dead) when the job is put back. The second execution waits for the correction's
    row and then finds the first one's publication: the target gets no second one."""
    async with lab.client() as c:
        target_id = await lab.target(c, "one", "one")
        made = await lab.propose(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
    correction_id = uuid.UUID(made["id"])
    async with lab.client(inline_jobs=False) as queued:
        assert (await queued.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
    deps = deps_of(lab.app.state)
    first = lab.factory()
    await first.begin()
    try:
        # The first execution's creating transaction, as `publish_correction` opens it.
        correction = await first.get(Correction, correction_id, with_for_update=True)
        assert correction is not None
        series = await first.get(Series, uuid.UUID(lab.sid))
        target = await first.get(PublishTarget, uuid.UUID(target_id))
        mine = await publishing.request(
            first, series, target, user_id=None, defer=False, correction_id=correction_id
        )
        second = asyncio.ensure_future(
            publishing.publish_correction(lab.factory, correction_id, deps, again=True)
        )
        # It cannot pass the row lock while the first transaction is open.
        waited, _ = await asyncio.wait([second], timeout=1.0)
        assert not waited
        assert lab.env.scalar("SELECT count(*) FROM publications") == 0
        await first.commit()
    finally:
        await first.close()
    done = await asyncio.wait_for(second, timeout=60)
    assert done == [mine.id]
    rows = lab.env.sql("SELECT id, target_id, status FROM publications")
    assert [(r.id, str(r.target_id), r.status) for r in rows] == [(mine.id, target_id, "published")]
