"""Structured logs (spec 055): one line per event, on stdout, for the api, the worker and the
Flight service.

`configure()` routes structlog's events and the standard `logging` records of libraries
(uvicorn, Procrastinate, Alembic, `warnings`, asyncio) through one renderer, so that every line
has the same keys: `timestamp` (UTC, milliseconds, `Z`), `level`, `event`, `logger`, `service`,
`commit` when the build has one, `node` in a worker and in the Flight service (spec 091),
`request_id` or `job_id` when there is one, then the event's own fields. In the `json` format
a line is one JSON object and an exception is its `exception` field; `console` shows the same
fields for a person.

The id of a request is bound to the context of its task (`request_log.RequestLogMiddleware`);
a job deferred while it is bound carries it (`job_trace`, read back by `bind_job` in the
worker), so one id joins the lines of a request and of the jobs it started.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, TextIO

import structlog
from sqlalchemy import Text, bindparam
from structlog.types import EventDict, Processor, WrappedLogger

if TYPE_CHECKING:
    from procrastinate import JobContext
    from procrastinate.worker import Worker

Service = Literal["api", "worker", "flight"]
Format = Literal["json", "console"]

LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}
# The keys every line starts with, in this order; the event's own fields follow.
HEAD_KEYS = ("timestamp", "level", "event", "logger", "service", "commit", "node", "request_id", "job_id")
# Our own loggers (structlog names a logger after the module that logs; the worker's entry
# point is `__main__`) and the libraries whose informational lines belong in the output.
OWN_LOGGERS = ("tabayyun", "__main__")
# Of Alembic only the migrations themselves ("Running upgrade 0028 -> 0029"): its plugin
# set-up says the same nine lines at every start.
LIBRARY_LOGGERS = ("uvicorn", "uvicorn.error", "procrastinate", "alembic.runtime.migration")
# Loggers uvicorn gives handlers of its own before it imports the app.
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
ACCESS_LOGGER = "uvicorn.access"
# The commit of an image built without one (`api/Dockerfile`).
NO_COMMIT = "unknown"

REQUEST_ID_HEADER = "X-Request-ID"
# What a client may name its request: long enough to be findable, and nothing that could
# break a log line, a header or a search.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")
# A deferred job names the request it came from in Procrastinate's `queueing_lock`:
# `req:<request id>:<random>`. The column is the one free text field a job has besides its
# arguments; a worker of a release before this one ignores it, where an argument it does not
# know would fail the job. The random part keeps the values of two waiting jobs apart, since
# Procrastinate allows one waiting job per queueing lock.
_JOB_TRACE = re.compile(r"req:([A-Za-z0-9._-]{8,64}):[0-9a-f]{32}")


def request_id_from(header: str | None) -> str:
    """The id of a request: the client's `X-Request-ID` when it is well-formed (8 to 64
    characters of `[A-Za-z0-9._-]`), otherwise a new UUID. Never the client's text as sent
    when it is anything else."""
    if header is not None and _REQUEST_ID.fullmatch(header):
        return header
    return str(uuid.uuid4())


def current_request_id() -> str | None:
    """The id of the request (or of the request that deferred the job) this code runs for."""
    found = structlog.contextvars.get_contextvars().get("request_id")
    return found if isinstance(found, str) else None


def job_trace() -> str | None:
    """The `queueing_lock` of a job deferred now: it names the current request, or is null
    when there is none (a periodic job, a script)."""
    request_id = current_request_id()
    if request_id is None or not _REQUEST_ID.fullmatch(request_id):
        return None
    return f"req:{request_id}:{uuid.uuid4().hex}"


# The `:trace` parameter of the SQL that defers a job (`services.runs.DEFER_JOB_SQL` and its
# kin): filled in when the statement runs, so no caller has to pass the request along.
JOB_TRACE = bindparam("trace", callable_=job_trace, type_=Text)


def request_id_of_job(queueing_lock: object) -> str | None:
    """The request id a job's `queueing_lock` names (see `job_trace`), or None."""
    if not isinstance(queueing_lock, str):
        return None
    found = _JOB_TRACE.fullmatch(queueing_lock)
    return found.group(1) if found else None


async def bind_job(call_next: Callable[[], Awaitable[Any]], context: JobContext, worker: Worker) -> Any:
    """Procrastinate worker middleware: the job's id, its task and the id of the request that
    deferred it are on every line the job writes, and so is Procrastinate's id of the worker
    that runs it (spec 091: `jobs.requeued` names a dead worker by that id, and these lines
    say which node it was). A job runs in a task of its own, so the binding ends with it."""
    job = context.job
    fields: dict[str, Any] = {"job_id": job.id, "task": job.task_name}
    worker_id = getattr(worker, "worker_id", None)
    if worker_id is not None:
        fields["worker_id"] = worker_id
    request_id = request_id_of_job(job.queueing_lock)
    if request_id is not None:
        fields["request_id"] = request_id
    with structlog.contextvars.bound_contextvars(**fields):
        return await call_next()


def _timestamp(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """UTC, ISO 8601 with milliseconds and `Z`."""
    now = datetime.now(UTC).isoformat(timespec="milliseconds")
    event_dict["timestamp"] = now.replace("+00:00", "Z")
    return event_dict


def _library_fields(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """What a library's record says besides its message. Procrastinate's lines about a job
    (started, ended) are written outside `bind_job`: they name the job in the record's
    `extra`, from which the same `job_id`, `task` and `request_id` are read. Other extras are
    left out: nobody has looked at what they hold."""
    record = event_dict.get("_record")
    if not isinstance(record, logging.LogRecord) or event_dict.get("_from_structlog"):
        return event_dict
    action = getattr(record, "action", None)
    if isinstance(action, str):
        event_dict.setdefault("action", action)
    job = getattr(record, "job", None)
    if isinstance(job, dict):
        if job.get("id") is not None:
            event_dict.setdefault("job_id", job["id"])
        for key, name in (("task_name", "task"), ("queue", "queue"), ("attempts", "attempts")):
            if job.get(key) is not None:
                event_dict.setdefault(name, job[key])
        request_id = request_id_of_job(job.get("queueing_lock"))
        if request_id is not None:
            event_dict.setdefault("request_id", request_id)
    worker = getattr(record, "worker", None)
    if isinstance(worker, dict) and worker.get("worker_id") is not None:
        event_dict.setdefault("worker_id", worker["worker_id"])
    duration = getattr(record, "duration", None)
    if isinstance(duration, int | float):
        event_dict.setdefault("duration_ms", round(duration * 1000))
    return event_dict


class _Static:
    """Adds what is the same on every line of a process: the service, the commit of the
    build when it has one, and the node's name when the process has one (spec 091)."""

    def __init__(self, service: Service, commit: str | None, node: str | None = None) -> None:
        self.fields: dict[str, str] = {"service": service}
        if commit and commit != NO_COMMIT:
            self.fields["commit"] = commit
        if node:
            self.fields["node"] = node

    def __call__(self, _: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
        event_dict.update(self.fields)
        return event_dict


def _ordered(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """The keys of `HEAD_KEYS` first, in their order, then the rest as they came."""
    head = {key: event_dict[key] for key in HEAD_KEYS if key in event_dict}
    return {**head, **{key: value for key, value in event_dict.items() if key not in head}}


# What `json.dumps` raises for a value it cannot write: a key that is no string or number
# (TypeError), a float that JSON has no word for or a structure that holds itself
# (ValueError), one nested too deep (RecursionError).
ENCODE_ERRORS = (TypeError, ValueError, RecursionError)


def _encodable(value: object) -> object:
    """`value` when JSON can hold it, else its `repr`."""
    try:
        json.dumps(value, default=repr, allow_nan=False)
    except ENCODE_ERRORS:
        return repr(value)
    return value


def render_json(_: WrappedLogger, __: str, event_dict: EventDict) -> str:
    """The event as one JSON object on one line.

    Every character outside ASCII and every control character is escaped, so a value cannot
    start a line of its own whatever splits the stream into lines. A value JSON has no form
    for (an object, a set) is written as its `repr`; when the line still cannot be encoded,
    each value that cannot is replaced by its `repr`, so the line is written all the same.
    """
    try:
        return json.dumps(event_dict, default=repr, allow_nan=False)
    except ENCODE_ERRORS:
        return json.dumps({str(key): _encodable(value) for key, value in event_dict.items()}, default=repr)


class StdoutHandler(logging.StreamHandler[TextIO]):
    """Writes to whatever `sys.stdout` is when the line is written: a test runner replaces
    the stream, and a handler that kept the one it was made with would write to a closed file."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stdout
        super().emit(record)


def _not_access_log(record: logging.LogRecord) -> bool:
    """Drops uvicorn's access lines from the output: the api writes its own line per request
    (`http.request`), with the request id and without a share link's token. Every start of
    the api also passes `--no-access-log`; this holds for a start that forgot it."""
    return record.name != ACCESS_LOGGER


def level_of(name: str) -> int:
    """The `logging` level of a `TABAYYUN_LOG_LEVEL` value.

    Raises:
        ValueError: the name is none of `debug`, `info`, `warning`, `error`.
    """
    try:
        return LEVELS[name.strip().lower()]
    except KeyError as exc:
        raise ValueError(f"log level must be one of {', '.join(LEVELS)}, not {name!r}") from exc


def configure(
    *,
    service: Service,
    fmt: Format,
    level: str = "info",
    commit: str | None = None,
    node: str | None = None,
) -> None:
    """Set up logging for this process; safe to call again (the api's tests build many apps).
    `node` (`TABAYYUN_NODE_NAME`) is on every line of a worker and of the Flight service.

    Our own events are written from `level` up. Libraries are written from `warning` up,
    except the server, the job library and the migrations, whose `info` lines say what the
    process does: an HTTP client at `info` would log every URL it calls, and a webhook's URL
    is a secret.
    """
    threshold = level_of(level)
    # Events and library records alike: the context of the request or job, level and logger.
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
    ]
    render: list[Processor] = [_library_fields, _timestamp, _Static(service, commit, node)]
    if fmt == "json":
        render += [structlog.processors.format_exc_info]
    render += [structlog.stdlib.ProcessorFormatter.remove_processors_meta, _ordered]
    render += [render_json if fmt == "json" else structlog.dev.ConsoleRenderer(colors=False)]
    handler = StdoutHandler()
    handler.setFormatter(structlog.stdlib.ProcessorFormatter(foreign_pre_chain=shared, processors=render))
    handler.addFilter(_not_access_log)

    root = logging.getLogger()
    for existing in [h for h in root.handlers if isinstance(h, StdoutHandler)]:
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(max(threshold, logging.WARNING))
    for name in OWN_LOGGERS:
        logging.getLogger(name).setLevel(threshold)
    for name in LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(max(threshold, logging.INFO))
    # uvicorn configured these before it imported the app: their lines go through the one
    # handler above instead of uvicorn's own formats.
    for name in UVICORN_LOGGERS:
        library = logging.getLogger(name)
        for theirs in list(library.handlers):
            library.removeHandler(theirs)
        library.propagate = True
    # `warnings.warn` (SQLAlchemy's and others') becomes a record of the `py.warnings` logger.
    logging.captureWarnings(True)

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        # Not cached: `structlog.testing.capture_logs` must be able to take the events.
        cache_logger_on_first_use=False,
    )
