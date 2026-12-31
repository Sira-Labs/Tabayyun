"""Tabayyun core: Arrow-native time-series data-quality checks implemented in Rust.

Any object implementing the Arrow PyCapsule interface (`__arrow_c_stream__` or
`__arrow_c_array__`) is accepted as input: pyarrow tables and record batches, polars
DataFrames, pandas (>=2.2) via pyarrow, nanoarrow, ...
"""

from __future__ import annotations

import json
from typing import Any

from tabayyun_core import _native

__version__: str = _native.__version__

RowLimitError = _native.RowLimitError

__all__ = [
    "Cache",
    "RowLimitError",
    "builtin_checks",
    "chart",
    "check_catalogue",
    "compare_series",
    "downsample_m4",
    "modes",
    "profile",
    "repair",
    "residual",
    "run_checks",
    "run_checks_multi",
    "scatter",
    "synth",
    "validate_configs",
    "validate_repair",
    "__version__",
]


def builtin_checks() -> list[str]:
    """Ids of the built-in checks in catalogue order."""
    return list(_native.builtin_checks())


def check_catalogue() -> list[dict[str, Any]]:
    """Every built-in check: ``id``, ``scope`` (``series`` or ``group``), ``defaults`` (its
    default parameters), ``auto`` (parameters decided at run time, with ``source`` and
    ``note``) and ``mode_aware`` (whether it judges the running samples only on a series with
    operating modes, spec 090). Single-series checks come first (spec 027)."""
    return list(json.loads(_native.check_catalogue()))


def validate_configs(configs: list[dict[str, Any]]) -> None:
    """Raise ``ValueError`` when a configured check does not exist or refuses its parameters."""
    _native.validate_configs(json.dumps(configs))


def run_checks(
    data: Any,
    meta: dict[str, Any] | str,
    configs: list[dict[str, Any]] | None = None,
    *,
    now_ns: int | None = None,
    compute_profile: bool = True,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = None,
    ingest_col: str | None = None,
) -> dict[str, Any]:
    """Run checks on one series and return the report as a dict.

    ``meta`` needs at least ``{"id": ...}``; optional keys: ``unit``, ``kind``,
    ``expected_interval_ns``, ``physical_min``, ``physical_max``, ``resolution``,
    ``non_negative``, and those :func:`run_checks_multi` describes (``latitude`` and ``longitude``,
    ``irradiance_component``, ``ac_capacity``, ``compression``). ``configs`` is a list of ``{"id": ..., "params": {...}}``; ``None`` runs
    every built-in check with defaults. ``ingest_col`` names an arrival-time column and
    enables the latency check.
    """
    meta_json = meta if isinstance(meta, str) else json.dumps(meta)
    configs_json = None if configs is None else json.dumps(configs)
    return json.loads(
        _native.run_checks(
            data,
            meta_json,
            configs_json,
            now_ns,
            compute_profile,
            ts_col,
            value_col,
            quality_col,
            ingest_col,
        )
    )


def run_checks_multi(
    tables: dict[str, Any],
    metas: dict[str, dict[str, Any]] | None = None,
    groups: list[dict[str, Any]] | None = None,
    configs: list[dict[str, Any]] | None = None,
    *,
    now_ns: int | None = None,
    window: tuple[int, int] | None = None,
    compute_profile: bool = True,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = None,
    ingest_col: str | None = None,
    profiles: dict[str, dict[str, Any]] | None = None,
    extra_findings: dict[str, list[dict[str, Any]]] | None = None,
    series_configs: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run checks on several series and cross-series checks on their groups (spec 008).

    ``tables`` maps series id to Arrow data; ``metas`` maps series id to metadata as in
    :func:`run_checks`. ``groups`` is a list of ``{"id", "name", "kind", "members":
    [{"series_id", "role"}], "params"}`` with kind ``related``, ``redundant``, ``balance``, ``metering`` (roles
    ``interval``, ``register`` and ``reactive``; spec 042), ``irradiance`` (roles ``ghi``, ``dni`` and ``dhi``;
    spec 043) or ``turbine`` (roles ``power`` and ``wind_speed``, one each, and optionally
    ``temperature`` (°C), ``air_pressure`` (Pa, hPa, mbar or kPa), ``wind_direction``
    (degrees) and ``status`` (a code, no unit); params ``rated_power``, ``cut_in`` and
    ``cut_out``; spec 044, spec 065, spec 069) or ``statistics`` (roles ``mean`` and at
    least one of ``min``, ``max`` and ``std``, at most one each; params ``tolerance`` and
    ``min_duration``; spec 071). A series' metadata may carry ``latitude`` and ``longitude`` (degrees, both or
    neither): the PV checks need them. ``irradiance_component`` (``ghi``, ``dni``, ``dhi`` or ``poa``) says
    which irradiance a W/m² series measures. ``ac_capacity`` (a number above 0, in the series' unit) is the
    AC capacity of the PV plant a power series belongs to: the clipping check runs on series that have it.
    ``compression`` (``{"exc_dev", "comp_dev", "comp_max_ns"}``, each optional: the historian's dead bands in
    the series' unit, 0 or above, and the longest time without an archived point in ns, above 0; spec 075)
    says how the historian compressed the series: ``tby.flatline``, ``tby.resolution_loss`` and
    ``tby.interpolation_artifacts`` then say once what the compression explains.
    ``operating_modes`` (``{"idle": {"below" or "above", "min_duration_ns"}, "maintenance":
    [{"from_ns", "to_ns"}]}``, each optional; spec 090) says when the asset is idle or in maintenance: the
    mode-aware checks (``mode_aware`` in :func:`check_catalogue`) then judge the running samples only, every
    finding carries ``evidence.mode`` and the profile a ``by_mode``.
    ``window`` is ``(start_ns, end_ns)``; without it the window spans the data. Returns
    ``{"reports": {series_id: report}, "groups_skipped": [{"group_id", "reason", "missing"}]}``
    where each report has the shape :func:`run_checks` returns.

    ``profiles`` maps series id to a stored baseline profile (as :func:`profile` returns it):
    a series listed there is checked against it, any other against the profile of its own
    data (spec 028). The report's ``profile`` is the one that was used.

    ``extra_findings`` maps series id to findings of plugin checks (spec 046), each
    ``{"check_id", "dimension", "severity", "window": {"start", "end"}, "affected_fraction",
    "summary", "evidence"}``. They are added to that series' findings before it is scored; a
    ``check_id`` that does not start with ``plugin.`` or a series without a table raises
    ``ValueError``.

    ``series_configs`` maps series id to a list of ``{"id", "params", "enabled"}`` (spec 047):
    a series listed there runs the single-series checks of its list (an empty list: none)
    instead of those in ``configs``; cross-series checks always come from ``configs``. An
    entry for a series without a table, or one naming a cross-series check, raises
    ``ValueError``.
    """
    return json.loads(
        _native.run_checks_multi(
            tables,
            json.dumps(metas or {}),
            json.dumps(groups or []),
            None if configs is None else json.dumps(configs),
            now_ns,
            window,
            compute_profile,
            ts_col,
            value_col,
            quality_col,
            ingest_col,
            None if profiles is None else json.dumps(profiles),
            None if not extra_findings else json.dumps(extra_findings),
            None if not series_configs else json.dumps(series_configs),
        )
    )


def profile(
    data: Any,
    meta: dict[str, Any] | str,
    *,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = None,
) -> dict[str, Any]:
    """Baseline profile (sampling interval, robust statistics, noise floor, quality mix)."""
    meta_json = meta if isinstance(meta, str) else json.dumps(meta)
    return json.loads(_native.profile(data, meta_json, ts_col, value_col, quality_col))


def modes(
    data: Any,
    meta: dict[str, Any] | str,
    *,
    window: tuple[int, int] | None = None,
    limit: int = 500,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = None,
) -> dict[str, Any]:
    """The operating modes of one series (spec 090), from ``meta["operating_modes"]``.

    Returns ``{"defined", "shares": {"running", "idle", "maintenance"}, "windows": [{"mode",
    "from_ns", "to_ns"}], "truncated"}``: the share of the samples in each mode and the idle and
    maintenance windows, cut to ``window`` (``(start_ns, end_ns)``), the newest first and at most
    ``limit`` (``truncated`` says that there were more). Without a definition ``defined`` is false.
    """
    meta_json = meta if isinstance(meta, str) else json.dumps(meta)
    return json.loads(_native.modes(data, meta_json, window, limit, ts_col, value_col, quality_col))


def downsample_m4(data: Any, buckets: int, *, ts_col: str = "ts", value_col: str = "value") -> Any:
    """M4 downsampling for charts; returns a pyarrow RecordBatch with ``ts`` and ``value``."""
    return _native.downsample_m4(data, buckets, ts_col, value_col)


def chart(
    data: Any,
    from_ns: int,
    to_ns: int,
    buckets: int,
    *,
    expected_interval_ns: int | None = None,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = "quality",
) -> dict[str, Any]:
    """Chart points of one series over ``[from_ns, to_ns)`` (spec 025).

    M4 on ``buckets`` equal bins of the window, with a NaN inserted where a gap should break
    the line, and the runs of non-good quality. Returns ``ts`` (list of int ns), ``values``
    (list of float), ``quality`` (list of ``(start_ns, end_ns, class)``) and ``n_raw``.
    """
    return dict(
        _native.chart(data, from_ns, to_ns, buckets, expected_interval_ns, ts_col, value_col, quality_col)
    )


def compare_series(
    data: Any,
    from_ns: int,
    to_ns: int,
    buckets: int,
    *,
    expected_interval_ns: int | None = None,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = "quality",
) -> dict[str, Any]:
    """One series of the compare view over ``[from_ns, to_ns)`` (spec 018).

    Returns the chart points of :func:`chart` (``ts``, ``values``, ``n_raw``) and ``stats``:
    ``min``, ``max``, ``mean``, ``sd`` (population), ``first_ts`` and ``first_value`` of the
    window's usable, finite raw samples, or ``None`` when it holds none. The statistics do not
    depend on ``buckets``.
    """
    out = dict(
        _native.compare_series(
            data, from_ns, to_ns, buckets, expected_interval_ns, ts_col, value_col, quality_col
        )
    )
    if out["stats"] is not None:
        out["stats"] = dict(out["stats"])
    return out


def residual(
    tables: dict[str, Any],
    metas: dict[str, dict[str, Any]],
    members: list[tuple[str, float]],
    from_ns: int,
    to_ns: int,
    *,
    grid: str | None = None,
    buckets: int | None = None,
    loss: tuple[float, float] | None = None,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = "quality",
) -> dict[str, Any]:
    """Residual of a balance or a pair over ``[from_ns, to_ns)`` (spec 018).

    ``members`` lists ``(series_id, sign)`` in order: ``+1`` for inputs and a pair's first
    member, ``-1`` for outputs and the second. The members are aligned on the grid the checks
    use, and the residual exists only in grid bins where every member has a value. ``grid``
    is ``auto`` (the coarsest expected interval among the members, the default) or a duration
    such as ``15m``.

    Returns ``grid_ns``, ``missing`` (members without a usable, finite sample in the window;
    then there is no residual), ``ts`` and ``residual``. Without ``buckets`` these are per grid
    bin, with ``sum_in``. With ``buckets`` they are chart points on that many bins of the
    window, with the band ``lo`` and ``hi`` when ``loss`` gives ``(loss_min, loss_max)``.
    """
    return dict(
        _native.residual(
            tables,
            json.dumps(metas),
            members,
            from_ns,
            to_ns,
            grid,
            buckets,
            loss,
            ts_col,
            value_col,
            quality_col,
        )
    )


def synth(n: int = 1440, interval_ns: int = 60_000_000_000, seed: int = 42, faults: list[str] | None = None) -> Any:
    """Deterministic synthetic series (pyarrow RecordBatch) with optional injected faults."""
    return _native.synth(n, interval_ns, seed, list(faults or []))


class Cache:
    """Parquet cache of raw observations on local disk or S3-compatible storage (spec 006).

    ``store`` holds ``url`` (a path, ``file://`` or ``s3://bucket[/prefix]``) and, for S3,
    ``s3_endpoint``, ``s3_region``, ``s3_access_key_id``, ``s3_secret_access_key`` and
    ``s3_allow_http``. Keep one instance per process: it owns the store client.
    """

    def __init__(self, store: dict[str, Any]) -> None:
        self._native = _native.Cache(json.dumps(store))

    def write(
        self,
        layer: str,
        source_id: str,
        data: Any,
        meta: dict[str, Any] | str,
        *,
        ts_col: str = "ts",
        value_col: str = "value",
        quality_col: str | None = None,
        ingest_col: str | None = None,
    ) -> dict[str, Any]:
        """Write one series (``meta["id"]`` is its cache id); returns files, rows, start_ns, end_ns."""
        meta_json = meta if isinstance(meta, str) else json.dumps(meta)
        report: dict[str, Any] = json.loads(
            self._native.write(layer, source_id, data, meta_json, ts_col, value_col, quality_col, ingest_col)
        )
        return report

    def read(
        self,
        layer: str,
        source_id: str,
        series_ids: list[str],
        start_ns: int,
        end_ns: int,
        *,
        max_rows: int | None = None,
    ) -> dict[str, Any]:
        """Series over ``[start_ns, end_ns)`` as pyarrow RecordBatches keyed by id, in request order.

        With ``max_rows`` the read raises ``RowLimitError`` as soon as the window holds more
        rows than that, without decoding or fetching the rest. The rows are counted as stored,
        over all the series together: a timestamp written twice counts twice, although only
        its latest write is returned.
        """
        return dict(self._native.read(layer, source_id, list(series_ids), start_ns, end_ns, max_rows))


def scatter(
    tables: dict[str, Any],
    metas: dict[str, dict[str, Any]],
    x: str,
    y: str,
    from_ns: int,
    to_ns: int,
    *,
    grid: str | None = None,
    max_points: int = 2000,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = "quality",
) -> dict[str, Any]:
    """Series ``y`` against series ``x`` over ``[from_ns, to_ns)`` (spec 033).

    Both are aligned on the grid the checks use; every grid bin in which both have a value is
    one point. ``grid`` is ``auto`` (the coarser expected interval of the two, the default) or
    a duration such as ``15m``.

    Returns ``grid_ns``, ``n_bins`` (the number of such bins), ``r`` (the Pearson correlation
    over all of them, or None), at most ``max_points`` points in time order as ``ts``, ``x``
    and ``y``, and ``missing`` (series without a usable, finite sample in the window; then
    there are no points). Above the cap the points are a selection that keeps the cloud's
    density over time and the points that leave it.
    """
    return dict(
        _native.scatter(
            tables,
            json.dumps(metas),
            x,
            y,
            from_ns,
            to_ns,
            grid,
            max_points,
            ts_col,
            value_col,
            quality_col,
        )
    )


def repair(
    table: Any,
    meta: dict[str, Any],
    start_ns: int,
    end_ns: int,
    op: dict[str, Any],
    *,
    ts_col: str = "ts",
    value_col: str = "value",
    quality_col: str | None = None,
    max_ranges: int = 1000,
    wind_speed: Any | None = None,
    wind_speed_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply one repair operation to ``[start_ns, end_ns)`` of a series (specs 034, 035, 057).

    ``op`` names the method and its parameters, for example
    ``{"method": "impute.linear", "max_gap_ns": 3_600_000_000_000}``. The table is only read.

    ``wind_speed`` is the wind speed at the turbine, which ``impute.power_curve`` needs
    (spec 066): a table with the columns of ``table`` (``ts_col``, ``value_col`` and, when
    given, ``quality_col``), with ``wind_speed_meta`` as its metadata.

    Returns ``method``, ``unrepaired`` (holes and missing timestamps left as they were),
    ``changed``, ``added`` and ``removed`` (samples that differ from the input), ``rows`` and
    ``window`` (the repaired rows inside the window, a ``pyarrow.RecordBatch`` with ``ts``,
    ``value`` and ``quality``), ``ranges``: the touched timestamps as at most
    ``max_ranges`` runs ``{start_ns, end_ns, changed, added, removed}``, and ``steps``: for
    ``impute.precedence`` what each step filled as ``{"method", "filled"}``, empty otherwise.

    Raises ``ValueError`` for an unknown method, a refused parameter or an empty window.
    """
    out = dict(
        _native.repair(
            table,
            json.dumps(meta),
            start_ns,
            end_ns,
            json.dumps(op),
            ts_col,
            value_col,
            quality_col,
            max_ranges,
            wind_speed,
            None if wind_speed_meta is None else json.dumps(wind_speed_meta),
        )
    )
    out["ranges"] = json.loads(out["ranges"])
    return out


def validate_repair(meta: dict[str, Any], op: dict[str, Any]) -> None:
    """Raise ``ValueError`` when ``op`` is unknown or refuses its parameters for a series with
    the metadata ``meta`` (spec 035)."""
    _native.validate_repair(json.dumps(meta), json.dumps(op))
