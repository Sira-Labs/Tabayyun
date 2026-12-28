"""Recovery of the jobs of a dead worker, and the watch on queues nobody serves (spec 091).

Every worker sends Procrastinate's heartbeat. `requeue_stalled` is what the periodic task
`tabayyun.requeue_stalled_jobs` does once a minute, on whichever worker serves the
`maintenance` queue:

1. every job in `doing` whose worker has sent no heartbeat for `stalled_after_s` seconds
   (or whose worker's row is gone) goes back to `todo`, with one more attempt counted, and
   `jobs.requeued` is logged;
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


async def requeue_stalled(app: App, *, stalled_after_s: float, unserved_after_s: float) -> Recovery:
    """One pass over the open app `app`: put the jobs of dead workers back, delete the dead
    workers' rows, and warn about queues whose oldest job has waited too long.

    Safe to run twice or on two workers at once: a job is put back by whichever pass reaches
    it first (the other finds it no longer `doing` and leaves it), and deleting a row that is
    gone deletes nothing.
    """
    done = Recovery()
    manager = app.job_manager
    for job in await manager.get_stalled_jobs(seconds_since_heartbeat=stalled_after_s):
        if job.id is None:
            continue
        try:
            await manager.retry_job(job)
        except exceptions.ConnectorException as exc:
            # Another pass put it back, or it ended, between the read and this call.
            log.info("jobs.requeue_skipped", job_id=job.id, task=job.task_name, error=type(exc).__name__)
            continue
        entry = Requeued(job_id=job.id, task=job.task_name, queue=job.queue, worker_id=job.worker_id)
        done.requeued.append(entry)
        log.warning(
            "jobs.requeued",
            task=entry.task,
            queue=entry.queue,
            job_id=entry.job_id,
            worker_id=entry.worker_id,
            attempts=job.attempts + 1,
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
