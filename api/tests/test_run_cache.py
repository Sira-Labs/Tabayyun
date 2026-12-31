"""RunCache turns every ordinary failure into a one-line CacheError (spec 006)."""

import pyarrow as pa
import pytest

from tabayyun.services.cache import CacheError, CacheRowLimitError, RunCache

TABLE = pa.table({"ts": pa.array([1_700_000_000_000_000_000], pa.int64()), "value": [1.0]})


def _write(cache: RunCache) -> None:
    cache.write_series(
        source_id="src",
        series_id="s",
        table=TABLE,
        ts_col="ts",
        value_col="value",
        quality_col=None,
        ingest_col=None,
    )


@pytest.mark.parametrize(
    ("exc", "message"),
    [
        (ValueError("cache error: put x: access denied\nmore detail"), "cache error: put x: access denied"),
        (ValueError(""), "ValueError"),
        (RuntimeError("   "), "RuntimeError"),
        (TypeError("bad store config"), "bad store config"),
    ],
)
def test_failures_become_cache_errors(monkeypatch, exc, message):
    """The first line of the message, or the type name when there is none."""
    cache = RunCache({"url": "unused"})

    def boom():
        raise exc

    monkeypatch.setattr(cache, "_open", boom)
    with pytest.raises(CacheError) as err:
        _write(cache)
    assert str(err.value) == message
    assert err.value.__cause__ is exc


def test_message_is_capped(monkeypatch):
    cache = RunCache({"url": "unused"})

    def boom():
        raise ValueError("x" * 2000)

    monkeypatch.setattr(cache, "_open", boom)
    with pytest.raises(CacheError) as err:
        _write(cache)
    assert len(str(err.value)) == 500


def test_bad_url_is_a_cache_error(tmp_path):
    """An unsupported scheme fails the write, not the process."""
    with pytest.raises(CacheError, match="unsupported"):
        _write(RunCache({"url": "gs://bucket"}))


SECOND = 10**9
T0 = 1_700_000_000 * SECOND


def _seconds(n: int) -> pa.Table:
    """`n` samples a second apart from T0."""
    return pa.table({"ts": pa.array([T0 + i * SECOND for i in range(n)], pa.int64()), "value": [1.0] * n})


def _dense(tmp_path, n: int) -> RunCache:
    cache = RunCache({"url": str(tmp_path)})
    cache.write_series(
        source_id="src",
        series_id="s",
        table=_seconds(n),
        ts_col="ts",
        value_col="value",
        quality_col=None,
        ingest_col=None,
    )
    return cache


def test_a_read_with_a_row_limit_is_refused_by_the_core_not_as_a_store_failure(tmp_path):
    """Spec 093: `max_rows` is passed to the core's reader, which stops there. The error is
    its own class: a `CacheError` says the store is unavailable and is answered 503."""
    cache = _dense(tmp_path, 5000)
    window = {"source_id": "src", "series_ids": ["s"], "start_ns": T0, "end_ns": T0 + 5000 * SECOND}
    whole = cache.read_series(**window)
    assert whole["s"].num_rows == 5000
    assert cache.read_series(**window, max_rows=None)["s"].equals(whole["s"])
    assert cache.read_series(**window, max_rows=5000)["s"].equals(whole["s"])
    with pytest.raises(CacheRowLimitError, match="more than 4999 rows") as caught:
        cache.read_series(**window, max_rows=4999)
    assert not isinstance(caught.value, CacheError) and not issubclass(CacheRowLimitError, CacheError)
    # Only the window's rows count.
    part = cache.read_series(
        source_id="src", series_ids=["s"], start_ns=T0, end_ns=T0 + 10 * SECOND, max_rows=10
    )
    assert part["s"].num_rows == 10
    # The same for a layer.
    batch = whole["s"].select(["ts", "value", "quality"])
    cache.write_layer(layer="corrected/v1", source_id="src", series_id="s", batch=batch)
    layer = {"layer": "corrected/v1", "source_id": "src", "series_id": "s", "start_ns": T0}
    assert cache.read_layer(**layer, end_ns=T0 + 5000 * SECOND, max_rows=5000).num_rows == 5000
    with pytest.raises(CacheRowLimitError):
        cache.read_layer(**layer, end_ns=T0 + 5000 * SECOND, max_rows=100)
    # A store that cannot be read is a CacheError with or without a limit.
    broken = RunCache({"url": "gs://bucket"})
    with pytest.raises(CacheError, match="unsupported"):
        broken.read_series(**window, max_rows=10)


def test_a_read_without_a_limit_calls_the_core_as_before(monkeypatch):
    """No `max_rows` keyword reaches the core unless one was given."""
    calls = []

    class Core:
        def read(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {}

    cache = RunCache({"url": "unused"})
    monkeypatch.setattr(cache, "_open", Core)
    cache.read_series(source_id="src", series_ids=["s"], start_ns=1, end_ns=2)
    cache.read_layer(layer="corrected/v1", source_id="src", series_id="s", start_ns=1, end_ns=2)
    cache.read_series(source_id="src", series_ids=["s"], start_ns=1, end_ns=2, max_rows=7)
    assert [kwargs for _, kwargs in calls] == [{}, {}, {"max_rows": 7}]
