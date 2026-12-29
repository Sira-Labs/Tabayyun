"""Publish targets and publications (spec 038, ADR-0019): a workspace names where its
corrected series are copied to, and every approval, or an editor by hand, writes a series'
corrected layer there.

What is written is always the whole series at its highest approved version when the
publication runs: the raw rows of the series' extent with the approved corrections laid over
them. A target is a folder under the publish root, Tabayyun's own `published_samples` table,
or (spec 085, ADR-0033) a PI or OPC UA source, where the series goes into a tag of its own
that the target's mapping names. The tag a series is read from is never written: a mapping
that names one is refused when the target is saved, and `_guarded_tag` refuses it again
immediately before every write. A correction's status does not change. How a
publication ended is its row in `publications`: a failure is a recorded state, never an error
of the approval or of the job.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import structlog
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tabayyun import connectors, secrets
from tabayyun.authz.scope import Scope
from tabayyun.connectors import (
    BATCH_SCHEMA,
    ConnectorError,
    NetPolicy,
    WriteInterruptedError,
    WriteRefusedError,
)
from tabayyun.db.models import (
    PUBLISH_TARGET_TYPES,
    Correction,
    Publication,
    PublishedSample,
    PublishTarget,
    Series,
    Source,
    SourceCredentials,
    User,
)
from tabayyun.jobs.names import PUBLISH_CORRECTION_TASK, PUBLISH_SERIES_TASK
from tabayyun.jobs.partitions import run_queue
from tabayyun.services import corrections, publish_files, publish_tags, series_chart
from tabayyun.services import series as series_service
from tabayyun.services.cache import CacheError, RunCache
from tabayyun.services.runs import DEFER_JOB_SQL, job_lock

log = structlog.get_logger()

PARQUET = "parquet"
SQL_TABLE = "sql_table"
SQL_LOCATION = "published_samples"
MAX_NAME = 100
# The unique index that gives a folder to one Parquet target of a workspace (migration 0022).
FOLDER_INDEX = "uq_publish_targets_workspace_id_folder"
# Rows of one INSERT into `published_samples`.
INSERT_CHUNK = 20_000

# Failure codes of a publication (`publications.error`).
TOO_LARGE = "too_large"
NO_DATA = "no_data"
CACHE_UNAVAILABLE = "cache_unavailable"
WRITE_FAILED = "write_failed"
NOT_CORRECTED = "not_corrected"
TARGET_DISABLED = "target_disabled"
# And of a publication into a historian (spec 085), besides the connector's own refusals.
NO_TAG = "no_tag"
OTHER_SOURCE = "other_source"
UNKNOWN_SOURCE = "unknown_source"
WOULD_WRITE_SOURCE = "would_write_source"
SOURCE_UNREACHABLE = "source_unreachable"

# Two publications of one series to one target run one after the other (behaviour 5): the
# lock is held to the end of the transaction that writes.
LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
# COPY is refused on a table with row-level security, so rows go in as arrays. `ts` is the
# instant rounded down to the microsecond, added in two exact parts.
INSERT_SQL = text(
    "INSERT INTO published_samples "
    "(org_id, workspace_id, target_id, series_id, ts_ns, ts, value, quality, version) "
    "SELECT :org_id, :workspace_id, :target_id, :series_id, t.ts_ns, "
    "timestamptz 'epoch' + (t.us / 1000000) * interval '1 second' "
    "+ (t.us % 1000000) * interval '1 microsecond', t.value, t.quality, :version "
    "FROM (SELECT ts_ns, (ts_ns - (((ts_ns % 1000) + 1000) % 1000)) / 1000 AS us, value, quality "
    "FROM unnest(CAST(:ts AS bigint[]), CAST(:value AS double precision[]), "
    "CAST(:quality AS smallint[])) AS u(ts_ns, value, quality)) t"
)


class TargetError(Exception):
    """A publish target or a publication request that is refused; `code` is the 422's detail."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _FailedError(Exception):
    """A publication that ends as `failed`; `code` is stored on it, and `rows` when a
    historian took some rows before it refused."""

    def __init__(self, code: str, version: int | None = None, rows: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.version = version
        self.rows = rows


@dataclass(frozen=True)
class Deps:
    """What writing a publication needs: the cache, the publish root and the row limit; for
    a historian target also the network policy and the keyring its source's connection uses."""

    cache: RunCache
    root: Path
    max_rows: int
    net: NetPolicy | None = None
    keyring: secrets.Keyring | None = None


# Targets


def validate_name(name: object) -> str:
    """A target's name, trimmed: 1 to 100 characters.

    Raises:
        TargetError: `invalid_name`.
    """
    trimmed = name.strip() if isinstance(name, str) else ""
    if not 1 <= len(trimmed) <= MAX_NAME:
        raise TargetError("invalid_name")
    return trimmed


def validate_config(type_: str, config: object) -> dict[str, Any]:
    """The config of a target of `type_` as stored. For a historian target this is its shape
    only; `_historian_config` checks it against the workspace.

    Raises:
        TargetError: `unknown_type`; `invalid_folder` for a Parquet target whose config is
            not exactly a valid folder; `invalid_config` for a table target with any setting;
            for a historian target `invalid_config`, `unknown_source`, `invalid_suffix`,
            `invalid_tags`, `no_mapping`.
    """
    if type_ not in PUBLISH_TARGET_TYPES:
        raise TargetError("unknown_type")
    if type_ in publish_tags.HISTORIAN_TYPES:
        try:
            return publish_tags.validate_shape(config)
        except publish_tags.ConfigError as exc:
            raise TargetError(exc.code) from exc
    given = config if isinstance(config, Mapping) else None
    if type_ == SQL_TABLE:
        if given is None or given:
            raise TargetError("invalid_config")
        return {}
    if given is None or set(given) != {"folder"}:
        raise TargetError("invalid_folder")
    try:
        return {"folder": publish_files.validate_folder(given["folder"])}
    except publish_files.FolderError as exc:
        raise TargetError("invalid_folder") from exc


async def list_targets(session: AsyncSession, scope: Scope) -> list[PublishTarget]:
    """The workspace's targets by name."""
    stmt = (
        select(PublishTarget)
        .where(PublishTarget.workspace_id == scope.workspace_id)
        .order_by(func.lower(PublishTarget.name), PublishTarget.id)
    )
    return list((await session.execute(stmt)).scalars())


async def get_target(session: AsyncSession, scope: Scope, target_id: uuid.UUID) -> PublishTarget | None:
    """The target in the scope's workspace, or None."""
    stmt = select(PublishTarget).where(
        PublishTarget.id == target_id, PublishTarget.workspace_id == scope.workspace_id
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def _name_taken(session: AsyncSession, scope: Scope, name: str, but: uuid.UUID | None = None) -> bool:
    stmt = select(PublishTarget.id).where(
        PublishTarget.workspace_id == scope.workspace_id, PublishTarget.name == name
    )
    if but is not None:
        stmt = stmt.where(PublishTarget.id != but)
    return (await session.execute(stmt.limit(1))).first() is not None


async def _folder_taken(
    session: AsyncSession, scope: Scope, config: Mapping[str, Any], but: uuid.UUID | None = None
) -> bool:
    """Whether another Parquet target of the workspace already writes to the config's folder."""
    folder = config.get("folder")
    if folder is None:
        return False
    stmt = select(PublishTarget.id).where(
        PublishTarget.workspace_id == scope.workspace_id,
        PublishTarget.type == PARQUET,
        PublishTarget.config["folder"].astext == folder,
    )
    if but is not None:
        stmt = stmt.where(PublishTarget.id != but)
    return (await session.execute(stmt.limit(1))).first() is not None


async def _source(
    session: AsyncSession,
    org_id: uuid.UUID,
    workspace_id: uuid.UUID,
    type_: str,
    config: Mapping[str, Any],
    *,
    lock: bool = False,
) -> Source | None:
    """The source a historian target's config names: of the target's type, in the workspace.

    With `lock` the row is read `FOR SHARE`: until the caller's transaction ends, a change of
    the source (its config, `enabled`) waits, so what was read is what the source is.
    """
    try:
        source_id = uuid.UUID(str(config.get("source_id")))
    except ValueError:
        return None
    stmt = select(Source).where(
        Source.id == source_id,
        Source.org_id == org_id,
        Source.workspace_id == workspace_id,
        Source.type == type_,
    )
    if lock:
        stmt = stmt.with_for_update(read=True)
    # As the row is now, also when this session has read the source before.
    return (await session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()


async def _read_tags(session: AsyncSession, source: Source) -> tuple[list[str], list[str]]:
    """The tags that are read, and so never written, as they are now: the external ids of
    every series the source's workspace has on the source, and those of the series on the
    workspace's other sources of the same type (which may reach the same historian)."""
    stmt = (
        select(Series.external_id, Series.source_id)
        .join(Source, Source.id == Series.source_id)
        .where(
            Source.org_id == source.org_id,
            Source.workspace_id == source.workspace_id,
            Source.type == source.type,
            Series.org_id == source.org_id,
            Series.workspace_id == source.workspace_id,
        )
    )
    own: list[str] = []
    elsewhere: list[str] = []
    for external_id, source_id in (await session.execute(stmt)).all():
        (own if source_id == source.id else elsewhere).append(external_id)
    return own, elsewhere


async def _is_read(session: AsyncSession, source: Source, tags: Iterable[str]) -> bool:
    """Whether one of `tags`, written through `source`, is a tag a series is read from: on the
    source, or on another source of its type in the workspace."""
    own, elsewhere = await _read_tags(session, source)
    return any(publish_tags.reads_from(source.type, source.config, tag, own, elsewhere) for tag in tags)


async def _historian_config(
    session: AsyncSession, scope: Scope, type_: str, stored: dict[str, Any]
) -> dict[str, Any]:
    """A historian target's config (already of the right shape) checked against the workspace:
    its source, the series of its tags map, and that no mapped tag is one a series is read
    from (the first of the guards of spec 085).

    Raises:
        TargetError: `unknown_source`; `invalid_tags` for a series that is not the
            workspace's or a tag that is none; `maps_to_source`.
    """
    source = await _source(session, scope.org_id, scope.workspace_id, type_, stored)
    if source is None:
        raise TargetError(UNKNOWN_SOURCE)
    tags: Mapping[str, str] = stored.get("tags", {})
    if not tags:
        return stored
    wanted = [uuid.UUID(series_id) for series_id in tags]
    known = set(
        (
            await session.execute(
                select(Series.id).where(
                    Series.id.in_(wanted),
                    Series.org_id == scope.org_id,
                    Series.workspace_id == scope.workspace_id,
                )
            )
        ).scalars()
    )
    if known != set(wanted):
        raise TargetError("invalid_tags")
    if not all(publish_tags.well_formed(type_, source.config, tag) for tag in tags.values()):
        raise TargetError("invalid_tags")
    if await _is_read(session, source, tags.values()):
        raise TargetError("maps_to_source")
    return stored


async def create_target(
    session: AsyncSession,
    scope: Scope,
    *,
    name: str,
    type_: str,
    config: object,
    enabled: bool,
    user_id: uuid.UUID | None,
) -> PublishTarget:
    """Store a new target.

    Raises:
        TargetError: `invalid_name`, `unknown_type`, `invalid_folder`, `invalid_config`,
            `name_taken`; `folder_taken` for a folder another target of the workspace has;
            for a historian target `unknown_source`, `invalid_suffix`, `invalid_tags`,
            `no_mapping`, `maps_to_source`.
    """
    stored = validate_config(type_, config)
    if type_ in publish_tags.HISTORIAN_TYPES:
        stored = await _historian_config(session, scope, type_, stored)
    trimmed = validate_name(name)
    if await _name_taken(session, scope, trimmed):
        raise TargetError("name_taken")
    if await _folder_taken(session, scope, stored):
        raise TargetError("folder_taken")
    target = PublishTarget(
        id=uuid.uuid4(),
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        name=trimmed,
        type=type_,
        config=stored,
        enabled=enabled,
        created_by=user_id,
    )
    await _flush_named(session, target)
    return target


async def change_target(
    session: AsyncSession, scope: Scope, target: PublishTarget, changes: Mapping[str, Any]
) -> PublishTarget:
    """Change the given ones of `name`, `config` and `enabled`; the type stays.

    Raises:
        TargetError: as `create_target`.
    """
    # Everything is checked before anything is set: a query would flush a half-changed row.
    stored = validate_config(target.type, changes["config"]) if "config" in changes else None
    if stored is not None and target.type in publish_tags.HISTORIAN_TYPES:
        stored = await _historian_config(session, scope, target.type, stored)
    trimmed = validate_name(changes["name"]) if "name" in changes else None
    if trimmed is not None and await _name_taken(session, scope, trimmed, but=target.id):
        raise TargetError("name_taken")
    if stored is not None and await _folder_taken(session, scope, stored, but=target.id):
        raise TargetError("folder_taken")
    if stored is not None:
        target.config = stored
    if trimmed is not None:
        target.name = trimmed
    if "enabled" in changes:
        target.enabled = bool(changes["enabled"])
    await _flush_named(session, target)
    return target


async def _flush_named(session: AsyncSession, target: PublishTarget) -> None:
    """Flush the target; the unique name and the unique folder decide between two requests
    at the same time."""
    try:
        async with session.begin_nested():
            session.add(target)
            await session.flush()
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        folder = getattr(diag, "constraint_name", None) == FOLDER_INDEX
        raise TargetError("folder_taken" if folder else "name_taken") from exc
    await session.refresh(target)


async def delete_target(session: AsyncSession, target: PublishTarget) -> None:
    """Delete the target; its publications and published samples go with it, files stay."""
    await session.delete(target)
    await session.flush()


def target_audit(target: PublishTarget) -> dict[str, Any]:
    """What an audit event says about a target; of a historian target's tags map, its size."""
    config = dict(target.config)
    if target.type in publish_tags.HISTORIAN_TYPES and "tags" in config:
        tags = config["tags"]
        config["tags"] = len(tags) if isinstance(tags, Mapping) else 0
    return {"name": target.name, "type": target.type, "config": config, "enabled": target.enabled}


def target_to_dict(target: PublishTarget) -> dict[str, Any]:
    """The API's form of a target."""
    return {
        "id": str(target.id),
        "name": target.name,
        "type": target.type,
        "config": target.config,
        "enabled": target.enabled,
        "created_at": target.created_at,
        "updated_at": target.updated_at,
    }


# Publications: requests and reads


async def request(
    session: AsyncSession,
    series: Series,
    target: PublishTarget,
    *,
    user_id: uuid.UUID | None,
    defer: bool,
    correction_id: uuid.UUID | None = None,
) -> Publication:
    """A queued publication of the series to the target by hand and, with `defer`, its job in
    the caller's transaction. `correction_id` names the approval that caused it (spec 059: a
    repair flow's publish step); None for a publication by hand.

    Raises:
        TargetError: `target_disabled`; `not_corrected` for a series without an approved
            correction; for a historian target `unknown_source` (its source is gone),
            `other_source` (the series is not of its source), `no_tag` (its mapping gives
            the series none).
    """
    if not target.enabled:
        raise TargetError(TARGET_DISABLED)
    if target.type in publish_tags.HISTORIAN_TYPES:
        try:
            await _tag_of(session, target, series)
        except _FailedError as exc:
            raise TargetError(exc.code) from exc
    if await corrections.latest_approved(session, series.id) is None:
        raise TargetError(NOT_CORRECTED)
    publication = _queued(series, target, correction_id=correction_id, user_id=user_id)
    session.add(publication)
    await session.flush()
    await session.refresh(publication)
    if defer:
        args = {"publication_id": str(publication.id), "org_id": str(series.org_id)}
        await session.execute(
            DEFER_JOB_SQL,
            {
                "queue": run_queue(series.workspace_id),
                "task": PUBLISH_SERIES_TASK,
                "lock": job_lock("publication", publication.id),
                "args": json.dumps(args),
            },
        )
    return publication


def _queued(
    series: Series, target: PublishTarget, *, correction_id: uuid.UUID | None, user_id: uuid.UUID | None
) -> Publication:
    return Publication(
        id=uuid.uuid4(),
        org_id=series.org_id,
        workspace_id=series.workspace_id,
        target_id=target.id,
        series_id=series.id,
        correction_id=correction_id,
        status="queued",
        requested_by=user_id,
    )


async def enqueue_correction(
    session: AsyncSession, correction_id: uuid.UUID, org_id: uuid.UUID, workspace_id: uuid.UUID
) -> None:
    """Queue the publication of an approved correction's series in the caller's transaction,
    so the job exists exactly when the approval does. It goes to the run queue of the
    correction's workspace under the lock `correction:<id>` (spec 091), which its
    `apply_repair` job held before it."""
    args = {"correction_id": str(correction_id), "org_id": str(org_id)}
    await session.execute(
        DEFER_JOB_SQL,
        {
            "queue": run_queue(workspace_id),
            "task": PUBLISH_CORRECTION_TASK,
            "lock": job_lock("correction", correction_id),
            "args": json.dumps(args),
        },
    )


async def get_publication(
    session: AsyncSession, publication_id: uuid.UUID
) -> tuple[Publication, PublishTarget] | None:
    """A publication with its target, or None."""
    stmt = (
        select(Publication, PublishTarget)
        .join(PublishTarget, PublishTarget.id == Publication.target_id)
        .where(Publication.id == publication_id)
    )
    row = (await session.execute(stmt)).first()
    return None if row is None else (row[0], row[1])


async def list_publications(
    session: AsyncSession, series_id: uuid.UUID, limit: int
) -> list[tuple[Publication, PublishTarget]]:
    """The series' publications with their targets, newest first."""
    stmt = (
        select(Publication, PublishTarget)
        .join(PublishTarget, PublishTarget.id == Publication.target_id)
        .where(Publication.series_id == series_id)
        .order_by(Publication.created_at.desc(), Publication.id.desc())
        .limit(limit)
    )
    return [(p, t) for p, t in (await session.execute(stmt)).all()]


async def user_names(session: AsyncSession, publications: Sequence[Publication]) -> dict[uuid.UUID, str]:
    """Display names of the people who asked for the publications."""
    ids = {p.requested_by for p in publications if p.requested_by is not None}
    if not ids:
        return {}
    rows = await session.execute(select(User.id, User.display_name).where(User.id.in_(ids)))
    return {user_id: name for user_id, name in rows.all()}


def publication_to_dict(
    publication: Publication, target: PublishTarget, names: Mapping[uuid.UUID, str]
) -> dict[str, Any]:
    """The API's form of a publication, with its target's name and type."""
    by = publication.requested_by
    return {
        "id": str(publication.id),
        "series_id": str(publication.series_id),
        "target": {"id": str(target.id), "name": target.name, "type": target.type},
        "correction_id": None if publication.correction_id is None else str(publication.correction_id),
        "version": publication.version,
        "status": publication.status,
        "rows": publication.rows,
        "location": publication.location,
        "error": publication.error,
        "requested_by": None if by is None else {"id": str(by), "name": names.get(by)},
        "created_at": publication.created_at,
        "finished_at": publication.finished_at,
    }


# Publications: the historian's tag (spec 085)


async def _tag_of(
    session: AsyncSession, target: PublishTarget, series: Series, *, lock: bool = False
) -> tuple[Source, str]:
    """The source a historian target writes through and the tag its mapping gives the series;
    `lock` as for `_source`.

    Raises:
        _FailedError: `unknown_source` (no such source of the target's type in its
            workspace), `other_source` (the series is not of that source), `no_tag`.
    """
    source = await _source(session, target.org_id, target.workspace_id, target.type, target.config, lock=lock)
    if source is None:
        raise _FailedError(UNKNOWN_SOURCE)
    if series.source_id != source.id or series.workspace_id != source.workspace_id:
        raise _FailedError(OTHER_SOURCE)
    tag = publish_tags.resolve(target.type, source.config, target.config, series.id, series.external_id)
    if tag is None:
        raise _FailedError(NO_TAG)
    return source, tag


async def _guarded_tag(
    session: AsyncSession, target: PublishTarget, series: Series, *, lock: bool = False
) -> tuple[Source, str]:
    """The tag a publication may write: the mapping's tag, refused when it is one any series
    is read from, the series' own included, on the source or on another source of its type in
    the workspace (the second guard of spec 085). The series are read now, so one registered
    after the target was saved counts.

    With `lock` nothing that was compared can change before the caller's transaction ends:
    every source of the type in the workspace is held (`lock_sources_for_publication`: none
    is added, none changes, no series is registered on any), the rows in the order of their
    ids. Every publication takes them in that order and before its tag lock.

    Raises:
        _FailedError: as `_tag_of`; `would_write_source`.
    """
    if lock:
        await series_service.lock_sources_for_publication(
            session, target.org_id, target.workspace_id, target.type
        )
    source, tag = await _tag_of(session, target, series, lock=lock)
    if await _is_read(session, source, [tag]):
        raise _FailedError(WOULD_WRITE_SOURCE)
    return source, tag


async def _connector(session: AsyncSession, deps: Deps, source: Source, run_log: Any) -> connectors.Connector:
    """The source's connector as a fetch builds it: its config, its stored credentials and
    the install's network policy. The credentials' row is read `FOR SHARE`, so that the ones
    the connector is built with are the source's until the caller's transaction ends.

    Raises:
        _FailedError: `source_unreachable` (the source is disabled, its credentials cannot
            be read, its settings no longer validate, or it cannot write).
    """
    if deps.net is None or not source.enabled:
        run_log.warning(
            "publish.source_unusable", reason="disabled" if deps.net is not None else "no_network"
        )
        raise _FailedError(SOURCE_UNREACHABLE)
    try:
        await session.execute(
            select(SourceCredentials.source_id)
            .where(SourceCredentials.source_id == source.id)
            .with_for_update(read=True)
        )
        credentials = await secrets.load(session, deps.keyring, org_id=source.org_id, source_id=source.id)
        connector = connectors.build(source.type, source.config, credentials, deps.net)
    except (secrets.CredentialsUnavailableError, secrets.CredentialsError, ConnectorError) as exc:
        # A connector's message names fields, never their values; a secret's error no secret.
        run_log.warning(
            "publish.source_unusable", reason=type(exc).__name__, error=corrections.first_line(exc)
        )
        raise _FailedError(SOURCE_UNREACHABLE) from exc
    if not connector.supports("write"):
        run_log.warning("publish.source_unusable", reason="no_write")
        raise _FailedError(SOURCE_UNREACHABLE)
    return connector


def _historian_rows(batch: pa.RecordBatch) -> pa.Table:
    """The layer's rows as a connector's `write` takes them (`BATCH_SCHEMA`): one row per
    instant, the quality in words. A code that is none of the four stays a number, which a
    connector writes as bad."""
    batch = _last_of_each_instant(batch)
    words = pa.array(
        [*publish_files.QUALITY_WORDS, *(str(code) for code in range(len(publish_files.QUALITY_WORDS), 256))]
    )
    columns = [
        batch.column("ts").cast(pa.int64()),
        batch.column("value").cast(pa.float64()),
        pc.take(words, batch.column("quality").cast(pa.uint8())),
    ]
    return pa.Table.from_arrays(columns, schema=BATCH_SCHEMA)


async def _write_historian(
    session: AsyncSession,
    deps: Deps,
    target: PublishTarget,
    series: Series,
    batch: pa.RecordBatch,
    run_log: Any,
) -> tuple[int, str]:
    """Write the rows into the tag the target's mapping gives the series, through the
    target's source; the rows the historian took and the tag.

    The source's row is read once, `FOR SHARE`, for the guard; the connector is built from
    that row and its credentials after the guard, and the write happens in the same
    transaction. A change of the source (its config, disabling it, its credentials) either
    committed before that read, and is what the guard and the write both see, or waits for
    the publication to end. The connector is given the tag `_guarded_tag` answered and nothing
    else: no external id of a series reaches `write`.

    Raises:
        _FailedError: as `_guarded_tag` and `_connector`; the connector's refusal
            (`tag_not_found`, `not_writable`, `history_update_unsupported`, `rejected`) or
            `source_unreachable`, with the rows written before it.
    """
    rows = _historian_rows(batch)
    # Immediately before the write, against the source and the series as they are now.
    source, tag = await _guarded_tag(session, target, series, lock=True)
    connector = await _connector(session, deps, source, run_log)
    try:
        result = await connector.write(tag, rows)
    except WriteRefusedError as exc:
        run_log.warning(
            "publish.write_refused", code=exc.code, written=exc.written, error=corrections.first_line(exc)
        )
        raise _FailedError(exc.code, rows=exc.written or None) from exc
    except WriteInterruptedError as exc:
        run_log.warning("publish.write_interrupted", written=exc.written, error=corrections.first_line(exc))
        raise _FailedError(SOURCE_UNREACHABLE, rows=exc.written or None) from exc
    except ConnectorError as exc:
        run_log.warning("publish.source_unreachable", error=corrections.first_line(exc))
        raise _FailedError(SOURCE_UNREACHABLE) from exc
    if result.skipped:
        run_log.info("publish.rows_skipped", skipped=result.skipped)
    return result.written, tag


# Publications: the write


def _last_of_each_instant(batch: pa.RecordBatch) -> pa.RecordBatch:
    """The rows without earlier samples of an instant another one shares: the table's key is
    the instant, and of samples that share one the layer's last stands."""
    if batch.num_rows < 2:
        return batch
    ts = batch.column("ts").cast(pa.int64())
    differs = pc.not_equal(ts.slice(0, batch.num_rows - 1), ts.slice(1))
    keep = pa.concat_arrays([differs, pa.array([True])])
    return batch.filter(keep)


async def _replace_samples(
    session: AsyncSession, target: PublishTarget, series: Series, table: pa.Table, version: int
) -> int:
    """Replace the target's rows of the series with the table's, in the caller's transaction."""
    await session.execute(
        delete(PublishedSample).where(
            PublishedSample.target_id == target.id, PublishedSample.series_id == series.id
        )
    )
    batch = _last_of_each_instant(table.combine_chunks().to_batches()[0])
    ts = batch.column("ts").cast(pa.int64())
    value, quality = batch.column("value"), batch.column("quality")
    fixed = {
        "org_id": series.org_id,
        "workspace_id": series.workspace_id,
        "target_id": target.id,
        "series_id": series.id,
        "version": version,
    }
    for offset in range(0, batch.num_rows, INSERT_CHUNK):
        rows = {
            "ts": ts.slice(offset, INSERT_CHUNK).to_pylist(),
            "value": value.slice(offset, INSERT_CHUNK).to_pylist(),
            "quality": quality.slice(offset, INSERT_CHUNK).to_pylist(),
        }
        await session.execute(INSERT_SQL, fixed | rows)
    return int(batch.num_rows)


@dataclass
class _Held:
    """A cancellation that arrived while a file was being written. It is kept until the
    publication's outcome is stored, and raised then: the file is already replaced, so the
    publication must not stay `queued`."""

    cancelled: asyncio.CancelledError | None = None


async def _to_the_end(work: Callable[[], None], held: _Held) -> None:
    """Run blocking `work` in a thread and wait for it even when the caller is cancelled. The
    caller's transaction holds the lock of the publication, and it must not be released
    while the thread can still rename its file over a newer one. A cancellation that arrives
    meanwhile is put into `held` for the caller to raise once the outcome is stored.

    Raises:
        Exception: whatever the work raised, also when the caller was cancelled.
    """
    writer = asyncio.get_running_loop().run_in_executor(None, work)
    try:
        await asyncio.shield(writer)
        return
    except asyncio.CancelledError as exc:
        held.cancelled = exc
    while not writer.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait([writer])
    writer.result()


async def _write(
    session: AsyncSession,
    deps: Deps,
    target: PublishTarget,
    series: Series,
    batch: pa.RecordBatch,
    version: int,
    path: Path | None,
    held: _Held,
) -> tuple[int, str]:
    """Write the rows to the target (a Parquet target's file is `path`); the rows written
    and where.

    Raises:
        OSError: the target's folder cannot be written.
        SQLAlchemyError: the table cannot be written.
    """
    meta = publish_files.FileMeta(
        series_id=str(series.id),
        external_id=series.external_id,
        name=series.name,
        unit=series.unit,
        layer=publish_files.layer_name(version),
    )
    table = publish_files.to_table(batch, meta)
    if target.type == SQL_TABLE:
        return await _replace_samples(session, target, series, table, version), SQL_LOCATION
    if path is None:
        raise OSError("a Parquet target without a destination")
    await _to_the_end(lambda: publish_files.write_parquet(path, table), held)
    folder = str(target.config.get("folder", ""))
    return int(table.num_rows), publish_files.location(series.workspace_id, folder, path.name)


def _destination(deps: Deps, target: PublishTarget, series: Series) -> Path:
    """The resolved file of a Parquet target for a series.

    Raises:
        OSError: the folder is not a valid one, or the path leaves the workspace's folder.
    """
    folder = str(target.config.get("folder", ""))
    try:
        return publish_files.target_path(
            deps.root, series.workspace_id, folder, publish_files.file_name(series.id)
        )
    except publish_files.FolderError as exc:
        raise OSError(str(exc)) from exc


async def _attempt(session: AsyncSession, publication_id: uuid.UUID, deps: Deps, held: _Held) -> str | None:
    """Do one queued publication in the caller's transaction; `published`, or None when there
    is nothing to do (it is gone, or not queued any more).

    Raises:
        _FailedError: with the code the publication fails with.
        CacheError, OSError, SQLAlchemyError: the cache, the folder or the table failed.
    """
    publication = await session.get(Publication, publication_id)
    if publication is None or publication.status != "queued":
        return None
    key = f"publish:{publication.target_id}:{publication.series_id}"
    await session.execute(LOCK_SQL, {"key": key})
    await session.refresh(publication, with_for_update=True)
    if publication.status != "queued":
        return None
    # A shared lock on the target until this transaction ends: a change of its folder (or its
    # removal) waits for the write, so the folder a file goes to is this target's throughout.
    target = await session.get(
        PublishTarget, publication.target_id, with_for_update={"read": True}, populate_existing=True
    )
    series = await session.get(Series, publication.series_id)
    if target is None or series is None:
        return None
    if not target.enabled:
        raise _FailedError(TARGET_DISABLED)
    run_log = log.bind(publication_id=str(publication_id), target_type=target.type)
    historian = target.type in publish_tags.HISTORIAN_TYPES
    path: Path | None = None
    if historian:
        # Before anything is read: a publication that may not write ends here. The source's
        # rows are held from here to the end of the transaction. The key below names the
        # point as the guard compares it across sources, not the source: two targets that
        # name one tag write it one after the other, also through two sources of the type
        # that reach one historian. Order everywhere: source rows, then this lock.
        _source, tag = await _guarded_tag(session, target, series, lock=True)
        point = publish_tags.lock_identity(target.type, tag)
        key = f"publish-tag:{target.org_id}:{target.workspace_id}:{target.type}:{point}"
        await session.execute(LOCK_SQL, {"key": key})
    elif target.type != SQL_TABLE:
        try:
            path = _destination(deps, target, series)
        except OSError as exc:
            log.warning(
                "publish.write_failed",
                publication_id=str(publication_id),
                target_type=target.type,
                error=corrections.first_line(exc),
            )
            raise _FailedError(WRITE_FAILED) from exc
        # Also by the file itself, as resolved: two folders that a link makes one place take
        # different target locks, and must still write one after the other.
        await session.execute(LOCK_SQL, {"key": f"publish-file:{path}"})
    # The layer as it is now, read under the lock: the last publication to finish has the newest.
    version = await corrections.latest_approved(session, series.id)
    if version is None:
        raise _FailedError(NOT_CORRECTED)
    ext = await series_chart.extent(session, series.id)
    if ext is None:
        raise _FailedError(NO_DATA, version)
    try:
        series_chart.check_size(ext, ext.start_ns, ext.end_ns, deps.max_rows)
    except series_chart.WindowTooLargeError as exc:
        raise _FailedError(TOO_LARGE, version) from exc
    try:
        batch = await corrections.read_layer(deps.cache, session, series, version, ext.start_ns, ext.end_ns)
    except CacheError as exc:
        # The store's own message goes to the log only: it names hosts and buckets.
        log.warning("publish.cache_read_failed", publication_id=str(publication_id), error=str(exc))
        raise _FailedError(CACHE_UNAVAILABLE, version) from exc
    if batch is None or batch.num_rows == 0:
        raise _FailedError(NO_DATA, version)
    # Coverage counts what was written; the limit is on what is read.
    if batch.num_rows > deps.max_rows:
        raise _FailedError(TOO_LARGE, version)
    try:
        if historian:
            try:
                rows, where = await _write_historian(session, deps, target, series, batch, run_log)
            except _FailedError as exc:
                # The guards and the connector know no version; the publication names it.
                raise _FailedError(exc.code, version, exc.rows) from exc
        else:
            rows, where = await _write(session, deps, target, series, batch, version, path, held)
    except (OSError, SQLAlchemyError) as exc:
        # The detail (a path, a database message) goes to the log only.
        log.warning(
            "publish.write_failed",
            publication_id=str(publication_id),
            target_type=target.type,
            error=corrections.first_line(exc),
        )
        raise _FailedError(WRITE_FAILED, version) from exc
    publication.status = "published"
    publication.version = version
    publication.rows = rows
    publication.location = where
    publication.error = None
    publication.finished_at = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    return "published"


async def _fail(
    factory: async_sessionmaker[AsyncSession],
    publication_id: uuid.UUID,
    code: str,
    version: int | None,
    rows: int | None = None,
) -> None:
    """`queued` → `failed` with its code, and the rows a historian took before it failed."""
    async with factory() as session, session.begin():
        publication = await session.get(Publication, publication_id, with_for_update=True)
        if publication is None or publication.status != "queued":
            return
        publication.status = "failed"
        publication.error = code
        publication.version = version
        publication.rows = rows
        publication.finished_at = (await session.execute(select(func.clock_timestamp()))).scalar_one()


async def publish(
    factory: async_sessionmaker[AsyncSession], publication_id: uuid.UUID, deps: Deps
) -> str | None:
    """Do one queued publication: write the series' corrected layer at its highest approved
    version to the target and store how it ended. `factory` is the org's.

    Returns `published`, the failure's code, or None when there was nothing to do. For a
    table target the rows and the publication's state commit together.

    A publication that has begun runs to its end. A caller that is cancelled meanwhile
    (waiting for a lock, in the write, or while the outcome is stored; once or again) waits
    for it and is cancelled after that, so no cancellation keeps the outcome from being
    committed. It is stored only when that commit succeeds: if the database refuses it, or
    the process dies before the commit, a replaced file is left with a publication that still
    reads `queued`; when the connection is lost or the process dies during the commit, only
    reading the publication again tells which it is. "Publish now" makes a new one.

    Raises:
        asyncio.CancelledError: the caller was cancelled; the publication is over.
    """
    work = asyncio.ensure_future(_publish(factory, publication_id, deps))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([work])
        if not work.cancelled() and work.exception() is not None:
            log.warning("publish.error_after_cancel", publication_id=str(publication_id))
        raise


async def _publish(
    factory: async_sessionmaker[AsyncSession], publication_id: uuid.UUID, deps: Deps
) -> str | None:
    """`publish` without its guard against the caller's cancellation."""
    run_log = log.bind(publication_id=str(publication_id))
    held = _Held()
    outcome: str | None
    try:
        async with factory() as session, session.begin():
            outcome = await _attempt(session, publication_id, deps, held)
    except _FailedError as exc:
        await _fail(factory, publication_id, exc.code, exc.version, exc.rows)
        run_log.warning("publish.failed", error=exc.code, version=exc.version, rows=exc.rows)
        outcome = exc.code
    else:
        if outcome is not None:
            run_log.info("publish.published")
    if held.cancelled is not None:
        # This task itself was cancelled (the loop is closing) while the file was written:
        # the outcome is stored, now give way.
        raise held.cancelled
    return outcome


def _takes(target: PublishTarget, series: Series) -> bool:
    """Whether an approval publishes the series to the target: a historian target takes the
    series of its own source only (spec 085); the others take every series."""
    if target.type not in publish_tags.HISTORIAN_TYPES:
        return True
    return target.config.get("source_id") == str(series.source_id)


async def publish_correction(
    factory: async_sessionmaker[AsyncSession], correction_id: uuid.UUID, deps: Deps, *, again: bool = False
) -> list[uuid.UUID]:
    """After an approval: one publication of the correction's series for every enabled target
    of its workspace that takes it (`_takes`), each written in turn; one failing does not stop
    the others. `factory` is the org's. The ids of the publications made, in the targets' order.

    A target that already has a publication of this correction gets no second one, in any
    execution (spec 091): two executions of the job never make two sets, whichever commits
    first. With `again` (the job was queued again after its worker died) those the dead
    worker left `queued` are done now; those that ended are left as they ended. The ids are
    those done in this call."""
    async with factory() as session, session.begin():
        # The correction's row is locked while its publications are made, by a first
        # execution and by one that runs again alike: a job put back while the first
        # execution's transaction is still open (its worker only seemed dead) waits here for
        # that commit and then reads the rows it made, instead of making a second set.
        correction = await session.get(Correction, correction_id, with_for_update=True)
        if correction is None or correction.status != "approved":
            return []
        series = await session.get(Series, correction.series_id)
        if series is None:
            return []
        scope = Scope(org_id=series.org_id, workspace_id=series.workspace_id)
        # Read by every execution, under the lock: an execution that was stalled before this
        # point finds what a later one of the same job has made meanwhile and makes no second
        # set; a first execution finds nothing, or a publication of this correction made by
        # hand, which stands for its target.
        before: dict[uuid.UUID, list[Publication]] = {}
        earlier = await session.execute(
            select(Publication)
            .where(Publication.correction_id == correction.id)
            .order_by(Publication.created_at, Publication.id)
        )
        for publication in earlier.scalars():
            before.setdefault(publication.target_id, []).append(publication)
        made = [
            _queued(series, target, correction_id=correction.id, user_id=correction.decided_by)
            for target in await list_targets(session, scope)
            if target.enabled and _takes(target, series) and target.id not in before
        ]
        session.add_all(made)
        # Only an execution that runs again finishes what was left `queued`: on a first
        # execution a queued publication of this correction belongs to another job.
        left = (
            [p.id for earlier_ones in before.values() for p in earlier_ones if p.status == "queued"]
            if again
            else []
        )
        ids = left + [p.id for p in made]
    for publication_id in ids:
        try:
            await publish(factory, publication_id, deps)
        except SQLAlchemyError:
            # The state of this one could not be stored; the others are still written.
            log.exception("publish.error", publication_id=str(publication_id))
    return ids
