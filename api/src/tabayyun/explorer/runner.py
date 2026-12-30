"""The api's side of an Explorer query (spec 093, ADR-0040): write the tables, start the
child process, wait for it at most the timeout, kill it otherwise, read its result.

The child (`tabayyun.explorer.child`) is started without a shell as `python -I -m ...`, with
an environment of its own that holds nothing of this process's (no `TABAYYUN_*`, no database
URL, no proxy), in a process group of its own, with a private temporary directory as its
working directory. Its request, its status and its diagnostics are files there, connected as
stdin, stdout and stderr, so nothing has to be pumped through pipes while it runs. A blocking
DataFusion call cannot be cancelled from Python: the timeout is `SIGKILL` to the group.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import structlog

from tabayyun.explorer.values import Column, columns_of, rows_of

log = structlog.get_logger()

CHILD_COMMAND = (sys.executable, "-I", "-m", "tabayyun.explorer.child")
# What the child is started with: nothing of the parent's. Python needs no variable to
# start; the locale only keeps a library that asks for one from guessing.
CHILD_ENVIRONMENT = {"LANG": "C.UTF-8"}
REQUEST_FILE = "request.json"
STATUS_FILE = "status.json"
STDERR_FILE = "stderr.log"
RESULT_FILE = "result.arrow"
MAX_STATUS_BYTES = 64 * 1024
STDERR_TAIL_BYTES = 2 * 1024
MAX_RESULT_BYTES = 64 * 1024 * 1024
# Address space above what the child has mapped when it starts, beside the memory pool and
# the tables: thread stacks and what DataFusion allocates outside its pool.
HEADROOM_BYTES = 256 * 1024 * 1024
MAX_PARTITIONS = 4
# CPU seconds above `timeout × threads`: the limit is the backstop when this process is
# gone and nobody kills the child, not the timeout.
CPU_MARGIN_S = 5
# Signals that end a child which ran out of memory: the allocator aborts, the kernel kills.
_MEMORY_SIGNALS = frozenset({signal.SIGABRT, signal.SIGSEGV, signal.SIGBUS, signal.SIGKILL})


class ExplorerError(Exception):
    """A query that gave no result; `code` is the answer's code, `str()` its message."""

    code = "explorer_failed"


class BusyError(ExplorerError):
    """As many queries as allowed are running in this process."""

    code = "explorer_busy"


class QueryTimeoutError(ExplorerError):
    """The query ran longer than the timeout and its process was killed."""

    code = "explorer_timeout"


class OutOfMemoryError(ExplorerError):
    """The query exceeded its memory limit."""

    code = "explorer_out_of_memory"


class NotReadOnlyError(ExplorerError):
    """The statement is not a single query."""

    code = "explorer_not_read_only"


class SqlError(ExplorerError):
    """DataFusion refused or failed the query; the message is DataFusion's."""

    code = "explorer_sql_error"


class ResultTooLargeError(ExplorerError):
    """The result's rows are within the row limit but larger than `MAX_RESULT_BYTES`."""

    code = "explorer_result_too_large"


class ChildFailedError(ExplorerError):
    """The child ended without an answer that can be read: a bug, not the user's SQL."""


# The codes of the child's status line (`child.py`, which this process never imports: it
# would load DataFusion here). `tests/test_explorer_runner.py` holds the two in step.
CHILD_CODES: dict[str, type[ExplorerError]] = {
    "not_read_only": NotReadOnlyError,
    "sql_error": SqlError,
    "out_of_memory": OutOfMemoryError,
    "result_too_large": ResultTooLargeError,
}
MAX_MESSAGE = 500
NO_MEMORY = "the query needs more memory than it may use"
TOO_LARGE = "the result is too large; select fewer or shorter columns"


@dataclass(frozen=True)
class Limits:
    """The bounds of one query and of the queries of one process (`TABAYYUN_EXPLORER_*`)."""

    timeout_s: float = 10.0
    max_result_rows: int = 10_000
    memory_mb: int = 512
    max_concurrent: int = 2


@dataclass(frozen=True)
class NamedTable:
    """A table of a query: the name the SQL uses and its rows."""

    name: str
    table: pa.Table


@dataclass(frozen=True)
class Outcome:
    """A query's result as JSON values, and how long its process ran."""

    columns: list[Column]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: int


def _partitions() -> int:
    """Threads a query computes on: the processors, at most `MAX_PARTITIONS`."""
    return max(1, min(MAX_PARTITIONS, os.cpu_count() or 1))


def _write_inputs(directory: Path, sql: str, tables: Sequence[NamedTable], limits: Limits) -> None:
    """The tables as Arrow IPC files and the request that names them; blocking."""
    entries = []
    input_bytes = 0
    for index, named in enumerate(tables):
        file = f"table{index}.arrow"
        with pa.OSFile(str(directory / file), "wb") as sink, pa.ipc.new_file(sink, named.table.schema) as out:
            out.write_table(named.table)
        input_bytes += named.table.nbytes
        entries.append({"name": named.name, "file": file})
    partitions = _partitions()
    memory_bytes = limits.memory_mb * 1024 * 1024
    request = {
        "sql": sql,
        "tables": entries,
        "result_file": RESULT_FILE,
        "max_result_rows": limits.max_result_rows,
        "max_result_bytes": MAX_RESULT_BYTES,
        "memory_bytes": memory_bytes,
        # The tables are read once and handed to DataFusion without a copy; twice their
        # size leaves room for the reader's own buffers.
        "headroom_bytes": memory_bytes + 2 * input_bytes + HEADROOM_BYTES,
        "cpu_s": math.ceil(limits.timeout_s) * partitions + CPU_MARGIN_S,
        "partitions": partitions,
    }
    (directory / REQUEST_FILE).write_text(json.dumps(request), encoding="utf-8")


def _read_status(directory: Path) -> dict[str, Any] | None:
    """The child's status line, None when it wrote none that can be read; blocking."""
    try:
        with (directory / STATUS_FILE).open("rb") as source:
            raw = source.read(MAX_STATUS_BYTES + 1)
        status = json.loads(raw) if len(raw) <= MAX_STATUS_BYTES else None
    except (OSError, ValueError):
        return None
    return status if isinstance(status, dict) else None


def _stderr_tail(directory: Path) -> str:
    """The end of what the child wrote to stderr, for the log; blocking."""
    try:
        with (directory / STDERR_FILE).open("rb") as source:
            source.seek(0, os.SEEK_END)
            source.seek(max(0, source.tell() - STDERR_TAIL_BYTES))
            return source.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _read_result(directory: Path, max_rows: int) -> tuple[list[Column], list[list[Any]]]:
    """The result file as JSON values; blocking.

    Raises:
        ResultTooLargeError: a file larger than the child may write.
        ChildFailedError: no file, or one that is not Arrow IPC.
    """
    path = directory / RESULT_FILE
    try:
        if path.stat().st_size > 2 * MAX_RESULT_BYTES:
            raise ResultTooLargeError(TOO_LARGE)
        with pa.OSFile(str(path), "rb") as source:
            table = pa.ipc.open_file(source).read_all()
    except (OSError, pa.ArrowException) as exc:
        raise ChildFailedError("the query's result could not be read") from exc
    table = table.slice(0, max_rows)
    return columns_of(table.schema), rows_of(table)


def _kill(pid: int) -> None:
    """`SIGKILL` to the child's process group, which holds whatever it started."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


class QueryRunner:
    """Runs Explorer queries, at most `limits.max_concurrent` at a time, one process each.

    One per api process, used on its event loop. `command` and `tmp_root` are for tests.
    """

    def __init__(
        self,
        limits: Limits,
        *,
        command: Sequence[str] = CHILD_COMMAND,
        tmp_root: str | None = None,
    ) -> None:
        self.limits = limits
        self._command = tuple(command)
        self._tmp_root = tmp_root
        self._running = 0

    @contextlib.contextmanager
    def slot(self) -> Iterator[None]:
        """One of the `max_concurrent` places, taken without waiting and held for the block.

        Raises:
            BusyError: none is free.
        """
        if self._running >= self.limits.max_concurrent:
            raise BusyError("too many queries are running; try again in a moment")
        self._running += 1
        try:
            yield
        finally:
            self._running -= 1

    async def run(self, sql: str, tables: Sequence[NamedTable]) -> Outcome:
        """Run `sql` over `tables` in a child process and return its result.

        The caller holds a `slot()`. The temporary directory is removed and the child is
        gone when this returns or raises, also when the task is cancelled.

        Raises:
            NotReadOnlyError, SqlError, OutOfMemoryError, ResultTooLargeError: the query's.
            QueryTimeoutError: the child ran longer than `limits.timeout_s` and was killed.
            ChildFailedError: the child could not be started or ended without an answer.
        """
        made = await asyncio.to_thread(tempfile.mkdtemp, prefix="tabayyun-explorer-", dir=self._tmp_root)
        directory = Path(made)
        try:
            await asyncio.to_thread(_write_inputs, directory, sql, tables, self.limits)
            elapsed_ms, status = await self._child(directory)
            columns, rows = await asyncio.to_thread(_read_result, directory, self.limits.max_result_rows)
            return Outcome(columns, rows, bool(status.get("truncated")), elapsed_ms)
        finally:
            # Shielded: a cancelled request still removes what it wrote.
            await asyncio.shield(asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True))

    async def _child(self, directory: Path) -> tuple[int, dict[str, Any]]:
        """Start the child, wait for it at most the timeout and return how long it ran and
        its `ok` status; every other ending raises."""
        started = time.monotonic()
        try:
            with (
                (directory / REQUEST_FILE).open("rb") as stdin,
                (directory / STATUS_FILE).open("wb") as stdout,
                (directory / STDERR_FILE).open("wb") as stderr,
            ):
                process = await asyncio.create_subprocess_exec(
                    *self._command,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    env=dict(CHILD_ENVIRONMENT),
                    cwd=str(directory),
                    start_new_session=True,
                )
        except OSError as exc:
            raise ChildFailedError(f"the query's process did not start ({type(exc).__name__})") from exc
        timed_out = False
        try:
            await asyncio.wait_for(process.wait(), self.limits.timeout_s)
        except TimeoutError:
            timed_out = True
        finally:
            # Also on cancellation: the group is killed and the child reaped before the
            # directory under it goes.
            if process.returncode is None:
                _kill(process.pid)
                await asyncio.shield(process.wait())
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if timed_out:
            raise QueryTimeoutError(f"the query ran longer than {self.limits.timeout_s:g} s and was stopped")
        return elapsed_ms, await asyncio.to_thread(self._status, directory, process.returncode or 0)

    def _status(self, directory: Path, returncode: int) -> dict[str, Any]:
        """The `ok` status of a child that ended by itself; blocking.

        Raises:
            ExplorerError: what any other ending stands for.
        """
        if returncode == -signal.SIGXCPU:
            raise QueryTimeoutError("the query used more processor time than it may and was stopped")
        if returncode < 0 and -returncode in _MEMORY_SIGNALS:
            log.warning("explorer.child_killed", signal=-returncode, stderr=_stderr_tail(directory))
            raise OutOfMemoryError(NO_MEMORY)
        status = _read_status(directory) if returncode == 0 else None
        if status is None:
            log.error("explorer.child_failed", returncode=returncode, stderr=_stderr_tail(directory))
            raise ChildFailedError("the query's process ended without an answer")
        if status.get("status") == "ok":
            return status
        error = CHILD_CODES.get(str(status.get("code")), ChildFailedError)
        raise error(str(status.get("message", ""))[:MAX_MESSAGE])
