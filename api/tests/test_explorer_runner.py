"""The api's side of an Explorer query (spec 093, ADR-0040): the runner starts a real child,
kills it at the timeout and when its request is cancelled, leaves no process and no file
behind, and hands the child nothing of this process's environment."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from explorer_support import SLOW_SQL, hourly
from tabayyun.explorer import child, runner
from tabayyun.explorer.runner import Limits, NamedTable, QueryRunner
from tabayyun.services import explorer

A = NamedTable("a", hourly([1.0, 2.0, None, 4.0]))
B = NamedTable("b", hourly([10.0, 20.0, 30.0, 40.0]))


def gone(pid: int) -> bool:
    """Whether no process `pid` runs: none at all, or one that ended and waits to be reaped
    by whoever inherited it (a grandchild whose parent was killed)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state == "Z"


def left(directory: Path) -> list[str]:
    """What is in the folder the runner makes its private directories in."""
    return sorted(p.name for p in directory.iterdir())


def files_in(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.suffix in {".arrow", ".json"})


def oom_score_adj(pid: int, wanted: str, seconds: float) -> str:
    """The process's `oom_score_adj`, read until it is `wanted` or the time is over."""
    deadline = time.monotonic() + seconds
    while True:
        value = Path(f"/proc/{pid}/oom_score_adj").read_text().strip()
        if value == wanted or time.monotonic() >= deadline:
            return value
        time.sleep(0.05)


def folder(path: Path) -> Path:
    path.mkdir()
    return path


def pid_in(file: Path) -> int:
    return int(file.read_text())


def wait_gone(pid: int, seconds: float) -> None:
    """Give a killed process the moment the kernel needs to end it."""
    deadline = time.monotonic() + seconds
    while not gone(pid) and time.monotonic() < deadline:
        time.sleep(0.05)


def group_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


class Started(list[Any]):
    """The started processes; `first` is set when there is one."""

    def __init__(self) -> None:
        super().__init__()
        self.first = asyncio.Event()


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> Started:
    """The processes the runner started, as `asyncio` returned them."""
    seen = Started()
    real = asyncio.create_subprocess_exec

    async def recording(*args: Any, **kwargs: Any) -> Any:
        process = await real(*args, **kwargs)
        seen.append((process, args, kwargs))
        seen.first.set()
        return process

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", recording)
    return seen


def make(tmp_path: Path, **limits: Any) -> QueryRunner:
    return QueryRunner(Limits(**({"timeout_s": 30.0} | limits)), tmp_root=str(tmp_path))


async def test_a_query_returns_columns_rows_and_the_time_it_took(tmp_path: Path, started: Started) -> None:
    made = make(tmp_path)
    sql = "SELECT a.ts, a.value + b.value AS total FROM a JOIN b ON a.ts = b.ts ORDER BY a.ts"
    with made.slot():
        outcome = await made.run(sql, [A, B])
    assert outcome.columns == [
        {"name": "ts", "type": "timestamp[ns, tz=UTC]"},
        {"name": "total", "type": "double"},
    ]
    assert outcome.rows == [
        ["1970-01-01T00:00:00Z", 11.0],
        ["1970-01-01T01:00:00Z", 22.0],
        ["1970-01-01T02:00:00Z", None],
        ["1970-01-01T03:00:00Z", 44.0],
    ]
    assert outcome.truncated is False and 0 <= outcome.elapsed_ms < 30_000
    assert left(tmp_path) == []
    (process, args, kwargs) = started[0]
    assert gone(process.pid)
    # Started without a shell, isolated, in a group of its own, in its private directory.
    assert args == (sys.executable, "-I", "-m", "tabayyun.explorer.child")
    assert kwargs["start_new_session"] is True and kwargs["env"] == {"LANG": "C.UTF-8"}
    assert Path(kwargs["cwd"]).parent == tmp_path and "shell" not in kwargs


async def test_the_result_is_cut_and_says_so(tmp_path: Path) -> None:
    made = make(tmp_path, max_result_rows=2)
    outcome = await made.run("SELECT value FROM a ORDER BY ts", [A])
    assert (outcome.rows, outcome.truncated) == ([[1.0], [2.0]], True)


async def test_a_query_over_the_timeout_is_killed_and_leaves_no_process(
    tmp_path: Path, started: Started
) -> None:
    made = make(tmp_path, timeout_s=1.0)
    began = time.monotonic()
    with pytest.raises(runner.QueryTimeoutError) as caught:
        await made.run(SLOW_SQL, [A])
    took = time.monotonic() - began
    assert 1.0 <= took < 3.0, took
    assert caught.value.code == "explorer_timeout" and "1 s" in str(caught.value)
    process = started[0][0]
    assert process.returncode == -signal.SIGKILL
    # Reaped by the runner: no such process and no such group any more, not even a zombie.
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)
    assert group_gone(process.pid)
    assert left(tmp_path) == []


GRANDCHILD = """
import subprocess, sys, time
other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"])
open(sys.argv[1], "w").write(str(other.pid))
time.sleep(600)
"""


async def test_the_kill_reaches_what_the_child_started(tmp_path: Path, started: Started) -> None:
    """The timeout is `SIGKILL` to the child's process group: a process the child started
    (DataFusion starts none; this stand-in does) dies with it."""
    pid_file = tmp_path / "grandchild.pid"
    work = folder(tmp_path / "work")
    made = QueryRunner(
        Limits(timeout_s=1.0),
        command=(sys.executable, "-I", "-c", GRANDCHILD, str(pid_file)),
        tmp_root=str(work),
    )
    with pytest.raises(runner.QueryTimeoutError):
        await made.run("SELECT 1", [A])
    grandchild = pid_in(pid_file)
    process = started[0][0]
    assert os.getpgid(os.getpid()) != process.pid
    await asyncio.to_thread(wait_gone, grandchild, 5.0)
    # Its group may still be named by the ended grandchild until whoever inherited it reaps it.
    assert gone(grandchild) and process.returncode == -signal.SIGKILL
    assert left(work) == []


async def test_a_cancelled_request_kills_its_query(tmp_path: Path, started: Started) -> None:
    made = make(tmp_path)
    task = asyncio.ensure_future(made.run(SLOW_SQL, [A]))
    await asyncio.wait_for(started.first.wait(), 30)
    process = started[0][0]
    await asyncio.sleep(0.3)
    assert process.returncode is None and len(left(tmp_path)) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.returncode == -signal.SIGKILL
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)
    assert left(tmp_path) == []


async def test_a_client_that_goes_away_cancels_the_query(tmp_path: Path, started: Started) -> None:
    made = make(tmp_path)
    calls = 0

    async def is_disconnected() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    began = time.monotonic()
    answer = await explorer.unless_disconnected(made.run(SLOW_SQL, [A]), is_disconnected)
    assert answer is None and time.monotonic() - began < 3
    assert started[0][0].returncode == -signal.SIGKILL
    assert left(tmp_path) == []

    async def connected() -> bool:
        return False

    outcome = await explorer.unless_disconnected(made.run("SELECT 1 AS one", [A]), connected)
    assert outcome is not None and outcome.rows == [[1]]
    with pytest.raises(runner.SqlError):
        await explorer.unless_disconnected(made.run("SELECT nothing FROM a", [A]), connected)


async def test_at_most_max_concurrent_queries_run(tmp_path: Path) -> None:
    made = make(tmp_path, max_concurrent=2)
    with made.slot(), made.slot():
        with pytest.raises(runner.BusyError) as caught:
            with made.slot():
                pytest.fail("a third slot was given")
        assert caught.value.code == "explorer_busy"
    # A slot is given back when its block ends, also by an error.
    with pytest.raises(runner.SqlError), made.slot(), made.slot():
        await made.run("SELECT nothing FROM a", [A])
    with made.slot(), made.slot():
        pass


@pytest.mark.parametrize(
    ("sql", "error", "code"),
    [
        ("DROP TABLE a", runner.NotReadOnlyError, "explorer_not_read_only"),
        ("SELECT 1; SELECT 2", runner.NotReadOnlyError, "explorer_not_read_only"),
        ("COPY a TO 'out.csv'", runner.NotReadOnlyError, "explorer_not_read_only"),
        ("SELECT * FROM '/etc/passwd'", runner.SqlError, "explorer_sql_error"),
        ("SELECT * FROM 'table0.arrow'", runner.SqlError, "explorer_sql_error"),
        ("SELECT * FROM 'request.json'", runner.SqlError, "explorer_sql_error"),
    ],
)
async def test_refusals_of_the_child_become_errors(
    tmp_path: Path, sql: str, error: type[runner.ExplorerError], code: str
) -> None:
    made = make(tmp_path)
    with pytest.raises(error) as caught:
        await made.run(sql, [A])
    assert caught.value.code == code and str(caught.value)
    assert left(tmp_path) == []


async def test_out_of_memory_by_the_pool_and_by_the_process_limit(tmp_path: Path) -> None:
    made = make(tmp_path, memory_mb=64)
    hungry = "SELECT v % 50000000 AS k, count(*) AS n FROM generate_series(1, 200000000) AS t(v) GROUP BY 1"
    with pytest.raises(runner.OutOfMemoryError) as caught:
        await made.run(hungry, [A])
    assert caught.value.code == "explorer_out_of_memory"
    if sys.platform.startswith("linux"):
        # Not the pool's: the address-space limit aborts the child, which is read as the same.
        with capture_logs() as logs, pytest.raises(runner.OutOfMemoryError):
            await made.run("SELECT length(repeat('x', 2000000000)) AS n", [A])
        assert [(e["event"], e["signal"]) for e in logs] == [("explorer.child_killed", signal.SIGABRT)]
    assert left(tmp_path) == []


ENVIRONMENT = """
import json, os, sys
status = {"status": "error", "code": "sql_error", "message": json.dumps([sorted(os.environ), os.getcwd()])}
sys.stdout.write(json.dumps(status))
"""


async def test_the_child_gets_nothing_of_the_parents_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stand-in started exactly as the child is reports what it was given."""
    monkeypatch.setenv("TABAYYUN_DATABASE_URL", "postgresql+psycopg://user:not-a-real-one@db/x")
    monkeypatch.setenv("TABAYYUN_SESSION_SECRET", "not-a-real-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "not-a-real-key")
    made = QueryRunner(Limits(), command=(sys.executable, "-I", "-c", ENVIRONMENT), tmp_root=str(tmp_path))
    with pytest.raises(runner.SqlError) as caught:
        await made.run("SELECT 1", [A])
    names, cwd = json.loads(str(caught.value))
    # Python adds LC_CTYPE itself when it coerces the C locale; nothing comes from the parent.
    assert set(names) <= {"LANG", "LC_CTYPE"}
    assert not [n for n in names if n.startswith("TABAYYUN_") or "PROXY" in n.upper() or "AWS" in n]
    assert os.path.dirname(cwd) == str(tmp_path) and os.path.basename(cwd).startswith("tabayyun-explorer-")
    assert runner.CHILD_ENVIRONMENT == {"LANG": "C.UTF-8"}
    assert runner.CHILD_COMMAND[1:] == ("-I", "-m", "tabayyun.explorer.child")


async def test_the_private_directory_is_the_users_alone(tmp_path: Path) -> None:
    mode = "import json, os, sys; sys.stdout.write(json.dumps({'status': 'error', 'code': 'sql_error', "
    mode += "'message': oct(os.stat('.').st_mode & 0o777)}))"
    made = QueryRunner(Limits(), command=(sys.executable, "-I", "-c", mode), tmp_root=str(tmp_path))
    with pytest.raises(runner.SqlError) as caught:
        await made.run("SELECT 1", [A])
    assert str(caught.value) == "0o700"


@pytest.mark.parametrize(
    "script",
    [
        "raise SystemExit(3)",
        "print('not json')",
        "print('[1, 2]')",
        'print(\'{"status": "ok"}\')',  # says ok and wrote no result
        'print(\'{"status": "error", "code": "made_up"}\')',
        "print('x' * 200000)",
    ],
)
async def test_a_child_without_an_answer_is_a_failure_not_a_result(tmp_path: Path, script: str) -> None:
    made = QueryRunner(Limits(), command=(sys.executable, "-I", "-c", script), tmp_root=str(tmp_path))
    with pytest.raises(runner.ChildFailedError) as caught:
        await made.run("SELECT 1", [A])
    assert caught.value.code == "explorer_failed"
    assert left(tmp_path) == []


async def test_a_command_that_does_not_exist_is_a_failure(tmp_path: Path) -> None:
    made = QueryRunner(Limits(), command=(str(tmp_path / "no-such-python"),), tmp_root=str(tmp_path))
    with pytest.raises(runner.ChildFailedError):
        await made.run("SELECT 1", [A])
    assert left(tmp_path) == []


def test_the_runner_and_the_child_name_the_same_codes_and_messages() -> None:
    """The runner does not import the child (it would load DataFusion into the api)."""
    assert set(runner.CHILD_CODES) == {
        child.NOT_READ_ONLY,
        child.SQL_ERROR,
        child.OUT_OF_MEMORY,
        child.RESULT_TOO_LARGE,
    }
    assert (runner.MAX_MESSAGE, runner.NO_MEMORY, runner.TOO_LARGE) == (
        child.MAX_MESSAGE,
        child.NO_MEMORY,
        child.TOO_LARGE,
    )
    code = "import sys; import tabayyun.explorer.runner, tabayyun.routers.explorer; "
    code += "print('datafusion' in sys.modules)"
    import subprocess

    done = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=120)
    assert done.stdout.strip() == b"False", done.stderr.decode()


ENCODED = """
import json, sys
import pyarrow as pa
table = pa.table({"d": pa.array(["a", "a", "b"]).dictionary_encode()})
with pa.OSFile("result.arrow", "wb") as sink, pa.ipc.new_file(sink, table.schema) as writer:
    writer.write_table(table)
sys.stdout.write(json.dumps({"status": "ok", "rows": 3, "truncated": False}))
"""
WIDE = """
import json, sys
import pyarrow as pa
table = pa.table({f"c{n}": pa.array([True] * 100) for n in range(%d)})
with pa.OSFile("result.arrow", "wb") as sink, pa.ipc.new_file(sink, table.schema) as writer:
    writer.write_table(table)
sys.stdout.write(json.dumps({"status": "ok", "rows": 100, "truncated": False}))
"""


async def test_the_api_does_not_expand_a_result_the_child_left_encoded(tmp_path: Path) -> None:
    """The child decodes before it measures; a result file that still holds a dictionary is
    not turned into values at all, whatever wrote it."""
    made = QueryRunner(Limits(), command=(sys.executable, "-I", "-c", ENCODED), tmp_root=str(tmp_path))
    with capture_logs(), pytest.raises(runner.ChildFailedError, match="encoded column"):
        await made.run("SELECT 1", [A])
    assert left(tmp_path) == []


async def test_the_api_counts_bytes_and_cells_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bit per cell is little Arrow and much Python: cells are bounded beside bytes, and
    the api checks both on what it read, not on what the child said."""
    monkeypatch.setattr(runner, "MAX_RESULT_CELLS", 1000)
    fits = QueryRunner(Limits(), command=(sys.executable, "-I", "-c", WIDE % 10), tmp_root=str(tmp_path))
    assert len((await fits.run("SELECT 1", [A])).rows) == 100
    wide = QueryRunner(Limits(), command=(sys.executable, "-I", "-c", WIDE % 11), tmp_root=str(tmp_path))
    with pytest.raises(runner.ResultTooLargeError):
        await wide.run("SELECT 1", [A])
    monkeypatch.setattr(runner, "MAX_RESULT_BYTES", 100)
    with pytest.raises(runner.ResultTooLargeError):
        await fits.run("SELECT 1", [A])
    assert left(tmp_path) == []
    assert (runner.MAX_RESULT_BYTES, runner.MAX_RESULT_CELLS) == (100, 1000)
    monkeypatch.undo()
    assert (runner.MAX_RESULT_BYTES, runner.MAX_RESULT_CELLS) == (16 * 1024 * 1024, 1_000_000)


async def test_a_request_cancelled_while_its_tables_are_written_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer is in a thread that a cancellation does not stop. The directory is removed
    after the writer returned, not under it: removed earlier, the writer would fail or, were
    the directory made again, leave a copy of the series behind."""
    real = runner._write_inputs
    first_written, go_on = threading.Event(), threading.Event()
    seen: list[Path] = []

    def slow(directory: Path, sql: str, tables: Any, limits: Limits) -> None:
        real(directory, sql, tables[:1], limits)
        seen.append(directory)
        first_written.set()
        assert go_on.wait(30)
        real(directory, sql, tables, limits)

    monkeypatch.setattr(runner, "_write_inputs", slow)
    made = make(tmp_path)
    task = asyncio.ensure_future(made.run("SELECT 1", [A, B]))
    assert await asyncio.to_thread(first_written.wait, 30)
    task.cancel()
    await asyncio.sleep(0.3)
    # Cancelled, and still there: the writer has not returned.
    assert not task.done() and files_in(seen[0]) == ["request.json", "table0.arrow"]
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert left(tmp_path) == []


@pytest.mark.skipif(not os.path.exists("/proc/self/oom_score_adj"), reason="oom_score_adj is Linux's")
async def test_the_child_offers_itself_to_the_kernel_first(tmp_path: Path, started: Started) -> None:
    """At a container's memory limit the kernel kills the process with the highest score:
    the child raises its own to the maximum, with its resource limits in force."""
    made = make(tmp_path)
    task = asyncio.ensure_future(made.run(SLOW_SQL, [A]))
    await asyncio.wait_for(started.first.wait(), 30)
    pid = started[0][0].pid
    value = await asyncio.to_thread(oom_score_adj, pid, "1000", 20.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert value == "1000"
    assert oom_score_adj(os.getpid(), "", 0.0) != "1000"
