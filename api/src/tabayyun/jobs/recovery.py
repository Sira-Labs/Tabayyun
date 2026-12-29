"""Recovery of the jobs of a dead worker, and the watch on queues nobody serves (spec 091).

Every worker sends Procrastinate's heartbeat. `requeue_stalled` is what the periodic task
`tabayyun.requeue_stalled_jobs` does once a minute, on whichever worker serves the
`maintenance` queue:

1. every job in `doing` whose worker has sent no heartbeat for `stalled_after_s` seconds
   (or whose worker's row is gone) goes back to `todo`, with one more attempt counted, and
   `jobs.requeued` is logged. Only the execution that was read is put back: a job that a
   live worker has taken again in the meantime is left alone;
2. the worker rows without a heartbeat for that long are deleted;
3. a queue whose oldest due job in `todo` has waited longer than `unserved_after_s` is
   logged as `queue.unserved`. Procrastinate does not record which queues a worker serves,
   so the age of the oldest job is all there is to go by: a queue that is served but
   overloaded for that long is named too.

Procrastinate's worker table holds an id and the heartbeat and no name, so a dead worker is
named by that id (`worker_id`); every line a job writes carries the `worker_id` and the
`node` of the worker that ran it (`logs.bind_job`), which is where the id leads to a node.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog
from procrastinate import exceptions

if TYPE_CHECKING:
    from procrastinate import App
    from procrastinate.jobs import Job

log = structlog.get_logger()

# The oldest wait per queue among the jobs that could run now: in `todo`, due, and not
# behind a job in `doing` that holds their lock (those wait for that job, not for a worker).
# A job waits since it last came to `todo`: when it was deferred, or put back for a retry.
OLDEST_WAITING_SQL = """
SELECT job.queue_name AS queue,
       EXTRACT(EPOCH FROM NOW() - MIN(GREATEST(waiting.since, COALESCE(job.scheduled_at, waiting.since))))
           AS oldest_s
  FROM procrastinate_jobs job
  JOIN LATERAL (
       SELECT MAX(event.at) AS since
         FROM procrastinate_events event
        WHERE event.job_id = job.id
          AND event.type IN ('deferred', 'deferred_for_retry', 'retried')
       ) waiting ON waiting.since IS NOT NULL
 WHERE job.status = 'todo'
   AND (job.scheduled_at IS NULL OR job.scheduled_at <= NOW())
   AND (job.lock IS NULL OR NOT EXISTS (
        SELECT 1 FROM procrastinate_jobs holder
         WHERE holder.lock = job.lock AND holder.status = 'doing'))
 GROUP BY job.queue_name
"""


@dataclass
class Requeued:
    """One job put back: what `jobs.requeued` says."""

    job_id: int
    task: str
    queue: str
    worker_id: int | None


@dataclass
class Recovery:
    """What one pass did: the jobs put back, the worker rows deleted, the queues that wait."""

    requeued: list[Requeued] = field(default_factory=list)
    pruned_workers: list[int] = field(default_factory=list)
    unserved: dict[str, float] = field(default_factory=dict)


# Put back exactly the execution the stalled read found: the job is still `doing`, under the
# same worker (or still without one) and with the same count of attempts. Between the read
# and this statement another pass may have put the job back and a live worker may have
# taken it again: that execution has another `worker_id` and one more attempt, matches
# nothing here and is left alone. `job_manager.retry_job` asks for the job's id and its
# status only, and would put the healthy execution back.
#
# What is set follows `procrastinate_retry_job_v2` of Procrastinate 3.12.0
# (`sql/schema.sql`): `todo`, one more attempt, `scheduled_at` now; a job whose abort was
# requested ends as `failed` instead, with its attempts unchanged. The `deferred_for_retry`
# (or `failed`) event is written by Procrastinate's own trigger on the status, as for its
# retry. Queue, priority and lock stay.
REQUEUE_SQL = """
UPDATE procrastinate_jobs
   SET status = CASE WHEN abort_requested THEN 'failed' ELSE 'todo' END::procrastinate_job_status,
       attempts = CASE WHEN abort_requested THEN attempts ELSE attempts + 1 END,
       scheduled_at = CASE WHEN abort_requested THEN scheduled_at ELSE NOW() END
 WHERE id = %(job_id)s
   AND status = 'doing'
   AND worker_id IS NOT DISTINCT FROM %(worker_id)s::bigint
   AND attempts = %(attempts)s
RETURNING id, status::text AS status
"""
# As `procrastinate_retry_job_v2` does when the job cannot wait in `todo` because another
# job with its queueing lock already does: it is closed as `failed`, with the attempt
# counted, so that it does not hold its lock for ever.
CLOSE_SQL = """
UPDATE procrastinate_jobs
   SET status = 'failed'::procrastinate_job_status, attempts = attempts + 1
 WHERE id = %(job_id)s
   AND status = 'doing'
   AND worker_id IS NOT DISTINCT FROM %(worker_id)s::bigint
   AND attempts = %(attempts)s
RETURNING id, status::text AS status
"""


async def _put_back(app: App, job: Job) -> str | None:
    """Put the execution of `job` that the stalled read found back: `todo`, or `failed`
    when Procrastinate's retry would close it. None when that execution is no longer the
    job's (it ended, or was put back and taken again meanwhile): nothing is changed then."""
    found = {"job_id": job.id, "worker_id": job.worker_id, "attempts": job.attempts}
    try:
        rows = await app.connector.execute_query_all_async(REQUEUE_SQL, **found)
    except exceptions.UniqueViolation:
        rows = await app.connector.execute_query_all_async(CLOSE_SQL, **found)
    return str(rows[0]["status"]) if rows else None


async def requeue_stalled(app: App, *, stalled_after_s: float, unserved_after_s: float) -> Recovery:
    """One pass over the open app `app`: put the jobs of dead workers back, delete the dead
    workers' rows, and warn about queues whose oldest job has waited too long.

    Safe to run twice or on two workers at once. A job is put back by one conditional
    statement that names the execution the read found (the job's id, `doing`, its worker and
    its attempts): whichever pass reaches it first changes it, and a later one matches no
    row, also when a live worker has taken the job again in between (`jobs.requeue_skipped`).
    Deleting a worker row that is gone deletes nothing.
    """
    done = Recovery()
    manager = app.job_manager
    for job in await manager.get_stalled_jobs(seconds_since_heartbeat=stalled_after_s):
        if job.id is None:
            continue
        status = await _put_back(app, job)
        if status is None:
            # It ended, or another pass put it back, between the read and the statement.
            log.info("jobs.requeue_skipped", job_id=job.id, task=job.task_name, worker_id=job.worker_id)
            continue
        entry = Requeued(job_id=job.id, task=job.task_name, queue=job.queue, worker_id=job.worker_id)
        done.requeued.append(entry)
        log.warning(
            "jobs.requeued",
            task=entry.task,
            queue=entry.queue,
            job_id=entry.job_id,
            worker_id=entry.worker_id,
            attempts=job.attempts + (0 if status == "failed" else 1),
            status=status,
        )
    done.pruned_workers = list(await manager.prune_stalled_workers(stalled_after_s))
    if done.pruned_workers:
        log.warning("workers.pruned", worker_ids=done.pruned_workers, stalled_after_s=stalled_after_s)
    for row in await app.connector.execute_query_all_async(OLDEST_WAITING_SQL):
        oldest_s = float(row["oldest_s"] or 0.0)
        if oldest_s > unserved_after_s:
            done.unserved[str(row["queue"])] = oldest_s
            log.warning("queue.unserved", queue=row["queue"], oldest_s=round(oldest_s))
    return done
