"""Check suite endpoints (spec 027): suites, their thresholds, and starting a run now; the
suite's YAML form (spec 047)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.auth.deps import client_ip
from tabayyun.authz import Principal, ReadScope, WriteScope, get_principal, get_session
from tabayyun.db.models import CheckSuite, Run
from tabayyun.plugins import is_plugin_id
from tabayyun.plugins.registry import Registry
from tabayyun.routers.runs import RunCreated, dispatch_dataset_run
from tabayyun.services import asset_types as asset_types_service
from tabayyun.services import presets as presets_service
from tabayyun.services import series as series_service
from tabayyun.services import suite_yaml
from tabayyun.services import suites as suites_service
from tabayyun.services.admin import audit
from tabayyun.services.datasets import DatasetError

router = APIRouter(prefix="/api/suites", tags=["suites"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]


def _plugins(request: Request) -> Registry:
    """The plugins this API process loaded at start (spec 046)."""
    registry: Registry = request.app.state.plugins
    return registry


PluginsDep = Annotated[Registry, Depends(_plugins)]
ActorDep = Annotated[Principal, Depends(get_principal)]


class CheckBody(BaseModel):
    """One check of a suite in a request."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)
    # Rules per series (spec 047), `{where, params}` or `{where, skip: true}`; their shape is
    # validated with the checks, so that the JSON and the YAML form answer alike.
    rules: list[dict[str, Any]] = Field(default_factory=list)


class SuiteYaml(BaseModel):
    """A suite's YAML form (spec 047), as `GET …/yaml` returns and `PUT …/yaml` takes it."""

    model_config = ConfigDict(extra="forbid")

    yaml: str


class SuiteCreate(BaseModel):
    """Body of `POST /api/suites`."""

    model_config = ConfigDict(extra="forbid")

    name: str
    dataset_id: uuid.UUID
    schedule: str | None = None
    enabled: bool = True
    checks: list[CheckBody] | None = None
    # A VEE rule preset (spec 056) the checks start with; cannot be combined with `checks`.
    preset: str | None = None


class SuitePatch(BaseModel):
    """Body of `PATCH /api/suites/{id}`: any of the fields; `schedule: null` removes it."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    dataset_id: uuid.UUID | None = None
    schedule: str | None = None
    enabled: bool | None = None
    checks: list[CheckBody] | None = None


class ThresholdOut(BaseModel):
    """A parameter of a check with the value that applies and where it comes from."""

    param: str
    value: Any
    source: str = Field(description="override, default, metadata or baseline")
    note: str | None


class SuiteCheckOut(BaseModel):
    """One check of a stored suite."""

    id: str
    scope: str
    enabled: bool
    params: dict[str, Any]
    thresholds: list[ThresholdOut]
    rules: list[dict[str, Any]] = Field(
        default_factory=list,
        description="rules per series (spec 047): `{where, params}` or `{where, skip: true}`; "
        "the first that matches a series decides",
    )
    origin: str = Field(default=suites_service.BUILTIN, description="builtin or plugin")
    installed: bool = Field(
        default=True,
        description="false for a plugin check whose plugin is no longer installed on this host; "
        "a run lists it under its skipped checks",
    )


class NamedRef(BaseModel):
    """Something by id and name."""

    id: str
    name: str


class SeriesThresholdOut(BaseModel):
    """A parameter of a check on one series (spec 089): the value that applies and where it
    comes from."""

    param: str
    value: Any
    source: str = Field(
        description="rule (a rule of the suite's check that matches the series), override (the "
        "suite's check sets it), template (the series' asset type sets it), metadata or "
        "baseline (the core decides it at run time), default"
    )
    note: str | None
    asset_type: NamedRef | None = Field(description="the asset type, for the source `template`")
    rule: int | None = Field(description="the rule's index from 0, for the source `rule`")


class SeriesCheckOut(BaseModel):
    """One enabled check of a suite on one series."""

    id: str
    runs: bool = Field(description="false when a rule keeps the check from running on the series")
    rule: int | None = Field(description="the index of the rule that matched the series, if any")
    thresholds: list[SeriesThresholdOut]


class SeriesRef(BaseModel):
    """The series a resolution is for."""

    id: str
    name: str
    asset_type: NamedRef | None


class SeriesThresholds(BaseModel):
    """How a suite's next run resolves its checks for one series (spec 089)."""

    series: SeriesRef
    checks: list[SeriesCheckOut]


class LastRunOut(BaseModel):
    """The newest run of a suite."""

    id: str
    status: str
    created_at: datetime


class SuiteOut(BaseModel):
    """A suite as the API returns it."""

    id: str
    name: str
    dataset_id: str | None
    dataset_name: str | None
    schedule: str | None
    enabled: bool
    checks: list[SuiteCheckOut]
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_run: LastRunOut | None
    created_at: datetime
    updated_at: datetime


class SuiteList(BaseModel):
    """One page of suites and the cursor of the next page, if any."""

    items: list[SuiteOut]
    next_cursor: str | None


class PresetCheckOut(BaseModel):
    """One check a VEE rule preset names, with the citation of each of its values (spec 056)."""

    id: str
    params: dict[str, Any]
    sources: dict[str, str]


class PresetOut(BaseModel):
    """A VEE rule preset (spec 056): a standard's published thresholds as a suite template."""

    id: str
    name: str
    standard: str
    summary: str
    checks: list[PresetCheckOut]


class PresetList(BaseModel):
    """The VEE rule presets, in the order of the spec's table."""

    items: list[PresetOut]


def _actor(request: Request, principal: Principal) -> audit.Actor:
    return audit.Actor(
        user_id=principal.user_id,
        org_id=principal.org_id,
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _parse_id(suite_id: str) -> uuid.UUID:
    """A malformed id is simply not found (404)."""
    try:
        return uuid.UUID(suite_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="suite not found") from exc


def _unprocessable(exc: suites_service.SuiteError) -> HTTPException:
    return HTTPException(
        status_code=422, detail=[{"loc": ["body", exc.field], "msg": exc.message, "type": "value_error"}]
    )


def _unprocessable_yaml(exc: suites_service.SuiteError | suite_yaml.SuiteYamlError) -> HTTPException:
    """A 422 of the YAML routes: the message starts with the place in the document
    (`checks[1].for_each[0].where.unit: …`), or carries the line for text that is not YAML."""
    if isinstance(exc, suites_service.SuiteError):
        msg = f"{suite_yaml.yaml_place(exc.place)}: {exc.detail}"
    else:
        msg = str(exc)
    return HTTPException(
        status_code=422, detail=[{"loc": ["body", "yaml"], "msg": msg, "type": "value_error"}]
    )


def _conflict() -> HTTPException:
    return HTTPException(status_code=409, detail="a suite with this name already exists")


def _suite_out(
    suite: CheckSuite, dataset_name: str | None, last_run: Run | None, plugins: Registry
) -> SuiteOut:
    known = suites_service.catalogue(plugins)
    checks = []
    for check in suite.checks:
        info = known.get(check["id"])
        if info is None and is_plugin_id(check["id"]):
            # The plugin was removed after the suite named its check: the suite still shows
            # it, with the parameters it stored, and a run skips it as not installed.
            params = check.get("params") or {}
            checks.append(
                SuiteCheckOut(
                    id=check["id"],
                    scope="series",
                    enabled=bool(check.get("enabled", True)),
                    params=params,
                    thresholds=[
                        ThresholdOut(param=p, value=v, source="override", note=None)
                        for p, v in params.items()
                    ],
                    rules=check.get("rules") or [],
                    origin=suites_service.PLUGIN,
                    installed=False,
                )
            )
            continue
        if info is None:  # a check a later version no longer ships
            continue
        thresholds = [
            ThresholdOut(param=t.param, value=t.value, source=t.source, note=t.note)
            for t in suites_service.thresholds(check, info)
        ]
        checks.append(
            SuiteCheckOut(
                id=check["id"],
                scope=info["scope"],
                enabled=bool(check.get("enabled", True)),
                params=check.get("params") or {},
                thresholds=thresholds,
                rules=check.get("rules") or [],
                origin=info["origin"],
            )
        )
    return SuiteOut(
        id=str(suite.id),
        name=suite.name,
        dataset_id=None if suite.dataset_id is None else str(suite.dataset_id),
        dataset_name=dataset_name,
        schedule=suite.schedule,
        enabled=suite.enabled,
        checks=checks,
        next_run_at=suite.next_run_at,
        last_run_at=suite.last_run_at,
        last_run=None
        if last_run is None
        else LastRunOut(id=str(last_run.id), status=last_run.status, created_at=last_run.created_at),
        created_at=suite.created_at,
        updated_at=suite.updated_at,
    )


async def _out(session: AsyncSession, suites: list[CheckSuite], plugins: Registry) -> list[SuiteOut]:
    names = await suites_service.dataset_names(
        session, [s.dataset_id for s in suites if s.dataset_id is not None]
    )
    last = await suites_service.last_runs(session, [s.id for s in suites])
    return [
        _suite_out(s, names.get(s.dataset_id) if s.dataset_id else None, last.get(s.id), plugins)
        for s in suites
    ]


async def _suite_or_404(session: AsyncSession, scope: Any, suite_id: str) -> CheckSuite:
    suite = await suites_service.get_suite(session, scope, _parse_id(suite_id))
    if suite is None:
        raise HTTPException(status_code=404, detail="suite not found")
    return suite


def _checks(checks: list[CheckBody] | None) -> list[dict[str, Any]] | None:
    return None if checks is None else [c.model_dump() for c in checks]


@router.post("", response_model=SuiteOut, status_code=201)
async def create_suite(
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    plugins: PluginsDep,
    body: SuiteCreate,
) -> SuiteOut:
    """Create a suite. Without `checks` it runs every built-in check with its defaults; with
    `preset` (spec 056) the checks start with the VEE rule preset's values."""
    try:
        suite = await suites_service.create_suite(
            session,
            scope,
            name=body.name,
            dataset_id=body.dataset_id,
            schedule=body.schedule,
            enabled=body.enabled,
            checks=_checks(body.checks),
            now=datetime.now(UTC),
            plugins=plugins,
            preset=body.preset,
        )
    except suites_service.SuiteError as exc:
        raise _unprocessable(exc) from exc
    except suites_service.SuiteNameTakenError as exc:
        raise _conflict() from exc
    await audit.record(
        session,
        _actor(request, principal),
        "suite.created",
        "suite",
        suite.id,
        workspace_id=scope.workspace_id,
        details={"name": suite.name, "schedule": suite.schedule},
    )
    return (await _out(session, [suite], plugins))[0]


@router.post("/yaml", response_model=SuiteOut, status_code=201)
async def create_suite_from_yaml(
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    plugins: PluginsDep,
    body: SuiteYaml,
) -> SuiteOut:
    """Create a suite from its YAML form (spec 047). 422 names the place in the document."""
    try:
        doc = suite_yaml.parse(body.yaml)
        suite = await suites_service.create_from_document(
            session, scope, doc, now=datetime.now(UTC), plugins=plugins
        )
    except (suites_service.SuiteError, suite_yaml.SuiteYamlError) as exc:
        raise _unprocessable_yaml(exc) from exc
    except suites_service.SuiteNameTakenError as exc:
        raise _conflict() from exc
    await audit.record(
        session,
        _actor(request, principal),
        "suite.created",
        "suite",
        suite.id,
        workspace_id=scope.workspace_id,
        details={"name": suite.name, "schedule": suite.schedule, "from": "yaml"},
    )
    return (await _out(session, [suite], plugins))[0]


@router.get("", response_model=SuiteList)
async def list_suites(
    session: SessionDep,
    scope: ReadScope,
    plugins: PluginsDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    cursor: str | None = None,
) -> SuiteList:
    """Suites newest first."""
    try:
        rows, next_cursor = await suites_service.list_suites(session, scope, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SuiteList(items=await _out(session, rows, plugins), next_cursor=next_cursor)


@router.get("/presets", response_model=PresetList)
async def list_presets(scope: ReadScope) -> PresetList:
    """The VEE rule presets (spec 056) a new suite can be created from. Before `/{suite_id}`
    in this module, so that `presets` is not read as a suite id."""
    return PresetList(items=[PresetOut.model_validate(item) for item in presets_service.listed()])


@router.get("/{suite_id}", response_model=SuiteOut)
async def get_suite(suite_id: str, session: SessionDep, scope: ReadScope, plugins: PluginsDep) -> SuiteOut:
    """One suite with its checks and thresholds."""
    return (await _out(session, [await _suite_or_404(session, scope, suite_id)], plugins))[0]


@router.get("/{suite_id}/yaml", response_model=SuiteYaml)
async def get_suite_yaml(
    suite_id: str, session: SessionDep, scope: ReadScope, plugins: PluginsDep
) -> SuiteYaml:
    """The suite in its YAML form (spec 047): checks in stored order, defaults left out, the
    dataset by name."""
    suite = await _suite_or_404(session, scope, suite_id)
    return SuiteYaml(yaml=await suites_service.export_yaml(session, suite, plugins))


@router.get("/{suite_id}/thresholds", response_model=SeriesThresholds)
async def get_series_thresholds(
    suite_id: str,
    session: SessionDep,
    scope: ReadScope,
    plugins: PluginsDep,
    series_id: Annotated[str | None, Query(description="the series to resolve for (a UUID)")] = None,
) -> SeriesThresholds:
    """Why this threshold, for one series (spec 089): for every enabled single-series check
    of the suite, each parameter's value on that series and its source (a rule of the suite,
    the suite, the series' asset type, metadata, baseline or default), or that a rule keeps
    the check from running there. 404 for a series that is not the workspace's; 422 without
    `series_id` or for one that is no UUID."""
    # The suite first: an id of another workspace is not found, whatever the query says.
    suite = await _suite_or_404(session, scope, suite_id)
    try:
        wanted = uuid.UUID(series_id or "")
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=[{"loc": ["query", "series_id"], "msg": "must be a series id", "type": "value_error"}],
        ) from exc
    series = await series_service.get_series(session, scope, wanted)
    if series is None:
        raise HTTPException(status_code=404, detail="series not found")
    resolved = await suites_service.thresholds_for_series(session, scope, suite, series, plugins)
    names = await asset_types_service.names(session, [series.asset_type_id])
    asset_type = (
        NamedRef(id=str(series.asset_type_id), name=names[series.asset_type_id])
        if series.asset_type_id in names
        else None
    )
    return SeriesThresholds(
        series=SeriesRef(id=str(series.id), name=series.name, asset_type=asset_type),
        checks=[
            SeriesCheckOut(
                id=check.id,
                runs=check.runs,
                rule=check.rule,
                thresholds=[
                    SeriesThresholdOut(
                        param=t.param,
                        value=t.value,
                        source=t.source,
                        note=t.note,
                        asset_type=None if t.asset_type is None else NamedRef(**t.asset_type),
                        rule=t.rule,
                    )
                    for t in check.thresholds
                ],
            )
            for check in resolved
        ],
    )


@router.put("/{suite_id}/yaml", response_model=SuiteOut)
async def put_suite_yaml(
    suite_id: str,
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    plugins: PluginsDep,
    body: SuiteYaml,
) -> SuiteOut:
    """Replace the suite's name, dataset, schedule, switch and checks with the YAML's, in one
    transaction; audited as a suite update. 422 names the place in the document."""
    suite = await _suite_or_404(session, scope, suite_id)
    try:
        doc = suite_yaml.parse(body.yaml)
        changed = await suites_service.replace_from_document(
            session, scope, suite, doc, now=datetime.now(UTC), plugins=plugins
        )
    except (suites_service.SuiteError, suite_yaml.SuiteYamlError) as exc:
        raise _unprocessable_yaml(exc) from exc
    except suites_service.SuiteNameTakenError as exc:
        raise _conflict() from exc
    if changed:
        await audit.record(
            session,
            _actor(request, principal),
            "suite.updated",
            "suite",
            suite.id,
            workspace_id=scope.workspace_id,
            details={**changed, "from": "yaml"},
        )
    return (await _out(session, [suite], plugins))[0]


@router.patch("/{suite_id}", response_model=SuiteOut)
async def patch_suite(
    suite_id: str,
    request: Request,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
    plugins: PluginsDep,
    body: SuitePatch,
) -> SuiteOut:
    """Change any of name, dataset, schedule, enabled and checks."""
    suite = await _suite_or_404(session, scope, suite_id)
    changes = body.model_dump(exclude_unset=True)
    for field in ("name", "dataset_id", "enabled", "checks"):
        if field in changes and changes[field] is None:
            raise _unprocessable(suites_service.SuiteError(field, "must not be null"))
    try:
        changed = await suites_service.patch_suite(
            session, scope, suite, changes, now=datetime.now(UTC), plugins=plugins
        )
    except suites_service.SuiteError as exc:
        raise _unprocessable(exc) from exc
    except suites_service.SuiteNameTakenError as exc:
        raise _conflict() from exc
    if changed:
        await audit.record(
            session,
            _actor(request, principal),
            "suite.updated",
            "suite",
            suite.id,
            workspace_id=scope.workspace_id,
            details=changed,
        )
    return (await _out(session, [suite], plugins))[0]


@router.delete("/{suite_id}", status_code=204)
async def delete_suite(
    suite_id: str, request: Request, session: SessionDep, scope: WriteScope, principal: ActorDep
) -> Response:
    """Delete a suite. Its runs stay."""
    suite = await _suite_or_404(session, scope, suite_id)
    name = suite.name
    await suites_service.delete_suite(session, suite)
    await audit.record(
        session,
        _actor(request, principal),
        "suite.deleted",
        "suite",
        suite.id,
        workspace_id=scope.workspace_id,
        details={"name": name},
    )
    return Response(status_code=204)


@router.post("/{suite_id}/runs", response_model=RunCreated, status_code=202)
async def run_suite_now(
    suite_id: str,
    request: Request,
    background: BackgroundTasks,
    session: SessionDep,
    scope: WriteScope,
    principal: ActorDep,
) -> RunCreated:
    """Start a run of the suite now, whatever its schedule. 409 `no_dataset` without a dataset."""
    suite = await _suite_or_404(session, scope, suite_id)
    try:
        run = await suites_service.start_run(session, scope, suite, now=datetime.now(UTC))
    except suites_service.NoDatasetError as exc:
        raise HTTPException(status_code=409, detail="no_dataset") from exc
    except DatasetError as exc:  # the dataset's window lies outside the core's range
        raise HTTPException(status_code=422, detail=exc.message) from exc
    await audit.record(
        session,
        _actor(request, principal),
        "suite.run_started",
        "suite",
        suite.id,
        workspace_id=scope.workspace_id,
        details={"run_id": str(run.id)},
    )
    return await dispatch_dataset_run(request, background, session, scope, run)
