"""Whether the job that runs now has run before (spec 091).

A task of ours that is not retried runs once, unless `requeue_stalled_jobs` puts its job
back because the worker that had it died: Procrastinate counts that as one more attempt.
Such a job finds its object in the state the dead worker left it in, which a first
execution never sees (a run `running`, a fetch `running`), and the task has to know that it
is the second one to take it from there. The worker middleware `note_attempt` keeps the
job's attempts for the task; code that is not a job (inline jobs, a test that calls the
task's function) reads zero.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from procrastinate import JobContext
    from procrastinate.worker import Worker

_attempts: ContextVar[int] = ContextVar("tabayyun_job_attempts", default=0)


def attempts() -> int:
    """How often the job that runs now was attempted before; 0 outside a job."""
    return _attempts.get()


def again() -> bool:
    """Whether the job that runs now was attempted before: after a retry of its task's own,
    or after its worker died and the job was queued again."""
    return _attempts.get() > 0


async def note_attempt(call_next: Callable[[], Awaitable[Any]], context: JobContext, worker: Worker) -> Any:
    """Procrastinate worker middleware: the job's attempts, for `again()`. A job runs in a
    task of its own, so the value ends with it."""
    token = _attempts.set(int(context.job.attempts or 0))
    try:
        return await call_next()
    finally:
        _attempts.reset(token)
