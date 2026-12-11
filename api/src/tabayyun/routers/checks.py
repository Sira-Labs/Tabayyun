"""Check execution endpoints (stateless, sprint 2).

`POST /api/checks/run` accepts a CSV upload and runs the built-in checks on it. Persistence,
scheduling and authorization arrive with the workspace model.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from tabayyun import core
from tabayyun.services import suites as suites_service
from tabayyun.services.runs import MAX_UPLOAD_BYTES, UploadError, parse_upload
from tabayyun.services.timeconv import CORE_NS_MAX, CORE_NS_MIN

router = APIRouter(prefix="/api/checks", tags=["checks"])


@router.get("")
async def list_checks() -> list[str]:
    """Ids of the built-in checks."""
    return core.builtin_checks()


@router.get("/catalogue")
async def check_catalogue(request: Request) -> list[dict[str, Any]]:
    """Every check: its scope (`series` or `group`), default parameters, the parameters
    decided at run time with where they come from (spec 027), and its `origin`: `builtin`, or
    `plugin` with the check's dimension, summary and plugin (spec 046)."""
    return list(suites_service.catalogue(request.app.state.plugins).values())


@router.post("/run", response_model=core.CheckReport)
async def run_checks(
    file: Annotated[UploadFile, File(description="CSV with a timestamp column and a value column")],
    series_id: Annotated[str, Form(min_length=1, max_length=256)] = "uploaded",
    unit: Annotated[str | None, Form(max_length=32)] = None,
    ts_col: Annotated[str, Form(max_length=128)] = "ts",
    value_col: Annotated[str, Form(max_length=128)] = "value",
    quality_col: Annotated[str | None, Form(max_length=128)] = None,
    ingest_col: Annotated[str | None, Form(max_length=128)] = None,
    physical_min: Annotated[float | None, Form()] = None,
    physical_max: Annotated[float | None, Form()] = None,
    now_ns: Annotated[int | None, Form(ge=CORE_NS_MIN, le=CORE_NS_MAX)] = None,
    ts_unit: Annotated[core.TsUnit, Form(description="Unit of epoch integer timestamps")] = "auto",
) -> core.CheckReport:
    """Run the built-in checks on an uploaded CSV without storing anything."""
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    try:
        table = parse_upload(
            data,
            ts_col=ts_col,
            value_col=value_col,
            quality_col=quality_col or None,
            ingest_col=ingest_col or None,
            ts_unit=ts_unit,
        ).table
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    meta = core.SeriesMetaIn(
        id=series_id, unit=unit or None, physical_min=physical_min, physical_max=physical_max
    )
    try:
        return core.run_checks(
            table,
            meta,
            now_ns=now_ns,
            ts_col=ts_col,
            value_col=value_col,
            quality_col=quality_col or None,
            ingest_col=ingest_col or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
