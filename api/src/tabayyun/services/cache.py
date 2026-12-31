"""Parquet cache access for runs (spec 006).

The worker (and the API in inline mode) holds one `RunCache`. It opens the store on first
use, so a misconfigured or unreachable store fails the cache step of a run, never the process
start or the run itself.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pyarrow as pa
import tabayyun_core

from tabayyun.settings import Settings

RAW_LAYER = "raw"
# Columns of a corrected-layer version: no ingest time, the rows are computed.
LAYER_COLUMNS = ("ts", "value", "quality")


def corrected_layer(version: int) -> str:
    """The cache layer of a corrected version (spec 035)."""
    return f"corrected/v{version}"


def cache_scheme(cache_url: str) -> str:
    """The scheme of the cache's root, for a process's start line (spec 091): `s3`, or `file`
    for a path. The rest of the URL (a bucket, a folder) stays out of the log."""
    scheme, found, _ = cache_url.partition("://")
    return scheme.lower() if found and scheme else "file"


def store_config(settings: Settings) -> dict[str, Any]:
    """The core's `StoreConfig` from settings; the secret leaves `SecretStr` only here."""
    secret = settings.s3_secret_access_key
    return {
        "url": settings.cache_url,
        "s3_endpoint": settings.s3_endpoint,
        "s3_region": settings.s3_region,
        "s3_access_key_id": settings.s3_access_key_id,
        "s3_secret_access_key": secret.get_secret_value() if secret else None,
        "s3_allow_http": settings.s3_allow_http,
    }


@dataclass(frozen=True)
class CacheWrite:
    """What one series write stored."""

    rows: int
    files: int
    start_ns: int
    end_ns: int


class CacheError(Exception):
    """The store could not be opened, read or written; `str()` is one line for run stats."""


class CacheRowLimitError(Exception):
    """A read with `max_rows` found more rows in its window than that: the caller asked for
    too much. Deliberately not a `CacheError`, which says the store could not be read and
    is answered as unavailable; only a caller that passes `max_rows` can see this one."""


def _limit(max_rows: int | None) -> dict[str, int]:
    """The keyword of a read with a row limit; nothing for a read without one, which then
    calls the core exactly as it did before there was a limit."""
    return {} if max_rows is None else {"max_rows": max_rows}


def _cache_error(exc: BaseException) -> CacheError:
    """One-line CacheError from any error the core raised."""
    lines = str(exc).strip().splitlines()
    return CacheError((lines[0] if lines else type(exc).__name__)[:500])


class RunCache:
    """Lazily opened, thread-safe handle on the Parquet cache (the core releases the GIL)."""

    def __init__(self, store: dict[str, Any]) -> None:
        self._store = store
        self._cache: tabayyun_core.Cache | None = None
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Settings) -> RunCache:
        """Handle for the store the settings name."""
        return cls(store_config(settings))

    def _open(self) -> tabayyun_core.Cache:
        with self._lock:
            if self._cache is None:
                self._cache = tabayyun_core.Cache(self._store)
            return self._cache

    def write_series(
        self,
        *,
        source_id: str,
        series_id: str,
        table: pa.Table,
        ts_col: str,
        value_col: str,
        quality_col: str | None,
        ingest_col: str | None,
    ) -> CacheWrite:
        """Write one series to the raw layer; blocking, call it from a thread.

        Raises:
            CacheError: the store cannot be opened or the write failed, whatever the cause.
        """
        try:
            report = self._open().write(
                RAW_LAYER,
                source_id,
                table,
                {"id": series_id},
                ts_col=ts_col,
                value_col=value_col,
                quality_col=quality_col,
                ingest_col=ingest_col,
            )
        # The core maps store and Parquet errors to ValueError, but the cache step runs after the
        # run succeeded and must never fail it: any ordinary error (a panic surfacing as
        # RuntimeError, a TypeError from a bad store config) becomes a CacheError.
        except Exception as exc:  # noqa: BLE001
            raise _cache_error(exc) from exc
        return CacheWrite(
            rows=int(report["rows"]),
            files=len(report["files"]),
            start_ns=int(report["start_ns"]),
            end_ns=int(report["end_ns"]),
        )

    def read_series(
        self,
        *,
        source_id: str,
        series_ids: Sequence[str],
        start_ns: int,
        end_ns: int,
        max_rows: int | None = None,
    ) -> dict[str, pa.RecordBatch]:
        """Raw-layer rows of series of one source over `[start_ns, end_ns)`; blocking.

        Returns a batch (columns ts, value, quality and ingest_ts when every row has one) per
        series that has rows; series without rows are absent.

        With `max_rows` the core stops as soon as the window holds more rows than that, over
        all the series together and counted as stored (a timestamp written twice counts
        twice): the rest is neither decoded nor fetched, and no row reaches Python.

        Raises:
            CacheRowLimitError: the window holds more than `max_rows` rows.
            CacheError: the store cannot be opened or read, whatever the cause.
        """
        try:
            batches = self._open().read(
                RAW_LAYER, source_id, list(series_ids), start_ns, end_ns, **_limit(max_rows)
            )
        except tabayyun_core.RowLimitError as exc:
            raise CacheRowLimitError(str(exc)) from exc
        # A dataset run cannot proceed without its data; the caller fails the run with this line.
        except Exception as exc:  # noqa: BLE001
            raise _cache_error(exc) from exc
        return {sid: b for sid, b in batches.items() if b.num_rows > 0}

    def write_layer(self, *, layer: str, source_id: str, series_id: str, batch: pa.RecordBatch) -> CacheWrite:
        """Write rows (`ts`, `value`, `quality`) of one series to a corrected layer; blocking.

        Raises:
            ValueError: `layer` is the raw layer, which only `write_series` writes.
            CacheError: the store cannot be opened or the write failed, whatever the cause.
        """
        if layer == RAW_LAYER:
            raise ValueError("write_layer does not write the raw layer")
        try:
            report = self._open().write(layer, source_id, batch, {"id": series_id}, quality_col="quality")
        # As in `write_series`: whatever the core raises is one line for the caller to store.
        except Exception as exc:  # noqa: BLE001
            raise _cache_error(exc) from exc
        return CacheWrite(
            rows=int(report["rows"]),
            files=len(report["files"]),
            start_ns=int(report["start_ns"]),
            end_ns=int(report["end_ns"]),
        )

    def read_layer(
        self,
        *,
        layer: str,
        source_id: str,
        series_id: str,
        start_ns: int,
        end_ns: int,
        max_rows: int | None = None,
    ) -> pa.RecordBatch | None:
        """Rows of one series in any layer over `[start_ns, end_ns)`, None without rows; blocking.
        `max_rows` as in `read_series`.

        Raises:
            CacheRowLimitError: the window holds more than `max_rows` rows.
            CacheError: the store cannot be opened or read, whatever the cause.
        """
        try:
            batches = self._open().read(layer, source_id, [series_id], start_ns, end_ns, **_limit(max_rows))
        except tabayyun_core.RowLimitError as exc:
            raise CacheRowLimitError(str(exc)) from exc
        # As in `read_series`.
        except Exception as exc:  # noqa: BLE001
            raise _cache_error(exc) from exc
        batch = batches.get(series_id)
        return batch if batch is not None and batch.num_rows > 0 else None
