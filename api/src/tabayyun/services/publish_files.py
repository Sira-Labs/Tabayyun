"""The files of spec 038: where a Parquet target writes a series, and the Parquet and CSV
forms of a layer's rows for a publication and a download.

No database here. Everything that touches the disk is blocking; callers run it in a thread.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

MAX_SEGMENTS = 4
MAX_SLUG = 60
EMPTY_SLUG = "series"
PARQUET_TYPE = "application/vnd.apache.parquet"
CSV_TYPE = "text/csv; charset=utf-8"
SCHEMA = pa.schema([("ts", pa.timestamp("ns", tz="UTC")), ("value", pa.float64()), ("quality", pa.uint8())])
# Quality codes of the cache's `quality` column in words; any other code is written as its number.
QUALITY_WORDS = ("good", "uncertain", "bad", "estimated")
_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")
_NOT_SLUG = re.compile(r"[^a-z0-9]")


class FolderError(ValueError):
    """A folder a Parquet target may not name."""


class OutsideRootError(OSError):
    """A target's file would lie outside its workspace's folder under the publish root."""


@dataclass(frozen=True)
class FileMeta:
    """What a file says about its rows (the `tabayyun.*` keys of the Parquet metadata)."""

    series_id: str
    external_id: str
    name: str
    unit: str | None
    layer: str

    def as_metadata(self, written_at: datetime) -> dict[str, str]:
        """The file metadata; a series without a unit has an empty one."""
        return {
            "tabayyun.series_id": self.series_id,
            "tabayyun.external_id": self.external_id,
            "tabayyun.name": self.name,
            "tabayyun.unit": self.unit or "",
            "tabayyun.layer": self.layer,
            "tabayyun.written_at": written_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }


def validate_folder(value: object) -> str:
    """The folder of a Parquet target: one to four segments of `[A-Za-z0-9._-]` separated by
    `/`, no segment `.` or `..`.

    Raises:
        FolderError: anything else.
    """
    if not isinstance(value, str):
        raise FolderError("folder must be text")
    segments = value.split("/")
    if not 1 <= len(segments) <= MAX_SEGMENTS:
        raise FolderError(f"folder must have 1 to {MAX_SEGMENTS} segments")
    for segment in segments:
        if segment in (".", "..") or _SEGMENT.fullmatch(segment) is None:
            raise FolderError("a folder segment is letters, digits, '.', '_' and '-'")
    return value


def slug(name: str) -> str:
    """A series' name for a download's file name: lower case, everything outside `[a-z0-9]` as `-`, at
    most 60 characters; `series` when nothing is left."""
    made = _NOT_SLUG.sub("-", name.lower())[:MAX_SLUG]
    return made if made.strip("-") else EMPTY_SLUG


def layer_name(version: int | None) -> str:
    """The layer a read at `version` is: `raw` for None, else `corrected@v{n}`."""
    return "raw" if version is None else f"corrected@v{version}"


def file_name(series_id: uuid.UUID | str) -> str:
    """`{series id}.parquet`: the whole id and nothing of the name, so a renamed series keeps
    its file and no two series share one."""
    return f"{series_id}.parquet"


def download_name(series_name: str, layer: str, extension: str) -> str:
    """The name of a download: the slug, the layer and the format."""
    return f"{slug(series_name)}-{_NOT_SLUG.sub('-', layer.lower())}.{extension}"


def location(workspace_id: uuid.UUID | str, folder: str, name: str) -> str:
    """A published file's path relative to the publish root."""
    return f"{workspace_id}/{folder}/{name}"


def target_path(root: Path, workspace_id: uuid.UUID | str, folder: str, name: str) -> Path:
    """Where a target's file lies: `{root}/{workspace_id}/{folder}/{name}`, resolved.

    Raises:
        FolderError: the folder is not a valid one.
        OutsideRootError: the workspace's folder is a link to somewhere else, or the resolved
            path leaves it (a link in the way). The root itself may be a link.
    """
    validate_folder(folder)
    expected = root.resolve() / str(workspace_id)
    home = expected.resolve()
    if home != expected:
        raise OutsideRootError(f"{expected} is redirected to {home}")
    path = (home / folder / name).resolve()
    if not path.is_relative_to(home) or path == home:
        raise OutsideRootError(f"{path} is outside {home}")
    return path


def to_table(batch: pa.RecordBatch, meta: FileMeta, written_at: datetime | None = None) -> pa.Table:
    """The rows as the file holds them: `ts`, `value` (NaN as null), `quality`, with the
    file metadata."""
    value = batch.column("value").cast(pa.float64())
    value = pc.if_else(pc.is_nan(value), pa.scalar(None, pa.float64()), value)
    columns = [
        batch.column("ts").cast(SCHEMA.field("ts").type),
        value,
        batch.column("quality").cast(pa.uint8()),
    ]
    schema = SCHEMA.with_metadata(meta.as_metadata(written_at or datetime.now(UTC)))
    return pa.Table.from_arrays(columns, schema=schema)


def _write(table: pa.Table, where: object) -> None:
    # Nanosecond timestamps need format 2.6; the writer must not round them to microseconds.
    pq.write_table(table, where, compression="zstd", version="2.6", coerce_timestamps=None)


def write_parquet(path: Path, table: pa.Table) -> None:
    """Write the file under a temporary name in its folder and rename it, so that a reader
    sees the old file or the new one, never half of one.

    Raises:
        OSError: the folder cannot be made or written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        _write(table, temporary)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def parquet_bytes(table: pa.Table) -> bytes:
    """The Parquet file of a download."""
    sink = io.BytesIO()
    _write(table, sink)
    return sink.getvalue()


def csv_bytes(table: pa.Table) -> bytes:
    """The CSV of a download: `ts` as ISO 8601 UTC with nanoseconds, `value` (empty where
    there is none) and `quality` in words."""
    words = pa.array([*QUALITY_WORDS, *(str(code) for code in range(len(QUALITY_WORDS), 256))])
    out = pa.table(
        {
            # `%S` of a nanosecond timestamp carries its nine decimals.
            "ts": pc.strftime(table.column("ts"), format="%Y-%m-%dT%H:%M:%SZ"),
            "value": table.column("value"),
            "quality": pc.take(words, table.column("quality")),
        }
    )
    sink = io.BytesIO()
    sink.write(b"ts,value,quality\n")
    pacsv.write_csv(out, sink, pacsv.WriteOptions(include_header=False, quoting_style="none"))
    return sink.getvalue()
