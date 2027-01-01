"""Retention of the audit log (spec 094, ADR-0041) against PostgreSQL as the app login: the
purge function of migration 0046 with its floor and its tenant check, what the app role may
still not do, and the daily task with its `audit.purged` event."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from structlog.testing import capture_logs

from admin_support import ORG_B
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.jobs import tasks
from tabayyun.services.admin import retention
from tabayyun.settings import Settings
from tenancy import app_url

INSUFFICIENT_PRIVILEGE = "42501"
INVALID_PARAMETER = "22023"
PURGE = "SELECT tabayyun_purge_audit_events(:org, now() - make_interval(days => :days))"


def seed(env, org: uuid.UUID, days_ago: float, action: str = "team.created") -> uuid.UUID:
    """One event of `org` made `days_ago` days ago, written as the owner."""
    event_id = uuid.uuid4()
    env.sql(
        "INSERT INTO audit_events (id, org_id, action, target_type, target_id, created_at) "
        "VALUES (:id, :org, :action, 'team', 'x', now() - make_interval(secs => :secs))",
        id=event_id,
        org=org,
        action=action,
        secs=days_ago * 86400,
    )
    return event_id


def ids(env, org: uuid.UUID | None = None) -> set[uuid.UUID]:
    rows = env.sql("SELECT id, org_id FROM audit_events")
    return {r.id for r in rows if org is None or r.org_id == org}


def purge_events(env) -> set[uuid.UUID]:
    return {e.id for e in env.events(retention.PURGED)}


@pytest.fixture
def app_conn(db_url, admin_env):
    """A connection as the app login, one transaction per `begin()`."""
    engine = create_engine(app_url(db_url))
    with engine.connect() as conn:
        yield conn
    engine.dispose()


def in_org(conn, org: uuid.UUID) -> None:
    conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(org)})


def sqlstate(error: pytest.ExceptionInfo[DBAPIError]) -> str | None:
    return getattr(error.value.orig, "sqlstate", None)


@pytest.fixture
def factory(admin_env):
    """The app's plain session factory (the app login, no org): what the task starts from."""
    admin_env.client()
    return admin_env.apps[0].state.session_factory


def test_the_app_role_cannot_delete_update_or_truncate(admin_env, app_conn):
    """Migration 0046 grants nothing on the table: a row leaves it through the function only."""
    seed(admin_env, DEFAULT_ORG_ID, 400)
    for statement in (
        "DELETE FROM audit_events",
        "UPDATE audit_events SET action = 'x'",
        "TRUNCATE audit_events",
    ):
        with app_conn.begin():
            in_org(app_conn, DEFAULT_ORG_ID)
            with pytest.raises(DBAPIError) as refused:
                app_conn.execute(text(statement))
            assert sqlstate(refused) == INSUFFICIENT_PRIVILEGE, statement
            app_conn.rollback()
    assert len(ids(admin_env)) == 1


def test_the_function_is_the_owners_with_a_pinned_path_and_no_public_execute(admin_env):
    """`SECURITY DEFINER`, owned by the role that migrated, `search_path` pinned, EXECUTE for
    the app role and not for PUBLIC; the same for the function that names the orgs."""
    for name in ("tabayyun_purge_audit_events", "tabayyun_orgs_with_audit_before"):
        [row] = admin_env.sql(
            "SELECT p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner) = current_user AS own, "
            "       has_function_privilege('tabayyun_app', p.oid, 'EXECUTE') AS app, "
            "       has_function_privilege('public', p.oid, 'EXECUTE') AS public "
            "  FROM pg_proc p WHERE p.proname = :name",
            name=name,
        )
        assert (row.prosecdef, row.own, row.app, row.public) == (True, True, True, False), name
        assert row.proconfig == ["search_path=public, pg_temp"], name


def test_the_floor_holds_in_the_database(admin_env, app_conn):
    """A cutoff younger than 90 days is refused whatever the caller says; exactly 90 days is
    taken, and removes what is older and nothing younger."""
    old = seed(admin_env, DEFAULT_ORG_ID, 91)
    young = seed(admin_env, DEFAULT_ORG_ID, 89)
    for days in (0, 1, 89):
        with app_conn.begin():
            in_org(app_conn, DEFAULT_ORG_ID)
            with pytest.raises(DBAPIError) as refused:
                app_conn.execute(text(PURGE), {"org": DEFAULT_ORG_ID, "days": days})
            assert sqlstate(refused) == INVALID_PARAMETER, days
            app_conn.rollback()
    # A cutoff in the future, as a hostile caller would name it.
    with app_conn.begin():
        in_org(app_conn, DEFAULT_ORG_ID)
        with pytest.raises(DBAPIError) as refused:
            app_conn.execute(
                text("SELECT tabayyun_purge_audit_events(:org, 'infinity')"), {"org": DEFAULT_ORG_ID}
            )
        assert sqlstate(refused) == INVALID_PARAMETER
        app_conn.rollback()
    assert ids(admin_env) == {old, young}
    with app_conn.begin():
        in_org(app_conn, DEFAULT_ORG_ID)
        removed = app_conn.execute(text(PURGE), {"org": DEFAULT_ORG_ID, "days": 90}).scalar_one()
    assert removed == 1 and ids(admin_env) - purge_events(admin_env) == {young}


def test_the_function_purges_its_own_org_only(admin_env, app_conn):
    """The function runs as the table's owner, past row-level security, so it filters by org
    itself: one org's purge leaves another's rows, and a session cannot purge an org that is
    not its tenant context (or any org without one)."""
    ours = seed(admin_env, DEFAULT_ORG_ID, 400)
    theirs = seed(admin_env, ORG_B, 400)
    for context in (DEFAULT_ORG_ID, None):
        with app_conn.begin():
            if context is not None:
                in_org(app_conn, context)
            with pytest.raises(DBAPIError) as refused:
                app_conn.execute(text(PURGE), {"org": ORG_B, "days": 90})
            assert sqlstate(refused) == INSUFFICIENT_PRIVILEGE
            app_conn.rollback()
    # Neither argument may be null.
    nulls = "SELECT tabayyun_purge_audit_events(CAST(:org AS uuid), CAST(:before AS timestamptz))"
    for org, before in ((None, "2000-01-01T00:00:00Z"), (str(DEFAULT_ORG_ID), None)):
        with app_conn.begin():
            in_org(app_conn, DEFAULT_ORG_ID)
            with pytest.raises(DBAPIError) as refused:
                app_conn.execute(text(nulls), {"org": org, "before": before})
            assert sqlstate(refused) == INVALID_PARAMETER
            app_conn.rollback()
    assert ids(admin_env) == {ours, theirs}
    with app_conn.begin():
        in_org(app_conn, DEFAULT_ORG_ID)
        assert app_conn.execute(text(PURGE), {"org": DEFAULT_ORG_ID, "days": 90}).scalar_one() == 1
    assert ids(admin_env) - purge_events(admin_env) == {theirs}
    assert [e.org_id for e in admin_env.events(retention.PURGED)] == [DEFAULT_ORG_ID]


async def test_the_purge_removes_by_age_per_org_and_writes_its_event(admin_env, factory):
    """Events older than the retention go, younger ones stay, in every org; each org that
    lost any gets one `audit.purged` event from the system, and a second run does nothing."""
    gone = {seed(admin_env, DEFAULT_ORG_ID, d) for d in (120, 365, 100.5)}
    kept = {seed(admin_env, DEFAULT_ORG_ID, d) for d in (99.5, 1, 0)}
    gone_b, kept_b = seed(admin_env, ORG_B, 101), seed(admin_env, ORG_B, 99)
    done = await retention.purge(factory, 100)
    assert done == retention.Purged(orgs=2, removed=4, failed=0)
    assert not ids(admin_env) & (gone | {gone_b}) and kept | {kept_b} <= ids(admin_env)
    events = admin_env.events(retention.PURGED)
    assert sorted((e.org_id, e.details["removed"]) for e in events) == [(DEFAULT_ORG_ID, 3), (ORG_B, 1)]
    for event in events:
        assert (event.actor_user_id, event.target_type, event.target_id) == (None, "org", str(event.org_id))
        assert set(event.details) == {"removed", "older_than", "retention_days"}
        assert event.details["retention_days"] == 100
        [age] = admin_env.sql(
            "SELECT extract(epoch FROM now() - CAST(:before AS timestamptz)) / 86400 AS days",
            before=event.details["older_than"],
        )
        assert 100 <= float(age.days) < 100.01
        assert event.details["older_than"].endswith("Z") and "T" in event.details["older_than"]
    before = ids(admin_env)
    assert await retention.purge(factory, 100) == retention.Purged()
    assert ids(admin_env) == before


async def test_a_purge_event_is_purged_in_its_turn(admin_env, factory):
    """`audit.purged` is an event like any other: an old one goes with the next purge."""
    old = seed(admin_env, DEFAULT_ORG_ID, 200, action=retention.PURGED)
    assert (await retention.purge(factory, 90)).removed == 1
    [event] = admin_env.events()
    assert event.id != old and event.action == retention.PURGED


def test_the_purge_and_its_event_commit_together(admin_env, app_conn):
    """The function writes `audit.purged` in the statement that removes the events, also
    when it is called directly: rolled back, the events are back and there is no purge
    event; committed, both are done. A call that removes nothing writes nothing."""
    old = seed(admin_env, DEFAULT_ORG_ID, 400)
    with app_conn.begin() as transaction:
        in_org(app_conn, DEFAULT_ORG_ID)
        assert app_conn.execute(text(PURGE), {"org": DEFAULT_ORG_ID, "days": 90}).scalar_one() == 1
        inside = app_conn.execute(text("SELECT action FROM audit_events")).scalars().all()
        assert inside == [retention.PURGED]
        transaction.rollback()
    assert ids(admin_env) == {old} and not admin_env.events(retention.PURGED)
    with app_conn.begin():
        in_org(app_conn, DEFAULT_ORG_ID)
        assert app_conn.execute(text(PURGE), {"org": DEFAULT_ORG_ID, "days": 90}).scalar_one() == 1
    [event] = admin_env.events()
    assert (event.action, event.actor_user_id, event.details["removed"]) == (retention.PURGED, None, 1)
    with app_conn.begin():
        in_org(app_conn, DEFAULT_ORG_ID)
        assert app_conn.execute(text(PURGE), {"org": DEFAULT_ORG_ID, "days": 90}).scalar_one() == 0
    assert [e.id for e in admin_env.events()] == [event.id]


async def test_one_org_that_fails_is_counted_and_the_others_still_run(admin_env, factory, monkeypatch):
    """A purge that does not commit for one org is logged and counted; the other org is
    purged, and the next run makes up for the first."""
    ours, theirs = seed(admin_env, DEFAULT_ORG_ID, 400), seed(admin_env, ORG_B, 400)
    purge_org = retention.purge_org

    async def failing_for_the_default_org(factory, org_id, days):
        if org_id == DEFAULT_ORG_ID:
            raise OperationalError("SELECT", {}, Exception("connection lost"))
        return await purge_org(factory, org_id, days)

    monkeypatch.setattr(retention, "purge_org", failing_for_the_default_org)
    with capture_logs() as logs:
        done = await retention.purge(factory, 90)
    assert done == retention.Purged(orgs=2, removed=1, failed=1)
    assert ours in ids(admin_env) and theirs not in ids(admin_env)
    assert [e.org_id for e in admin_env.events(retention.PURGED)] == [ORG_B]
    [failure] = [e for e in logs if e["event"] == "audit.purge_failed"]
    assert failure["org_id"] == str(DEFAULT_ORG_ID)
    monkeypatch.undo()
    assert await retention.purge(factory, 90) == retention.Purged(orgs=1, removed=1, failed=0)
    assert ours not in ids(admin_env)


async def test_the_task_does_nothing_at_zero_and_purges_otherwise(admin_env, factory, monkeypatch):
    """With the setting at 0 the task asks the database nothing; with a period it purges and
    logs `audit.purge_done`."""
    old = seed(admin_env, DEFAULT_ORG_ID, 400)

    def no_database():
        raise AssertionError("the task opened a session at retention 0")

    monkeypatch.setattr(tasks, "get_settings", lambda: Settings(env="test", audit_retention_days=0))
    monkeypatch.setattr(tasks.runtime, "session_factory", no_database)
    with capture_logs() as logs:
        await tasks.purge_audit_events.func(0)
    assert ids(admin_env) == {old} and logs == []

    monkeypatch.setattr(tasks, "get_settings", lambda: Settings(env="test", audit_retention_days=365))
    monkeypatch.setattr(tasks.runtime, "session_factory", lambda: factory)
    with capture_logs() as logs:
        await tasks.purge_audit_events.func(7)
    [done] = [e for e in logs if e["event"] == "audit.purge_done"]
    assert (done["orgs"], done["removed"], done["failed"], done["tick"]) == (1, 1, 0, 7)
    assert [e.action for e in admin_env.events()] == [retention.PURGED]


def test_the_task_is_daily_on_the_maintenance_queue():
    """Once a day, on the maintenance queue, never retried."""
    from tabayyun.jobs import app as jobs_app
    from tabayyun.jobs.names import PURGE_AUDIT_EVENTS_TASK

    assert PURGE_AUDIT_EVENTS_TASK == "tabayyun.purge_audit_events"
    task = jobs_app.tasks[PURGE_AUDIT_EVENTS_TASK]
    assert (task.queue, task.retry_strategy) == ("maintenance", None)
    periodic = {p.task.name: p.cron for p in jobs_app.periodic_registry.periodic_tasks.values()}
    assert periodic[PURGE_AUDIT_EVENTS_TASK] == "47 3 * * *"
