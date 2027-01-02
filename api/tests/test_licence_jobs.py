"""The worker's side of a licence (spec 095), without a database: the ticks of `reports` and
`repair_flows` skip their work and say so once a day, the daily `licence.expiring` line, and
nothing of either with licensing off."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from licence_support import Clock, Issuer, licensing
from tabayyun.jobs import names, runtime, tasks
from tabayyun.licence import Licensing


@pytest.fixture
def worker_licence(monkeypatch):
    """Give the worker's runtime a licence for one test; the skip memory starts empty."""

    def give(licensed: Licensing) -> None:
        monkeypatch.setattr(runtime, "_licence", licensed)

    monkeypatch.setattr(tasks, "_skip_logged", {})
    return give


def test_the_worker_reads_its_licence_from_the_settings_and_is_off_by_default(monkeypatch):
    monkeypatch.setattr(runtime, "_licence", None)
    for name in ("TABAYYUN_LICENCE_PUBLIC_KEYS", "TABAYYUN_LICENCE", "TABAYYUN_LICENCE_FILE"):
        monkeypatch.delenv(name, raising=False)
    found = runtime.licence()
    assert not found.on and found.status().state == "off"
    assert runtime.licence() is found
    # What a scan of a file-drop source asks is the same object.
    assert runtime.fetch_deps().licence is found


def test_a_tick_of_a_feature_runs_with_licensing_off_and_with_the_feature(worker_licence):
    issuer = Issuer()
    worker_licence(Licensing())
    with capture_logs() as logs:
        assert tasks.licensed("reports") and tasks.licensed("repair_flows")
    assert logs == []
    worker_licence(licensing(issuer, Clock(), text=issuer.issue(features=["reports"])))
    with capture_logs() as logs:
        assert tasks.licensed("reports") and not tasks.licensed("repair_flows")
    assert [(line["event"], line["feature"], line["state"]) for line in logs] == [
        ("licence.skipped", "repair_flows", "valid")
    ]


def test_a_skipped_tick_is_logged_once_a_day_not_every_minute(worker_licence, monkeypatch):
    issuer = Issuer()
    worker_licence(licensing(issuer, Clock(), text=issuer.issue()))
    now = datetime(2027, 3, 1, 23, 58, tzinfo=UTC)
    monkeypatch.setattr(tasks.runs_service, "utc_now", lambda: now)
    with capture_logs() as logs:
        for _ in range(3):
            assert not tasks.licensed("reports")
        assert not tasks.licensed("repair_flows")
    assert [(line["feature"], line["log_level"]) for line in logs] == [
        ("reports", "warning"),
        ("repair_flows", "warning"),
    ]
    # The next day: once more.
    now += timedelta(minutes=5)
    with capture_logs() as logs:
        assert not tasks.licensed("reports") and not tasks.licensed("reports")
    assert [line["feature"] for line in logs] == ["reports"]


async def test_the_ticks_ask_the_database_nothing_while_the_feature_is_off(worker_licence, monkeypatch):
    issuer = Issuer()
    worker_licence(licensing(issuer, Clock(), text=None))  # a key and no licence: `missing`

    def no_database() -> None:
        raise AssertionError("a skipped tick opened the database")

    monkeypatch.setattr(runtime, "session_factory", no_database)
    with capture_logs() as logs:
        await tasks.run_due_reports(0)
        await tasks.run_due_repair_flows(0)
        await tasks.run_due_reports(60)
    assert [(line["event"], line["feature"], line["state"]) for line in logs] == [
        ("licence.skipped", "reports", "missing"),
        ("licence.skipped", "repair_flows", "missing"),
    ]


async def test_a_run_is_given_the_licence_only_when_licensing_is_on(worker_licence, monkeypatch):
    """With licensing off the executor is called as before spec 095, without the argument;
    with it on, with the state at the job's start."""
    calls: list[dict] = []

    async def execute(factory, run_id, cache, fetch, alerts, plugins, **more):
        calls.append(more)

    monkeypatch.setattr(tasks.execution, "execute", execute)
    monkeypatch.setattr(tasks, "for_org", lambda factory, org: factory)
    for name in ("session_factory", "run_cache", "run_fetch", "plugin_deps"):
        monkeypatch.setattr(runtime, name, lambda: None)
    run_id = "3f0e1d2c-0000-4000-8000-000000000001"

    worker_licence(Licensing())
    await tasks.run_checks_job.func(run_id)
    assert calls == [{"restart": False}]

    issuer = Issuer()
    worker_licence(licensing(issuer, Clock(), text=issuer.issue(check_packs=["energy"])))
    await tasks.run_checks_job.func(run_id)
    assert set(calls[1]) == {"restart", "licence"}
    given = calls[1]["licence"]
    assert given.state == "valid" and given.allows_check("energy.pv.clipping")
    assert not given.allows_check("plugin.acme.drift")


async def test_licence_expiring_is_logged_in_the_last_30_days_and_in_grace(worker_licence):
    issuer = Issuer()
    clock = Clock()
    worker_licence(licensing(issuer, clock, text=issuer.issue()))
    with capture_logs() as logs:
        await tasks.licence_expiring(0)  # valid: nothing
        clock.advance(days=340)
        await tasks.licence_expiring(1)
        clock.advance(days=30)
        await tasks.licence_expiring(2)  # grace
        clock.advance(days=30)
        await tasks.licence_expiring(3)  # expired: the banner says it, this line does not
    assert logs == [
        {
            "event": "licence.expiring",
            "log_level": "warning",
            "state": "expiring",
            "id": "L-0001",
            "expires_at": "2028-01-01T12:00:00+00:00",
            "days_left": 25,
            "grace_days": 14,
            "tick": 1,
        },
        {
            "event": "licence.expiring",
            "log_level": "warning",
            "state": "grace",
            "id": "L-0001",
            "expires_at": "2028-01-01T12:00:00+00:00",
            "days_left": -5,
            "grace_days": 14,
            "tick": 2,
        },
    ]
    worker_licence(Licensing())
    with capture_logs() as logs:
        await tasks.licence_expiring(4)
    assert logs == []


def test_the_daily_task_is_periodic_on_the_maintenance_queue():
    task = tasks.licence_expiring
    assert (task.name, task.queue) == (names.LICENCE_EXPIRING_TASK, names.MAINTENANCE_QUEUE)
    periodic = {p.task.name: p.cron for p in tasks.app.periodic_registry.periodic_tasks.values()}
    assert periodic[names.LICENCE_EXPIRING_TASK] == "13 6 * * *"
