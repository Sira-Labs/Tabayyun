"""Explorer endpoint (spec 093, ADR-0040): one SQL query over series of the cache.

The route authorises reading in the workspace, finds the series there, bounds the rows by
coverage, reads them and hands them with the SQL to `QueryRunner`, which runs the query in a
process of its own. User SQL is never executed, parsed or formatted in this process, and it
is not logged: the log line carries its SHA-256.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.authz import Principal, ReadScope, Scope, get_principal, get_session
from tabayyun.explorer import runner as explorer_runner
from tabayyun.explorer.runner import ExplorerError, Outcome, QueryRunner
from tabayyun.services import explorer
from tabayyun.services.cache import CacheError
from tabayyun.settings import Settings

router = APIRouter(prefix="/api/explorer", tags=["explorer"])
log = structlog.get_logger()

# The status of each refusal; a code that is not listed is a failure of the service.
STATUS = {
    "explorer_invalid": 422,
    "explorer_not_read_only": 422,
    "explorer_sql_error": 422,
    "explorer_too_many_rows": 422,
    "explorer_result_too_large": 422,
    "explorer_out_of_memory": 422,
    "explorer_timeout": 408,
    "explorer_busy": 429,
}
FAILED = "the query could not be run"


class TableIn(BaseModel):
    """A table of the query: the name the SQL uses, the series and its layer."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=64, description="`[a-z][a-z0-9_]{0,30}`, unique in the query")
    series_id: uuid.UUID
    layer: explorer.Layer = Field(
        default="raw", description="raw, or corrected: the highest approved correction over raw"
    )


class QueryIn(BaseModel):
    """Body of `POST /api/explorer/query`."""

    model_config = ConfigDict(extra="forbid")

    sql: str = Field(description=f"One SELECT statement, 1 to {explorer.MAX_SQL_CHARS} characters")
    tables: list[TableIn] = Field(description=f"1 to {explorer.MAX_TABLES} tables")
    start: AwareDatetime = Field(description="Start of the window, with a zone")
    end: AwareDatetime = Field(description="End of the window (exclusive), with a zone")


class ColumnOut(BaseModel):
    """A column of the result: its name and its Arrow type."""

    name: str
    type: str


class TableOut(BaseModel):
    """A table the query read and the rows it held in the window."""

    name: str
    rows: int


class QueryOut(BaseModel):
    """The result of a query: rows of JSON values in column order."""

    columns: list[ColumnOut]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: int
    tables: list[TableOut]


def _runner(request: Request) -> QueryRunner:
    """The process's query runner; 404 when the Explorer is switched off."""
    found: QueryRunner | None = request.app.state.explorer
    if found is None:
        raise HTTPException(status_code=404, detail="not found")
    return found


def _refused(exc: ExplorerError) -> HTTPException:
    """The answer of a refused query: its status, its code and its message."""
    status = STATUS.get(exc.code)
    if status is None:
        return HTTPException(status_code=500, detail={"code": exc.code, "message": FAILED})
    return HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc)})


async def _answer(
    request: Request,
    session: AsyncSession,
    scope: Scope,
    runner: QueryRunner,
    body: QueryIn,
    seen: dict[str, int],
) -> QueryOut:
    """Validate, bound, read and run; `seen` takes what the log line names on any ending."""
    settings = request.app.state.settings
    tables = [explorer.TableRef(t.name, t.series_id, t.layer) for t in body.tables]
    query = explorer.validate(body.sql, tables, body.start, body.end)
    try:
        found = await explorer.sources(session, scope, query)
    except explorer.SeriesNotFoundError as exc:
        raise HTTPException(status_code=404, detail="series not found") from exc
    explorer.check_rows(sum(s.estimated_rows for s in found), settings.explorer_max_input_rows)
    with runner.slot():
        try:
            read = await explorer.read_tables(
                request.app.state.run_cache,
                found,
                query.start_ns,
                query.end_ns,
                settings.explorer_max_input_rows,
            )
        except CacheError as exc:
            # The store's own message goes to the log only: it names hosts and buckets.
            log.warning("explorer.cache_read_failed", error=str(exc))
            raise HTTPException(status_code=503, detail="cache_unavailable") from exc
        seen["input_rows"] = sum(t.table.num_rows for t in read)
        outcome: Outcome = await runner.run(query.sql, read)
    seen["result_rows"] = len(outcome.rows)
    seen["elapsed_ms"] = outcome.elapsed_ms
    return QueryOut(
        columns=[ColumnOut(**c) for c in outcome.columns],
        rows=outcome.rows,
        row_count=len(outcome.rows),
        truncated=outcome.truncated,
        elapsed_ms=outcome.elapsed_ms,
        tables=[TableOut(name=t.name, rows=t.table.num_rows) for t in read],
    )


@router.post("/query", response_model=QueryOut)
async def run_query(
    request: Request,
    body: QueryIn,
    scope: ReadScope,
    session: Annotated[AsyncSession, Depends(get_session)],
    principal: Annotated[Principal, Depends(get_principal)],
) -> QueryOut:
    """Run one SELECT over up to eight series of the workspace in a time window.

    Each table has the columns `ts`, `value` and `quality`. 422 with a `code` for a request
    or a statement that is refused, 408 `explorer_timeout`, 429 `explorer_busy`, 404 for a
    series that is not in the workspace, 503 when the cache cannot be read.
    """
    runner = _runner(request)
    seen: dict[str, int] = {}
    outcome = "failed"
    try:
        answer = await explorer.unless_disconnected(
            _answer(request, session, scope, runner, body, seen), request.is_disconnected
        )
        outcome = "client_gone" if answer is None else "ok"
    except ExplorerError as exc:
        outcome = exc.code
        raise _refused(exc) from exc
    except HTTPException as exc:
        outcome = f"http_{exc.status_code}"
        raise
    finally:
        log.info(
            "explorer.query",
            workspace_id=str(scope.workspace_id),
            user_id=str(principal.user_id),
            token_id=None if principal.grant is None else str(principal.grant.token_id),
            tables=len(body.tables),
            input_rows=seen.get("input_rows"),
            result_rows=seen.get("result_rows"),
            elapsed_ms=seen.get("elapsed_ms"),
            outcome=outcome,
            # `surrogatepass`: a refused request with broken Unicode is logged too.
            sql_sha256=hashlib.sha256(body.sql.encode("utf-8", "surrogatepass")).hexdigest(),
        )
    if answer is None:
        # Nobody reads this: the client is gone and its query was killed.
        raise HTTPException(status_code=499, detail="client closed the request")
    return answer


def make_runner(settings: Settings) -> QueryRunner | None:
    """The runner of an api process from its settings; None when the Explorer is off."""
    if not settings.explorer_enabled:
        return None
    return QueryRunner(
        explorer_runner.Limits(
            timeout_s=float(settings.explorer_timeout_s),
            max_result_rows=settings.explorer_max_result_rows,
            memory_mb=settings.explorer_memory_mb,
            max_concurrent=settings.explorer_max_concurrent,
        )
    )
