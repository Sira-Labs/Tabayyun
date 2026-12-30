"""An Explorer request before anything is read (spec 093): its rules, the settings' bounds
and the schema the cache's rows are given."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pyarrow as pa
import pytest
from pydantic import ValidationError

from tabayyun.routers import explorer as route
from tabayyun.services import explorer
from tabayyun.services.explorer import InvalidError, TableRef
from tabayyun.settings import Settings

START = datetime(2026, 12, 1, tzinfo=UTC)
END = START + timedelta(days=7)
SID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def table(name: str) -> TableRef:
    return TableRef(name, SID)


def test_a_valid_request_becomes_a_query() -> None:
    riyadh = timezone(timedelta(hours=3))
    query = explorer.validate(
        "SELECT 1", [table("a"), TableRef("b_2", SID, "corrected")], START.astimezone(riyadh), END
    )
    assert (query.sql, [t.name for t in query.tables]) == ("SELECT 1", ["a", "b_2"])
    assert query.start_ns == 1_796_083_200 * 10**9 and query.end_ns - query.start_ns == 7 * 86_400 * 10**9


@pytest.mark.parametrize(
    "name",
    ["", "A", "1a", "_a", "a-b", "a b", "a.b", 'a"', "a;b", "ä", "a" * 32, "datafusion", "public"]
    + ["information_schema", "a\n", "select*from"],
)
def test_a_table_name_is_an_identifier_and_not_reserved(name: str) -> None:
    with pytest.raises(InvalidError) as caught:
        explorer.validate("SELECT 1", [table(name)], START, END)
    assert caught.value.code == "explorer_invalid" and caught.value.field == "tables.0.name"


def test_names_counts_and_the_window_are_checked() -> None:
    assert explorer.validate("SELECT 1", [table("a" * 31)], START, END).tables[0].name == "a" * 31
    assert len(explorer.validate("x" * 20_000, [table(f"s{i}") for i in range(8)], START, END).tables) == 8
    cases = [
        ("sql", ("", [table("a")], START, END)),
        ("sql", ("  \n", [table("a")], START, END)),
        ("sql", ("x" * 20_001, [table("a")], START, END)),
        ("sql", ("SELECT '\ud800'", [table("a")], START, END)),
        ("tables", ("SELECT 1", [], START, END)),
        ("tables", ("SELECT 1", [table(f"s{i}") for i in range(9)], START, END)),
        ("tables.1.name", ("SELECT 1", [table("a"), table("a")], START, END)),
        ("end", ("SELECT 1", [table("a")], START, START)),
        ("end", ("SELECT 1", [table("a")], END, START)),
        ("start", ("SELECT 1", [table("a")], START.replace(tzinfo=None), END)),
    ]
    for field, arguments in cases:
        with pytest.raises(InvalidError) as caught:
            explorer.validate(*arguments)
        assert caught.value.field == field, field


def test_the_body_takes_no_other_field_and_no_other_layer() -> None:
    body = {"sql": "SELECT 1", "tables": [{"name": "a", "series_id": str(SID)}]}
    window = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00+03:00"}
    parsed = route.QueryIn.model_validate(body | window)
    assert parsed.tables[0].layer == "raw" and parsed.start.tzinfo is not None
    for broken in (
        body | window | {"timeout_s": 600},
        body | {"start": "2026-12-01T00:00:00", "end": "2026-12-08T00:00:00Z"},
        body | window | {"tables": [{"name": "a", "series_id": str(SID), "layer": "corrected@v1"}]},
        body | window | {"tables": [{"name": "a", "series_id": "not-a-uuid"}]},
        body | window | {"tables": [{"name": "a", "series_id": str(SID), "path": "/etc/passwd"}]},
    ):
        with pytest.raises(ValidationError):
            route.QueryIn.model_validate(broken)


def test_rows_over_the_limit_are_refused() -> None:
    explorer.check_rows(1000, 1000)
    with pytest.raises(explorer.TooManyRowsError) as caught:
        explorer.check_rows(1001, 1000)
    assert caught.value.code == "explorer_too_many_rows" and "1001" in str(caught.value)


def test_cache_rows_get_the_table_schema() -> None:
    batch = pa.record_batch(
        {
            "ts": pa.array([0, 1, 2, 3, 4], pa.timestamp("ns", tz="UTC")),
            "value": pa.array([1.5, float("nan"), 3.0, 4.0, 5.0], pa.float64()),
            "quality": pa.array([0, 1, 2, 3, 9], pa.uint8()),
            "ingest_ts": pa.array([0, 0, 0, 0, 0], pa.timestamp("ns", tz="UTC")),
        }
    )
    made = explorer.as_table(batch)
    assert made.schema == explorer.TABLE_SCHEMA
    assert made.column("value").to_pylist() == [1.5, None, 3.0, 4.0, 5.0]
    assert made.column("quality").to_pylist() == ["good", "uncertain", "bad", "estimated", None]
    assert made.column("ts").cast(pa.int64()).to_pylist() == [0, 1, 2, 3, 4]
    for nothing in (None, batch.slice(0, 0)):
        empty = explorer.as_table(nothing)
        assert empty.schema == explorer.TABLE_SCHEMA and empty.num_rows == 0


def test_settings_defaults_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(Settings.model_fields):
        monkeypatch.delenv(f"TABAYYUN_{name.upper()}", raising=False)
    settings = Settings(_env_file=None)
    assert settings.explorer_enabled is True
    assert settings.explorer_timeout_s == 10
    assert settings.explorer_max_input_rows == 2_000_000
    assert settings.explorer_max_result_rows == 10_000
    assert settings.explorer_memory_mb == 512
    assert settings.explorer_max_concurrent == 2
    made = route.make_runner(settings)
    assert made is not None
    assert (made.limits.timeout_s, made.limits.max_result_rows) == (10.0, 10_000)
    assert (made.limits.memory_mb, made.limits.max_concurrent) == (512, 2)
    assert route.make_runner(Settings(_env_file=None, explorer_enabled=False)) is None
    for field, low, high in (
        ("explorer_timeout_s", 1, 300),
        ("explorer_max_input_rows", 1000, 50_000_000),
        ("explorer_max_result_rows", 1, 100_000),
        ("explorer_memory_mb", 64, 16_384),
        ("explorer_max_concurrent", 1, 16),
    ):
        assert getattr(Settings(_env_file=None, **{field: low}), field) == low
        assert getattr(Settings(_env_file=None, **{field: high}), field) == high
        for outside in (low - 1, high + 1):
            with pytest.raises(ValidationError):
                Settings(_env_file=None, **{field: outside})
