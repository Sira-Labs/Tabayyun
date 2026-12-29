"""The stale-run reaper leaves a run alone while its job waits for recovery (spec 091).

`tabayyun_reap_stale_runs(interval)` failed every run that had been `running` for longer
than the interval. Since spec 091 a run whose worker died is restarted when its job is put
back, and an age counted from the run's start cannot wait for that: a worker that dies late
in a run leaves a run that is already old. The function is replaced by
`tabayyun_reap_stale_runs(older_than interval, quiet_after interval DEFAULT '30 seconds')`:
by age as before, except a run whose job (the Procrastinate job with the lock `run:<id>`)

- is `todo`: it was put back and waits for a worker, which restarts the run; or
- is `doing` under a worker whose row is gone or whose last heartbeat is older than
  `quiet_after`: that worker is dead or cut off, and the recovery
  (`tabayyun.requeue_stalled_jobs`) puts the job back once the stall limit has passed.

- is `doing` again after it was put back (it counts an attempt) and was taken less than
  `older_than` ago: between a live worker taking the job and its claim of the run, the run
  still shows the dead worker's start. The restart resets that start, so from then on the
  run is young anyway; an execution that hangs is reaped once the job's start is that old.

`quiet_after` is not the stall limit (`TABAYYUN_WORKER_STALLED_AFTER_S`) but three
heartbeats, which is also the shortest stall limit: between a worker's death and the stall
limit its heartbeat is old but not yet stalled, and a reaper that counted such a worker as
alive would fail the run minutes before its job comes back. A worker that was only quiet
for a moment sends its next heartbeat, and its run is reaped by age at the next tick.

A run whose job is `doing` under a worker with a fresh heartbeat is reaped by age as before,
and so is a run without such a job (a job deferred before spec 091 carries no lock, and a
finished job says nothing). A worker of the release before this one calls the function with
one argument while both releases run, and gets the default.

The function stays `SECURITY DEFINER` and the owner's: it reads the Procrastinate tables as
their owner, and the app role still only executes it. A function with another signature is
another function, so the old one is dropped and the grants are made again.

The downgrade puts the function of 0016 back.

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-29 09:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REAPER_WAITING = """
CREATE FUNCTION tabayyun_reap_stale_runs(
    older_than interval, quiet_after interval DEFAULT interval '30 seconds'
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    reaped integer;
BEGIN
    WITH failed AS (
        UPDATE runs r SET status = 'failed', error = 'worker lost', finished_at = now()
         WHERE r.status = 'running' AND r.started_at < now() - older_than
           AND NOT EXISTS (
               SELECT 1
                 FROM procrastinate_jobs job
                 LEFT JOIN procrastinate_workers worker ON worker.id = job.worker_id
                WHERE job.lock = 'run:' || r.id::text
                  AND (job.status = 'todo'
                       OR (job.status = 'doing'
                           AND (worker.id IS NULL OR worker.last_heartbeat < now() - quiet_after))
                       OR (job.status = 'doing' AND job.attempts > 0
                           AND EXISTS (
                               SELECT 1 FROM procrastinate_events started
                                WHERE started.job_id = job.id AND started.type = 'started'
                                  AND started.at > now() - older_than))))
        RETURNING r.id, r.org_id, r.workspace_id),
    told AS (
        SELECT pg_notify('tabayyun_events', json_build_object(
                   'v', 1, 'type', 'run.completed', 'org_id', org_id, 'workspace_id', workspace_id,
                   'at', now(),
                   'data', json_build_object('run_id', id, 'status', 'failed', 'n_findings_new', 0)
               )::text)
          FROM failed)
    SELECT count(*)::integer INTO reaped FROM told;
    DELETE FROM uploads u USING runs r
     WHERE u.run_id = r.id AND r.status = 'failed' AND r.error = 'worker lost';
    RETURN reaped;
END
$$;
REVOKE ALL ON FUNCTION tabayyun_reap_stale_runs(interval, interval) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_reap_stale_runs(interval, interval) TO tabayyun_app;
"""

# The function of 0016, with the grants of 0004.
REAPER_BY_AGE = """
CREATE FUNCTION tabayyun_reap_stale_runs(older_than interval) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    reaped integer;
BEGIN
    WITH failed AS (
        UPDATE runs SET status = 'failed', error = 'worker lost', finished_at = now()
         WHERE status = 'running' AND started_at < now() - older_than
        RETURNING id, org_id, workspace_id),
    told AS (
        SELECT pg_notify('tabayyun_events', json_build_object(
                   'v', 1, 'type', 'run.completed', 'org_id', org_id, 'workspace_id', workspace_id,
                   'at', now(),
                   'data', json_build_object('run_id', id, 'status', 'failed', 'n_findings_new', 0)
               )::text)
          FROM failed)
    SELECT count(*)::integer INTO reaped FROM told;
    DELETE FROM uploads u USING runs r
     WHERE u.run_id = r.id AND r.status = 'failed' AND r.error = 'worker lost';
    RETURN reaped;
END
$$;
REVOKE ALL ON FUNCTION tabayyun_reap_stale_runs(interval) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tabayyun_reap_stale_runs(interval) TO tabayyun_app;
"""


def upgrade() -> None:
    """Replace the reaper by the one that leaves a run to the recovery of its job."""
    op.execute("DROP FUNCTION tabayyun_reap_stale_runs(interval)")
    op.execute(REAPER_WAITING)


def downgrade() -> None:
    """Put the reaper of 0016 back: by age alone."""
    op.execute("DROP FUNCTION tabayyun_reap_stale_runs(interval, interval)")
    op.execute(REAPER_BY_AGE)
