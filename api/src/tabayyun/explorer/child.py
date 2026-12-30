"""The process that runs one Explorer query (spec 093, ADR-0040): `python -I -m tabayyun.explorer.child`.

It reads one JSON request from stdin, registers the Arrow IPC files it names as in-memory
tables of a DataFusion session, runs the one query and writes the result as an Arrow IPC file
into its working directory and one line of JSON (the status) to stdout. It has no settings,
no database and no network client: this module imports `datafusion`, `pyarrow` and the
standard library only, and its parent starts it with an empty environment.

What keeps a query to reading its tables:

- `SQLOptions` without DDL, DML and statements: DataFusion refuses `CREATE`, `DROP`,
  `INSERT`, `UPDATE`, `DELETE`, `COPY`, `SET` and the like when it plans them;
- the plan that is left must be a query (`_QUERY_PLANS`): `EXPLAIN`, `SHOW` and `DESCRIBE`
  pass the options and are refused here, before anything is executed;
- the session has no `information_schema`, no table but the registered ones, no object
  store but DataFusion's default and `enable_url_table` is never called, so a path or a URL
  as a table name is an unknown table.

The parent trusts none of this alone: it kills the process at the timeout (see `runner`).
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from typing import Any

import pyarrow as pa
from datafusion import DataFrame, RuntimeEnvBuilder, SessionConfig, SessionContext, SQLOptions

try:  # POSIX only; elsewhere the limits are the memory pool's and the parent's timeout.
    import resource
except ImportError:  # pragma: no cover
    resource = None  # type: ignore[assignment]

NOT_READ_ONLY = "not_read_only"
SQL_ERROR = "sql_error"
OUT_OF_MEMORY = "out_of_memory"
RESULT_TOO_LARGE = "result_too_large"
MAX_MESSAGE = 500
ONLY_QUERIES = "only a single SELECT query is accepted"
NO_MEMORY = "the query needs more memory than it may use"
TOO_LARGE = "the result is too large; select fewer or shorter columns"
# Exit codes the parent reads beside the status line: 0 with any status, this one when the
# request itself could not be read (a bug of the parent, never of the SQL).
EXIT_BAD_REQUEST = 2

# The logical plans a query is made of, at its root. Anything else that passes `SQLOptions`
# (Explain, Analyze, DescribeTable, and what a later DataFusion may add) is refused.
_QUERY_PLANS = frozenset(
    {
        "Projection",
        "Filter",
        "Window",
        "Aggregate",
        "Sort",
        "Join",
        "Repartition",
        "Union",
        "TableScan",
        "EmptyRelation",
        "Subquery",
        "SubqueryAlias",
        "Limit",
        "Values",
        "Distinct",
        "Unnest",
        "RecursiveQuery",
    }
)
# How DataFusion's messages name what `SQLOptions` refused, and several statements in one
# string. A message that matches none of these is an error of the query (`sql_error`): the
# statement is refused either way, only the code differs.
_REFUSED_MARKS = (
    "DDL not supported",
    "DML not supported",
    "Statement not supported",
    "only supports a single SQL statement",
    "Unsupported SQL statement",
)
_MEMORY_MARKS = ("Resources exhausted", "memory allocation", "Failed to allocate")


@dataclass(frozen=True)
class Request:
    """What the parent asks for: the SQL, the tables as `(name, file)` and the limits."""

    sql: str
    tables: tuple[tuple[str, str], ...]
    result_file: str
    max_result_rows: int
    max_result_bytes: int
    memory_bytes: int
    headroom_bytes: int
    cpu_s: int
    partitions: int

    @classmethod
    def parse(cls, raw: bytes) -> Request:
        """The request of a JSON document.

        Raises:
            ValueError, KeyError, TypeError: a document that is not a request.
        """
        body = json.loads(raw)
        return cls(
            sql=str(body["sql"]),
            tables=tuple((str(t["name"]), str(t["file"])) for t in body["tables"]),
            result_file=str(body["result_file"]),
            max_result_rows=int(body["max_result_rows"]),
            max_result_bytes=int(body["max_result_bytes"]),
            memory_bytes=int(body["memory_bytes"]),
            headroom_bytes=int(body["headroom_bytes"]),
            cpu_s=int(body["cpu_s"]),
            partitions=int(body["partitions"]),
        )


def _address_space(headroom_bytes: int) -> int | None:
    """The address-space limit: what this process has mapped now, with DataFusion loaded
    (its allocator reserves address space up front, far more than it uses), plus
    `headroom_bytes`. None where the mapped size cannot be read (no `/proc`): no limit then."""
    try:
        with open("/proc/self/statm", "rb") as statm:
            pages = int(statm.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return pages * os.sysconf("SC_PAGE_SIZE") + headroom_bytes


class RefusedError(Exception):
    """A query that is not run or failed; `code` is the status the parent maps to an answer."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def apply_limits(request: Request) -> None:
    """Limit this process where the platform can: address space, CPU seconds, the size of a
    file it writes, no core dump. A limit the platform refuses is left as it is; the memory
    pool and the parent's timeout hold everywhere."""
    if resource is None:
        return
    wanted = [
        # The soft limit ends the process with SIGXCPU; the hard one, a second later, with SIGKILL.
        (resource.RLIMIT_CPU, request.cpu_s, request.cpu_s + 1),
        # The result file is the only file written; a little room for the IPC framing.
        (resource.RLIMIT_FSIZE, 2 * request.max_result_bytes, 2 * request.max_result_bytes),
        (resource.RLIMIT_CORE, 0, 0),
    ]
    address_space = _address_space(request.headroom_bytes)
    if address_space is not None:
        wanted.append((resource.RLIMIT_AS, address_space, address_space))
    for which, soft, hard in wanted:
        try:
            _, ceiling = resource.getrlimit(which)
            if ceiling != resource.RLIM_INFINITY:
                # An ordinary user cannot raise a hard limit; a lower one already in force stays.
                soft, hard = min(soft, ceiling), min(hard, ceiling)
            resource.setrlimit(which, (soft, hard))
        except (ValueError, OSError):
            continue


def session(request: Request) -> SessionContext:
    """A DataFusion session that holds the request's tables and nothing else: a bounded
    memory pool, no spilling to disk, no `information_schema`."""
    config = SessionConfig().with_information_schema(False).with_target_partitions(request.partitions)
    runtime = RuntimeEnvBuilder().with_greedy_memory_pool(request.memory_bytes).with_disk_manager_disabled()
    ctx = SessionContext(config, runtime)
    for name, file in request.tables:
        # The file is the parent's, in the working directory; the name was validated there
        # and is handed to the API, never put into SQL.
        with pa.OSFile(file, "rb") as source:
            table = pa.ipc.open_file(source).read_all()
        # A table without rows has no batch to take its schema from: give it an empty one.
        batches = table.to_batches() or [
            pa.RecordBatch.from_arrays([pa.array([], f.type) for f in table.schema], schema=table.schema)
        ]
        ctx.register_record_batches(name, [batches])
    return ctx


def _refusal(exc: Exception) -> RefusedError:
    """The refusal a DataFusion error stands for, by what its message names."""
    message = " ".join(str(exc).split())[:MAX_MESSAGE]
    if any(mark in message for mark in _REFUSED_MARKS):
        return RefusedError(NOT_READ_ONLY, ONLY_QUERIES)
    if any(mark in message for mark in _MEMORY_MARKS):
        return RefusedError(OUT_OF_MEMORY, NO_MEMORY)
    return RefusedError(SQL_ERROR, message)


def plan(ctx: SessionContext, sql: str) -> DataFrame:
    """The query's plan, not yet executed.

    Raises:
        RefusedError: `not_read_only` for anything but one query, `sql_error` for SQL that
            DataFusion does not parse or plan (an unknown table, a path as a table).
    """
    options = SQLOptions().with_allow_ddl(False).with_allow_dml(False).with_allow_statements(False)
    try:
        frame = ctx.sql_with_options(sql, options)
        root = type(frame.logical_plan().to_variant()).__name__
    # DataFusion's bindings raise plain `Exception` subclasses for every error of the SQL.
    except Exception as exc:  # noqa: BLE001
        raise _refusal(exc) from None
    if root not in _QUERY_PLANS:
        raise RefusedError(NOT_READ_ONLY, ONLY_QUERIES)
    return frame


def execute(frame: DataFrame, request: Request) -> dict[str, Any]:
    """Run the plan, keep at most `max_result_rows` rows, write them and return the status.

    Raises:
        RefusedError: `sql_error` when the query fails while it runs, `out_of_memory` when
            the memory pool is exhausted, `result_too_large` for a result over the byte limit.
    """
    try:
        taken = frame.limit(request.max_result_rows + 1).to_arrow_table()
    except Exception as exc:  # noqa: BLE001  (as in `plan`)
        raise _refusal(exc) from None
    truncated = taken.num_rows > request.max_result_rows
    result = taken.slice(0, request.max_result_rows)
    if result.nbytes > request.max_result_bytes:
        raise RefusedError(RESULT_TOO_LARGE, TOO_LARGE)
    try:
        with pa.OSFile(request.result_file, "wb") as sink, pa.ipc.new_file(sink, result.schema) as writer:
            writer.write_table(result)
    except OSError:
        # The file-size limit: the encoded result is larger than its buffers said.
        raise RefusedError(RESULT_TOO_LARGE, TOO_LARGE) from None
    return {"status": "ok", "rows": result.num_rows, "truncated": truncated}


def run(request: Request) -> dict[str, Any]:
    """The status of one request: `ok` with the result written, or `error` with a code."""
    try:
        return execute(plan(session(request), request.sql), request)
    except RefusedError as exc:
        return {"status": "error", "code": exc.code, "message": str(exc)}
    except MemoryError:
        return {"status": "error", "code": OUT_OF_MEMORY, "message": NO_MEMORY}


def main() -> int:
    """Entry point: request on stdin, status on stdout."""
    try:
        request = Request.parse(sys.stdin.buffer.read())
    except (ValueError, KeyError, TypeError):
        return EXIT_BAD_REQUEST
    apply_limits(request)
    status = run(request)
    sys.stdout.buffer.write(json.dumps(status).encode() + b"\n")
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
