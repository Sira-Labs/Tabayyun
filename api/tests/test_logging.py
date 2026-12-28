"""Structured logs (spec 055): the shape of a line in both formats, what a line may hold, the
lines of libraries, the level, and the id that joins a request with its jobs (no database)."""

from __future__ import annotations

import json
import logging
import uuid
import warnings
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import structlog
from procrastinate import JobContext
from procrastinate.worker import Worker
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from structlog.testing import capture_logs

from logs_support import STAMP, configured, json_lines
from tabayyun import jobs, logs
from tabayyun.alerts.evaluate import DEFER_AT_SQL
from tabayyun.jobs import attempt
from tabayyun.services.fetches import DEFER_LOCKED_SQL
from tabayyun.services.runs import DEFER_JOB_SQL
from tabayyun.settings import Settings

# Named as the api's own modules are: a logger outside `tabayyun` is a library's.
LOGGER = "tabayyun.tests.logging"
log = structlog.get_logger(LOGGER)
HEAD = ["timestamp", "level", "event", "logger", "service", "commit", "request_id"]


def test_a_json_line_has_the_keys_in_order_and_a_utc_stamp(capsys):
    with (
        configured("json", commit="c0ffee1"),
        structlog.contextvars.bound_contextvars(request_id="req-12345"),
    ):
        before = datetime.now(UTC)
        log.info("thing.done", series_id="s1", count=3)
        after = datetime.now(UTC)
        [line] = json_lines(capsys)
    assert list(line) == [*HEAD, "series_id", "count"]
    assert (line["level"], line["event"], line["service"], line["commit"]) == (
        "info",
        "thing.done",
        "api",
        "c0ffee1",
    )
    assert line["logger"] == LOGGER and line["request_id"] == "req-12345"
    assert (line["series_id"], line["count"]) == ("s1", 3)
    # UTC with milliseconds and `Z`: the instant the line was written, whatever the host's zone.
    assert STAMP.fullmatch(line["timestamp"])
    stamp = datetime.fromisoformat(line["timestamp"].replace("Z", "+00:00"))
    assert before.replace(microsecond=0) <= stamp <= after


def test_the_worker_names_itself_and_a_build_without_a_commit_has_no_commit_key(capsys):
    with configured("json", service="worker", commit="unknown"):
        log.info("worker.start")
        [line] = json_lines(capsys)
    assert line["service"] == "worker" and "commit" not in line and "request_id" not in line
    with configured("json", commit=None):
        log.info("api.start")
        assert "commit" not in json_lines(capsys)[0]


def test_an_exception_is_one_field_of_one_line(capsys):
    with configured("json"):
        try:
            raise RuntimeError("boom\nsecond line")
        except RuntimeError:
            log.exception("run.crashed", run_id="r1")
            logging.getLogger("asyncio").error("Task exception was never retrieved", exc_info=True)
        ours, theirs = json_lines(capsys)
    for line in (ours, theirs):
        assert line["level"] == "error"
        assert line["exception"].startswith("Traceback (most recent call last):")
        assert "RuntimeError: boom\nsecond line" in line["exception"]
        assert "exc_info" not in line
    assert ours["event"] == "run.crashed" and theirs["logger"] == "asyncio"


@pytest.mark.parametrize(
    "value",
    [
        "one\ntwo",
        "carriage\rreturn",
        'forged"}\n{"level": "error", "event": "auth.signed_in"}',
        "unicode line\u2028separator and\u2029paragraph",
        "escape \x1b[31m and nul \x00 and del \x7f and c1 \x85",
        "tab\tand bell\x07",
    ],
)
def test_a_value_with_a_line_break_or_a_control_character_stays_on_its_line(capsys, value):
    with configured("json"):
        log.info("upload.named", filename=value)
        logging.getLogger("uvicorn.error").warning("Invalid request: %s", value)
        raw = capsys.readouterr().out
    # Two events, two lines, whatever splits them: no raw control character got out.
    assert raw.count("\n") == 2 and len(raw.splitlines()) == 2
    assert all(ch == "\n" or " " <= ch <= "~" for ch in raw), raw
    ours, theirs = (json.loads(line) for line in raw.splitlines())
    assert ours["filename"] == value and ours["event"] == "upload.named"
    assert theirs["event"] == f"Invalid request: {value}"


def test_a_library_line_goes_through_the_same_renderer(capsys):
    with (
        configured("json", commit="c0ffee1"),
        structlog.contextvars.bound_contextvars(request_id="req-12345"),
    ):
        # uvicorn gives its loggers handlers of their own before it imports the app.
        logging.getLogger("uvicorn").addHandler(logging.StreamHandler())
        logging.getLogger("uvicorn").propagate = False
        logs.configure(service="api", fmt="json", commit="c0ffee1")
        logging.getLogger("uvicorn.error").info(
            "Started server process [%d]", 4711, extra={"color_message": "Started [%d]"}
        )
        logging.getLogger("alembic.runtime.migration").info("Running upgrade 0028 -> 0029")
        logging.getLogger("sqlalchemy.pool").warning("pool overflow")
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            logs.configure(service="api", fmt="json", commit="c0ffee1")
            warnings.warn("this API is deprecated", DeprecationWarning, stacklevel=1)
        lines = json_lines(capsys)
    assert [(line["logger"], line["level"]) for line in lines] == [
        ("uvicorn.error", "info"),
        ("alembic.runtime.migration", "info"),
        ("sqlalchemy.pool", "warning"),
        ("py.warnings", "warning"),
    ]
    assert lines[0]["event"] == "Started server process [4711]"
    assert "this API is deprecated" in lines[3]["event"]
    for line in lines:
        assert list(line)[: len(HEAD)] == HEAD and STAMP.fullmatch(line["timestamp"])
        assert line["request_id"] == "req-12345"
        # Only fields this module chose: a record's `extra` is not copied into the line.
        assert "color_message" not in line


def test_a_procrastinate_line_names_its_job_and_the_request_that_deferred_it(capsys):
    """The job library's own lines (a job started, a job ended) are written outside the
    job's context: the record's `extra` names the job, and the line gets the same ids."""
    job = {
        "id": 42,
        "task_name": "tabayyun.run_checks",
        "queue": "runs",
        "attempts": 0,
        "queueing_lock": f"req:req-12345:{uuid.uuid4().hex}",
        "task_kwargs": {"run_id": "r1"},
    }
    with configured("json", service="worker"):
        worker = logging.getLogger("procrastinate.worker.worker")
        worker.info("Starting job tabayyun.run_checks[42]", extra={"action": "start_job", "job": job})
        worker.info(
            "Job tabayyun.run_checks[42] ended with status: Success",
            extra={"action": "job_success", "job": job | {"queueing_lock": None}, "duration": 0.25},
        )
        started, ended = json_lines(capsys)
    assert (started["job_id"], started["task"], started["queue"], started["request_id"]) == (
        42,
        "tabayyun.run_checks",
        "runs",
        "req-12345",
    )
    assert started["action"] == "start_job" and "task_kwargs" not in started and "job" not in started
    assert ended["duration_ms"] == 250 and "request_id" not in ended
    assert list(started)[:7] == ["timestamp", "level", "event", "logger", "service", "request_id", "job_id"]


def test_the_console_format_has_the_same_fields(capsys):
    with (
        configured("console", commit="c0ffee1"),
        structlog.contextvars.bound_contextvars(request_id="req-12345"),
    ):
        log.info("thing.done", series_id="s1")
        logging.getLogger("uvicorn.error").info("Started server process [%d]", 1)
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            log.exception("run.crashed")
        out = capsys.readouterr().out
    first, second = out.splitlines()[:2]
    assert STAMP.match(first) and "[info     ] thing.done" in first and f"[{LOGGER}]" in first
    for field in ("series_id=s1", "request_id=req-12345", "service=api", "commit=c0ffee1"):
        assert field in first
    assert "Started server process [1]" in second and "[uvicorn.error]" in second
    assert "request_id=req-12345" in second
    assert "run.crashed" in out and "RuntimeError: boom" in out


@pytest.mark.parametrize("fmt", ["json", "console"])
def test_capture_logs_reads_events_in_both_formats(fmt, capsys):
    """What the existing tests do: `capture_logs` takes the events whatever the format."""
    with configured(fmt), capture_logs() as events:
        log.warning("rate.limited", bucket="auth.login")
    assert events == [{"event": "rate.limited", "bucket": "auth.login", "log_level": "warning"}]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("level", "written"),
    [
        ("debug", ["debug", "info", "warning", "error"]),
        ("info", ["info", "warning", "error"]),
        ("warning", ["warning", "error"]),
        ("error", ["error"]),
    ],
)
def test_the_level_filters_our_lines(capsys, level, written):
    with configured("json", level):
        for name in ("debug", "info", "warning", "error"):
            getattr(log, name)("event.at", level_name=name)
        assert [line["level"] for line in json_lines(capsys)] == written


def test_libraries_are_quiet_below_warning_except_the_server_the_jobs_and_the_migrations(capsys):
    """An HTTP client at `info` logs every URL it calls, and a webhook's URL is a secret."""
    secret_url = "https://hooks.example.org/services/T000/B000/s3cr3t-t0ken"
    with configured("json", "debug"):
        for name in ("httpx", "httpcore.http11", "asyncua.client", "sqlalchemy.engine", "psycopg.pool"):
            logging.getLogger(name).info('HTTP Request: POST %s "HTTP/1.1 200 OK"', secret_url)
            logging.getLogger(name).debug("send_request %s", secret_url)
        for name in logs.LIBRARY_LOGGERS:
            logging.getLogger(name).info("says what the process does")
            logging.getLogger(name).debug("says more than anyone reads")
        log.debug("ours.at_debug")
        raw = capsys.readouterr().out
    assert secret_url not in raw and "s3cr3t" not in raw
    lines = [json.loads(line) for line in raw.splitlines()]
    assert [line["logger"] for line in lines] == [*logs.LIBRARY_LOGGERS, LOGGER]
    assert {line["level"] for line in lines[:-1]} == {"info"}


def test_uvicorns_access_lines_are_not_written(capsys):
    """The api writes its own line per request; a start without `--no-access-log` still
    writes no second one (and so none with a share link's token, a query string or an
    address in a format of its own)."""
    with configured("json"):
        access = logging.getLogger("uvicorn.access")
        access.setLevel(logging.INFO)
        access.info('%s - "%s %s HTTP/%s" %d', "203.0.113.7:1", "GET", "/api/runs?x=1", "1.1", 200)
        assert capsys.readouterr().out == ""


class Unprintable:
    def __repr__(self) -> str:
        return "<Unprintable thing>"


def test_a_value_that_cannot_be_encoded_is_written_as_its_repr(capsys):
    """Failure to log is not a failure of the request: the line is written all the same."""
    loop: dict[str, Any] = {}
    loop["self"] = loop
    with configured("json"):
        log.info(
            "odd.values",
            thing=Unprintable(),
            a_set={1},
            when=datetime(2026, 1, 2, tzinfo=UTC),
            an_id=uuid.UUID(int=7),
            raw=b"\xff\x00",
            nan=float("nan"),
            nested={"x": [float("inf")]},
            keyed={(1, 2): "tuple key"},
            loop=loop,
            fine={"a": [1, 2.5, None, True]},
        )
        [line] = json_lines(capsys)
    assert line["thing"] == "<Unprintable thing>" and line["a_set"] == "{1}"
    assert line["when"] == repr(datetime(2026, 1, 2, tzinfo=UTC))
    assert line["an_id"] == repr(uuid.UUID(int=7)) and line["raw"] == repr(b"\xff\x00")
    # JSON has no NaN and no infinity: a line holding one bare would not parse.
    assert line["nan"] == "nan" and line["nested"] == repr({"x": [float("inf")]})
    assert line["keyed"] == repr({(1, 2): "tuple key"}) and line["loop"] == repr(loop)
    assert line["fine"] == {"a": [1, 2.5, None, True]} and line["event"] == "odd.values"


def test_render_json_never_raises_for_odd_keys():
    rendered = logs.render_json(None, "info", {"event": "x", 3: "int key", (1, 2): "tuple key", "s": {1}})
    assert json.loads(rendered) == {"event": "x", "3": "int key", "(1, 2)": "tuple key", "s": "{1}"}


@pytest.mark.parametrize(
    "header",
    ["abcd1234", "A" * 64, "1f3a9c2e-7b1d-4c8e-9f00-aa11bb22cc33", "trace.id_with-all.three_2026"],
)
def test_a_well_formed_request_id_is_taken(header):
    assert logs.request_id_from(header) == header


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "short",
        "A" * 65,
        "has space",
        "line\nbreak-123456",
        "trailing-newline\n",
        "semi;colon-1234",
        'quote"1234567',
        "<script>alert(1)</script>",
        "ünïcödé-12345",
        "id:with:colons",
        "a/b/c/d/e/f/g",
        "\x00\x00\x00\x00\x00\x00\x00\x00",
    ],
)
def test_anything_else_is_replaced_by_a_uuid(header):
    made = logs.request_id_from(header)
    assert made != header and uuid.UUID(made).version == 4
    assert logs.request_id_from(header) != made


def test_a_deferred_job_names_the_current_request_and_the_worker_reads_it_back():
    assert logs.job_trace() is None
    with structlog.contextvars.bound_contextvars(request_id="req-12345"):
        first, second = logs.job_trace(), logs.job_trace()
    assert first is not None and second is not None
    # Procrastinate allows one waiting job per queueing lock: two jobs of one request differ.
    assert first != second and first.startswith("req:req-12345:")
    assert logs.request_id_of_job(first) == logs.request_id_of_job(second) == "req-12345"
    for other in (None, "", "nightly-report", "req:short:" + "0" * 32, "req:req-12345:xyz", 7):
        assert logs.request_id_of_job(other) is None
    # An id that is not ours to pass on (bound by a mistake) is not written to the queue.
    with structlog.contextvars.bound_contextvars(request_id="not valid\n"):
        assert logs.job_trace() is None
    structlog.contextvars.clear_contextvars()


@pytest.mark.parametrize("statement", [DEFER_JOB_SQL, DEFER_LOCKED_SQL, DEFER_AT_SQL])
def test_every_defer_statement_carries_the_request(statement):
    """The three statements that put a job in the queue fill the queueing lock themselves,
    when they run: no caller passes the request along, so none can forget to."""

    def trace_of() -> Any:
        given = {"queue": "runs", "task": "t", "args": "{}", "lock": "source:1", "scheduled_at": None}
        named = {key: value for key, value in given.items() if f":{key}" in statement.text}
        return statement.compile(dialect=postgresql.dialect()).construct_params(named)["trace"]

    assert ":trace" in statement.text and trace_of() is None
    with structlog.contextvars.bound_contextvars(request_id="req-12345"):
        assert logs.request_id_of_job(trace_of()) == "req-12345"
    structlog.contextvars.clear_contextvars()


def test_every_worker_of_the_job_app_binds_its_jobs():
    # `note_attempt` (spec 091) follows it: the task learns whether its job ran before.
    assert jobs.app.worker_defaults.get("worker_middleware") == [logs.bind_job, attempt.note_attempt]
    assert jobs.make_app(Settings(env="test")).worker_defaults == jobs.app.worker_defaults


async def test_the_worker_binds_the_job_for_its_lines_and_unbinds_after(capsys):
    job = SimpleNamespace(id=7, task_name="tabayyun.run_checks", queueing_lock=None)
    traced = SimpleNamespace(id=8, task_name="tabayyun.fetch_window", queueing_lock=None)

    async def task() -> str:
        log.info("run.started")
        return "result"

    def context_of(of: SimpleNamespace) -> JobContext:
        return cast(JobContext, SimpleNamespace(job=of))

    worker = cast(Worker, None)

    with configured("json", service="worker"):
        with structlog.contextvars.bound_contextvars(request_id="req-12345"):
            traced.queueing_lock = logs.job_trace()
        # A periodic job (or one a script deferred) has no request id.
        assert await logs.bind_job(task, context_of(job), worker) == "result"
        await logs.bind_job(task, context_of(traced), worker)
        log.info("worker.idle")
        periodic, deferred, after = json_lines(capsys)
    assert (periodic["job_id"], periodic["task"]) == (7, "tabayyun.run_checks")
    assert "request_id" not in periodic
    assert (deferred["job_id"], deferred["task"], deferred["request_id"]) == (
        8,
        "tabayyun.fetch_window",
        "req-12345",
    )
    assert not {"job_id", "task", "request_id"} & set(after)


def test_the_format_defaults_by_environment_and_the_level_reads_any_case(monkeypatch):
    for name in ("TABAYYUN_LOG_FORMAT", "TABAYYUN_LOG_LEVEL", "TABAYYUN_ENV"):
        monkeypatch.delenv(name, raising=False)
    assert Settings(env="prod").resolved_log_format == "json"
    assert Settings(env="dev").resolved_log_format == Settings(env="test").resolved_log_format == "console"
    assert Settings(env="prod", log_format="console").resolved_log_format == "console"
    assert Settings(env="dev", log_format="json").resolved_log_format == "json"
    assert Settings().log_level == "info"
    monkeypatch.setenv("TABAYYUN_LOG_FORMAT", " JSON ")
    monkeypatch.setenv("TABAYYUN_LOG_LEVEL", "WARNING")
    assert (Settings().resolved_log_format, Settings().log_level) == ("json", "warning")
    # A blank field of a deployment form is the default, not an error.
    monkeypatch.setenv("TABAYYUN_LOG_FORMAT", "")
    monkeypatch.setenv("TABAYYUN_LOG_LEVEL", " ")
    assert (Settings(env="prod").resolved_log_format, Settings().log_level) == ("json", "info")
    for name, value in (("TABAYYUN_LOG_FORMAT", "xml"), ("TABAYYUN_LOG_LEVEL", "loud")):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError, match=name.removeprefix("TABAYYUN_").lower()):
            Settings()
        monkeypatch.delenv(name)
    with pytest.raises(ValueError, match="log level"):
        logs.level_of("loud")


REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("file", "starts"),
    [
        ("api/docker-entrypoint.sh", "exec uvicorn tabayyun.main:app"),
        ("Makefile", "uv run uvicorn tabayyun.main:app"),
    ],
)
def test_every_start_of_the_api_switches_uvicorns_access_log_off(file, starts):
    """The image's command (compose and CapRover run it) and `make api-dev`."""
    text = (REPO / file).read_text().replace("\\\n", " ")
    commands = [line for line in text.splitlines() if starts in line]
    assert len(commands) == 1 and "--no-access-log" in commands[0].split(), commands


def test_the_worker_of_the_image_and_of_make_is_the_entry_point_that_configures_logging():
    assert "exec python -m tabayyun.jobs" in (REPO / "api/docker-entrypoint.sh").read_text()
    assert "uv run python -m tabayyun.jobs" in (REPO / "Makefile").read_text()
    source = (REPO / "api/src/tabayyun/jobs/__main__.py").read_text()
    assert 'logs.configure(\n        service="worker"' in source


@pytest.mark.parametrize(
    ("given", "level"),
    [
        ("WARN", "warning"),
        ("NOTSET", "debug"),
        ("CRITICAL", "error"),
        ("fatal", "error"),
        (" Warning ", "warning"),
        ("INFO", "info"),
    ],
)
def test_the_level_names_of_pythons_logging_are_taken(monkeypatch, given, level):
    """The setting took any text before spec 055: an install with one of these still starts."""
    monkeypatch.setenv("TABAYYUN_LOG_LEVEL", given)
    assert Settings().log_level == level


def test_a_level_that_is_no_level_is_refused(monkeypatch):
    monkeypatch.setenv("TABAYYUN_LOG_LEVEL", "verbose")
    with pytest.raises(ValidationError):
        Settings()
