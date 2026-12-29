"""Workers on several nodes and queue partitions (spec 091), without a database: the
settings, the partition of a workspace, what a worker is started with, and what the api and
the worker must not import."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
import zlib
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import structlog
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from logs_support import configured
from tabayyun import jobs, logs
from tabayyun.jobs import __main__ as worker_main
from tabayyun.jobs import attempt, names, partitions, tasks
from tabayyun.services import runs as runs_service
from tabayyun.services.cache import cache_scheme
from tabayyun.settings import MAX_RUN_PARTITIONS, PARTITION_QUEUES, Settings, default_node_name

ENV = (
    "TABAYYUN_NODE_NAME",
    "TABAYYUN_WORKER_QUEUES",
    "TABAYYUN_RUN_PARTITIONS",
    "TABAYYUN_WORKER_STALLED_AFTER_S",
    "TABAYYUN_QUEUE_UNSERVED_AFTER_S",
    "TABAYYUN_PLUGIN_DIR",
    "TABAYYUN_ENV",
)


@pytest.fixture(autouse=True)
def plain_environment(monkeypatch):
    """Neither the developer's environment nor an `.env` file decides what a default is."""
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)


def test_the_node_name_defaults_to_the_host_and_is_validated(monkeypatch):
    monkeypatch.setattr("socket.gethostname", lambda: "worker-3.plant.example")
    assert Settings().node_name == "worker-3.plant.example"
    # A blank field of a deployment form is the default, not an error.
    assert Settings(node_name="  ").node_name == "worker-3.plant.example"
    assert Settings(node_name=" node_A-1.b ").node_name == "node_A-1.b"
    assert Settings(node_name="n" * 63).node_name == "n" * 63
    for bad in ("n" * 64, "node a", "node/a", "nöde", "a\nb", "node:1"):
        with pytest.raises(ValidationError):
            Settings(node_name=bad)
    monkeypatch.setenv("TABAYYUN_NODE_NAME", "from-env")
    assert Settings().node_name == "from-env"


def test_a_host_name_that_is_no_node_name_is_made_one(monkeypatch):
    monkeypatch.setattr("socket.gethostname", lambda: "Büro PC/7" + "x" * 80)
    name = default_node_name()
    assert name.startswith("B-ro-PC-7x") and len(name) == 63
    assert Settings().node_name == name
    monkeypatch.setattr("socket.gethostname", lambda: "")
    assert default_node_name() == "node"


def test_the_limits_of_partitions_and_the_recovery_settings():
    plain = Settings()
    assert (plain.run_partitions, plain.worker_stalled_after_s, plain.queue_unserved_after_s) == (1, 120, 900)
    assert Settings(run_partitions=16).run_partitions == 16
    assert (Settings(worker_stalled_after_s=30).worker_stalled_after_s, MAX_RUN_PARTITIONS) == (30, 16)
    for bad in (
        {"run_partitions": 0},
        {"run_partitions": 17},
        {"worker_stalled_after_s": 29},
        {"worker_stalled_after_s": 3601},
        {"queue_unserved_after_s": 0},
        {"worker_queues": "runs.16"},
        {"worker_queues": "runs.-1"},
        {"worker_queues": "runs.01"},
        {"worker_queues": "runs."},
        {"worker_queues": "mail.1"},
    ):
        with pytest.raises(ValidationError):
            Settings(**bad)


def test_served_queues_with_partitions():
    """`runs` is the unpartitioned queue and every partition, whatever the number of
    partitions; a worker that names partitions serves those and not `runs`."""
    assert PARTITION_QUEUES == tuple(f"runs.{k}" for k in range(16)) == names.PARTITION_QUEUES
    everything = ("runs", *PARTITION_QUEUES, "maintenance", "mail", "fetch")
    assert Settings().served_queues == everything
    assert Settings(run_partitions=4).served_queues == everything
    assert Settings(worker_queues="runs").served_queues == ("runs", *PARTITION_QUEUES)
    assert Settings(worker_queues="runs", run_partitions=4).served_queues == ("runs", *PARTITION_QUEUES)
    named = Settings(worker_queues="runs.1, runs.3")
    assert named.worker_queues == "runs.1,runs.3" and named.served_queues == ("runs.1", "runs.3")
    assert Settings(worker_queues="runs.15,mail,runs.15").served_queues == ("runs.15", "mail")
    # Naming a partition beside `runs` adds nothing and repeats nothing.
    assert Settings(worker_queues="runs.2,runs").served_queues == ("runs.2", "runs", *_without("runs.2"))
    assert Settings(worker_queues="maintenance,mail,fetch").served_queues == ("maintenance", "mail", "fetch")


def _without(queue: str) -> tuple[str, ...]:
    return tuple(q for q in PARTITION_QUEUES if q != queue)


def test_the_partition_of_a_workspace_is_stable_and_in_range():
    workspace = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
    for count in range(1, 17):
        k = partitions.partition_of(workspace, count)
        assert 0 <= k < count and k == partitions.partition_of(uuid.UUID(str(workspace)), count)
        assert k == zlib.crc32(workspace.bytes) % count
    assert partitions.partition_of(workspace, 1) == 0
    for bad in (0, 17, -1):
        with pytest.raises(ValueError, match="from 1 to 16"):
            partitions.partition_of(workspace, bad)


@pytest.mark.parametrize("count", [2, 4, 16])
def test_a_thousand_workspaces_use_every_partition(count):
    ids = [uuid.UUID(int=(n * 0x9E3779B97F4A7C15F39CC0605CEDC835) % 2**128) for n in range(1, 1001)]
    seen = [partitions.partition_of(i, count) for i in ids]
    assert set(seen) == set(range(count))
    # No partition is starved: each has at least half of an even share.
    assert min(seen.count(k) for k in range(count)) >= 1000 // count // 2


def test_the_queue_of_a_workspace(monkeypatch):
    workspace = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
    assert partitions.run_queue(workspace, 1) == "runs" == names.RUNS_QUEUE
    assert partitions.run_queue(workspace, 4) == f"runs.{zlib.crc32(workspace.bytes) % 4}"
    # Without a number it is the process's setting; one partition leaves every name as it was.
    monkeypatch.setattr(partitions, "get_settings", lambda: Settings(run_partitions=1))
    assert partitions.run_queue(workspace) == "runs"
    assert runs_service.queue_for(None, workspace) == "runs"
    monkeypatch.setattr(partitions, "get_settings", lambda: Settings(run_partitions=8))
    expected = f"runs.{zlib.crc32(workspace.bytes) % 8}"
    assert partitions.run_queue(workspace) == expected
    assert runs_service.queue_for(None, workspace) == runs_service.queue_for([], workspace) == expected
    # A run with a plugin check still goes to `plugins`; a caller without a workspace to `runs`.
    plugin = [{"check_id": "acme.flatline", "enabled": True, "plugin": "acme"}]
    monkeypatch.setattr(runs_service.plugins, "enabled_plugin_checks", lambda checks: checks)
    assert runs_service.queue_for(plugin, workspace) == "plugins"
    assert runs_service.queue_for(None) == "runs"


def test_the_defer_statement_takes_an_optional_lock():
    def params(given: dict[str, Any]) -> dict[str, Any]:
        return runs_service.DEFER_JOB_SQL.compile(dialect=postgresql.dialect()).construct_params(given)

    plain = params({"queue": "mail", "task": "t", "args": "{}"})
    assert plain["lock"] is None and plain["queue"] == "mail"
    run_id = uuid.UUID("00000000-0000-0000-0000-00000000aaaa")
    lock = runs_service.job_lock("run", run_id)
    assert lock == f"run:{run_id}"
    assert params({"queue": "runs", "task": "t", "args": "{}", "lock": lock})["lock"] == lock


def test_claimable_runs():
    assert runs_service.claimable("queued", restart=False) and runs_service.claimable("queued", restart=True)
    assert runs_service.claimable("running", restart=True)
    assert not runs_service.claimable("running", restart=False)
    for done in ("succeeded", "failed"):
        assert not runs_service.claimable(done, restart=True)


def test_the_reaper_waits_for_the_recovery_of_a_dead_workers_run():
    """A run left `running` by a dead worker is restarted when its job is put back, after the
    stall limit. The reaper fails a run only after that could have happened: 30 minutes, or
    the stall limit, its own interval of 10 minutes and a margin, whichever is longer."""
    assert runs_service.stale_after(120) == runs_service.STALE_AFTER == timedelta(minutes=30)
    assert runs_service.stale_after(30) == timedelta(minutes=30)
    assert runs_service.stale_after(900) == timedelta(minutes=30)
    assert runs_service.stale_after(901) > timedelta(minutes=30)
    longest = runs_service.stale_after(3600)
    assert longest == timedelta(minutes=75)
    assert longest >= timedelta(seconds=3600) + runs_service.REAP_INTERVAL + timedelta(minutes=1)


def test_what_a_worker_is_started_with():
    settings = Settings(node_name="node-b", worker_queues="runs.1,maintenance", worker_stalled_after_s=300)
    options = worker_main.worker_options(settings)
    assert options == {
        "queues": ["runs.1", "maintenance"],
        "name": "node-b",
        "concurrency": settings.worker_concurrency,
        "update_heartbeat_interval": 10.0,
        "stalled_worker_timeout": 300.0,
    }
    # Three heartbeats fit into the shortest time after which a worker counts as dead.
    assert worker_main.HEARTBEAT_INTERVAL_S * 3 <= 30


def test_the_scheme_of_the_cache_for_the_start_line():
    assert cache_scheme("s3://bucket/prefix") == "s3"
    assert cache_scheme("S3://bucket") == "s3"
    assert cache_scheme("file:///data/cache") == "file"
    assert cache_scheme("/data/cache") == cache_scheme("./data/cache") == "file"


def test_the_recovery_task_is_periodic_on_the_maintenance_queue():
    assert names.REQUEUE_STALLED_JOBS_TASK == "tabayyun.requeue_stalled_jobs"
    task = jobs.app.tasks[names.REQUEUE_STALLED_JOBS_TASK]
    assert (task.queue, task.retry_strategy) == ("maintenance", None)
    periodic = {p.task.name: p.cron for p in jobs.app.periodic_registry.periodic_tasks.values()}
    assert periodic[names.REQUEUE_STALLED_JOBS_TASK] == "* * * * *"
    assert tasks.requeue_stalled_jobs is task


async def test_a_task_learns_whether_its_job_ran_before():
    assert (attempt.attempts(), attempt.again()) == (0, False)
    seen: list[tuple[int, bool]] = []

    async def task() -> str:
        await asyncio.sleep(0)
        seen.append((attempt.attempts(), attempt.again()))
        return "done"

    def context(attempts: Any) -> Any:
        return SimpleNamespace(job=SimpleNamespace(attempts=attempts))

    assert await attempt.note_attempt(task, context(0), None) == "done"  # type: ignore[arg-type]
    await attempt.note_attempt(task, context(2), None)  # type: ignore[arg-type]
    assert seen == [(0, False), (2, True)]

    # The value ends with the job, also when the job raised.
    async def failing() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await attempt.note_attempt(failing, context(1), None)  # type: ignore[arg-type]
    assert (attempt.attempts(), attempt.again()) == (0, False)


def test_the_node_is_on_every_line_of_a_worker(capsys):
    with configured("json", service="worker", node="node-b"):
        structlog.get_logger("tabayyun.test").info("worker.start", queues=["runs"])
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (line["service"], line["node"], line["event"]) == ("worker", "node-b", "worker.start")
    assert list(line)[:5] == ["timestamp", "level", "event", "logger", "service"]
    assert list(line).index("node") < list(line).index("queues")
    with configured("json", service="api"):
        structlog.get_logger("tabayyun.test").info("api.start")
        assert "node" not in json.loads(capsys.readouterr().out.strip().splitlines()[-1])


async def test_job_lines_name_the_worker_that_ran_them(capsys):
    job = SimpleNamespace(id=7, task_name="tabayyun.run_checks", queueing_lock=None)

    async def task() -> None:
        structlog.get_logger("tabayyun.test").info("run.started")

    with configured("json", service="worker", node="node-b"):
        await logs.bind_job(task, SimpleNamespace(job=job), SimpleNamespace(worker_id=41))  # type: ignore[arg-type]
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (line["job_id"], line["worker_id"], line["node"]) == (7, 41, "node-b")


def test_the_api_and_the_worker_do_not_import_flight():
    """The Flight service is off unless its process is started: neither the api's nor the
    worker's module tree loads `pyarrow.flight`."""
    code = (
        "import sys\n"
        "import tabayyun.main, tabayyun.jobs, tabayyun.jobs.__main__\n"
        "import tabayyun.flight, tabayyun.flight.tickets, tabayyun.flight.service\n"
        "loaded = sorted(m for m in sys.modules if 'flight' in m and m.startswith('pyarrow'))\n"
        "assert not loaded, loaded\n"
        "import tabayyun.flight.server\n"
        "assert 'pyarrow.flight' in sys.modules\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
