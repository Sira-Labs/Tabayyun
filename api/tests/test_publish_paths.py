"""The files of a Parquet target and of a download (spec 038), without a database."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tabayyun.services import publish_files as files
from tabayyun.services.publishing import TargetError, validate_config, validate_name
from tabayyun.settings import Settings

WORKSPACE = uuid.UUID("00000000-0000-0000-0000-000000000002")
SERIES = uuid.UUID("5e7a1c2b-0000-4000-8000-000000000001")
META = files.FileMeta(
    series_id=str(SERIES), external_id="F-12", name="Feeder F-12", unit=None, layer="corrected@v3"
)


def batch(rows: list[tuple[int, float | None, int]]) -> pa.RecordBatch:
    return pa.RecordBatch.from_arrays(
        [
            pa.array([r[0] for r in rows], pa.int64()).cast(pa.timestamp("ns", tz="UTC")),
            pa.array([r[1] for r in rows], pa.float64()),
            pa.array([r[2] for r in rows], pa.uint8()),
        ],
        names=["ts", "value", "quality"],
    )


@pytest.mark.parametrize("folder", ["billing", "a/b/c/d", "exports/2026.01/meter_data-v2", "A.b_c-d", "..."])
def test_folders_that_pass(folder):
    """One to four segments of letters, digits, `.`, `_` and `-`."""
    assert files.validate_folder(folder) == folder
    assert validate_config("parquet", {"folder": folder}) == {"folder": folder}


@pytest.mark.parametrize(
    "folder",
    [
        "",
        "/",
        "/abs",
        "a/",
        "a//b",
        ".",
        "..",
        "a/../b",
        "a/./b",
        "../x",
        "a/b/c/d/e",
        "a b",
        "a\\b",
        "é",
        "a\n",
        7,
        None,
    ],
)
def test_folders_that_are_refused(folder):
    """Empty, absolute, too deep, `.` and `..` segments and any other character are refused."""
    with pytest.raises(files.FolderError):
        files.validate_folder(folder)
    with pytest.raises(TargetError, match="invalid_folder"):
        validate_config("parquet", {"folder": folder})


def test_target_config_and_name():
    """A Parquet target has exactly a folder, a table target no setting; names are trimmed."""
    for config in ({}, {"folder": "a", "more": 1}, {"path": "a"}, None, "billing"):
        with pytest.raises(TargetError, match="invalid_folder"):
            validate_config("parquet", config)
    assert validate_config("sql_table", {}) == {}
    with pytest.raises(TargetError, match="invalid_config"):
        validate_config("sql_table", {"folder": "a"})
    for type_ in ("s3", "", "pi_web_api", "PARQUET"):
        with pytest.raises(TargetError, match="unknown_type"):
            validate_config(type_, {})
    assert validate_name("  Billing export ") == "Billing export"
    assert validate_name("x" * 100) == "x" * 100
    for name in ("", "   ", "x" * 101, None):
        with pytest.raises(TargetError, match="invalid_name"):
            validate_name(name)


def test_slug_and_names():
    """Lower case, everything else a dash, at most 60 characters, `series` when nothing is left."""
    assert files.slug("Feeder F-12") == "feeder-f-12"
    assert files.slug("Île/Zähler №7") == "-le-z-hler--7"
    assert files.slug("a" * 80) == "a" * 60
    assert files.slug("") == files.slug("---") == files.slug("../..") == "series"
    assert files.file_name("Feeder F-12", SERIES) == "feeder-f-12-5e7a1c2b.parquet"
    assert files.file_name("../../etc/passwd", SERIES) == "------etc-passwd-5e7a1c2b.parquet"
    assert files.download_name("Feeder F-12", "corrected@v3", "csv") == "feeder-f-12-corrected-v3.csv"
    assert files.download_name("Feeder F-12", "raw", "parquet") == "feeder-f-12-raw.parquet"
    assert files.layer_name(None) == "raw" and files.layer_name(3) == "corrected@v3"
    assert files.location(WORKSPACE, "a/b", "x.parquet") == f"{WORKSPACE}/a/b/x.parquet"


def test_path_stays_under_the_workspace_folder(tmp_path: Path):
    """The file lies in the workspace's folder under the root; a folder that would leave it,
    by its name or through a link, is refused."""
    root = tmp_path / "published"
    path = files.target_path(root, WORKSPACE, "billing/daily", "f.parquet")
    assert path == (root / str(WORKSPACE) / "billing" / "daily" / "f.parquet").resolve()
    for folder in ("..", "../other", "a/../../b", "/etc", ""):
        with pytest.raises(files.FolderError):
            files.target_path(root, WORKSPACE, folder, "f.parquet")
    # A link inside the workspace's folder that points outside it.
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / str(WORKSPACE)).mkdir(parents=True)
    (root / str(WORKSPACE) / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(files.OutsideRootError):
        files.target_path(root, WORKSPACE, "escape", "f.parquet")
    with pytest.raises(files.OutsideRootError):
        files.target_path(root, WORKSPACE, "escape/deeper", "f.parquet")
    assert issubclass(files.OutsideRootError, OSError)
    assert not list(outside.iterdir())


def test_parquet_file_and_csv(tmp_path: Path):
    """The file keeps nanoseconds, nulls and the metadata, is written through a temporary
    name and replaces the one before; the CSV has ISO times and quality in words."""
    rows = [(1_767_225_600_000_000_001, 1.5, 0), (1_767_229_200_000_000_000, float("nan"), 2)]
    rows += [(1_767_232_800_000_000_000, None, 3), (1_767_236_400_000_000_000, -2.0, 1)]
    at = datetime(2026, 11, 29, 14, 2, tzinfo=UTC)
    table = files.to_table(batch(rows), META, at)
    path = tmp_path / "ws" / "billing" / "f.parquet"
    files.write_parquet(path, files.to_table(batch(rows[:1]), META, at))
    files.write_parquet(path, table)
    assert [p.name for p in path.parent.iterdir()] == ["f.parquet"]
    read = pq.read_table(path)
    assert read.schema.equals(files.SCHEMA) and str(read.schema.field("ts").type) == "timestamp[ns, tz=UTC]"
    assert read.column("ts").cast(pa.int64()).to_pylist() == [r[0] for r in rows]
    assert read.column("value").to_pylist() == [1.5, None, None, -2.0]
    assert read.column("quality").to_pylist() == [0, 2, 3, 1]
    assert pq.ParquetFile(path).metadata.row_group(0).column(0).compression == "ZSTD"
    assert {
        k.decode(): v.decode() for k, v in read.schema.metadata.items() if k.startswith(b"tabayyun.")
    } == {
        "tabayyun.series_id": str(SERIES),
        "tabayyun.external_id": "F-12",
        "tabayyun.name": "Feeder F-12",
        "tabayyun.unit": "",
        "tabayyun.layer": "corrected@v3",
        "tabayyun.written_at": "2026-11-29T14:02:00Z",
    }
    assert pq.read_table(pa.BufferReader(files.parquet_bytes(table))).equals(read)
    assert files.csv_bytes(table).decode() == (
        "ts,value,quality\n"
        "2026-01-01T00:00:00.000000001Z,1.5,good\n"
        "2026-01-01T01:00:00.000000000Z,,bad\n"
        "2026-01-01T02:00:00.000000000Z,,estimated\n"
        "2026-01-01T03:00:00.000000000Z,-2,uncertain\n"
    )


def test_a_folder_that_cannot_be_written_is_an_os_error(tmp_path: Path):
    """A file where the folder should be: OSError, and nothing is left behind."""
    (tmp_path / "ws").write_text("not a folder")
    with pytest.raises(OSError):
        files.write_parquet(
            tmp_path / "ws" / "billing" / "f.parquet", files.to_table(batch([(0, 1.0, 0)]), META)
        )
    assert [p.name for p in tmp_path.iterdir()] == ["ws"]


def test_settings():
    """The publish root defaults to a folder beside the cache; the limits have their defaults."""
    settings = Settings(_env_file=None)
    assert (settings.publish_root, settings.publish_max_rows, settings.export_max_rows) == (
        "./data/published",
        5_000_000,
        2_000_000,
    )
    assert settings.publish_path == Path("data/published").resolve()
    assert Settings(_env_file=None, publish_root="  ").publish_root == "./data/published"
    assert Settings(_env_file=None, publish_root=" /srv/out ").publish_path == Path("/srv/out")
