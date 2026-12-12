"""The plugin author's harness (spec 046): `python -m tabayyun.plugins check <plugin dir>`.

Validates the manifest and runs every check with its defaults, in the sandbox, on a
synthetic day of minute data from the core's generator. Prints the findings and exits 0, or
the error and exits 1.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import structlog
import tabayyun_core as tc
from pydantic import ValidationError

from tabayyun.plugins import host
from tabayyun.plugins.manifest import ManifestError, Plugin, load_manifest
from tabayyun.settings import Settings

MINUTE_NS = 60_000_000_000
DAY_SAMPLES = 24 * 60
# Faults of the core's generator the day carries, so that a check has something to find.
FAULTS = ("gap", "flatline", "spikes", "nans")
# Three hours of the day are rounded to whole numbers, as a source with a coarse resolution
# would report them.
ROUNDED = (900, 1080)
SERIES = {
    "id": "synthetic",
    "name": "Synthetic day",
    "unit": None,
    "kind": "measurement",
    "expected_interval_ns": MINUTE_NS,
}


def synthetic_day() -> pa.Table:
    """A day of minute samples from the core's generator with a gap, a flat stretch, spikes,
    missing values and three hours of whole numbers, as plugin checks get their samples."""
    table = host.samples_table(tc.synth(n=DAY_SAMPLES, interval_ns=MINUTE_NS, faults=list(FAULTS)))
    value = table.column("value").combine_chunks()
    position = pa.array(range(table.num_rows), pa.int64())
    in_stretch = pc.and_(pc.greater_equal(position, ROUNDED[0]), pc.less(position, ROUNDED[1]))
    rounded = pc.if_else(in_stretch, pc.round(value), value)
    return table.set_column(table.schema.get_field_index("value"), "value", rounded)


def check_plugin(directory: Path, config: host.HostConfig) -> tuple[dict[str, Any], bool]:
    """Run every check of the plugin in `directory` with its defaults on the synthetic day.

    Returns the report to print and whether everything ran.

    Raises:
        ManifestError: the manifest is not valid.
    """
    plugin: Plugin = load_manifest(directory)
    table = synthetic_day()
    ts = table.column("ts")
    window = (ts[0].as_py(), ts[len(ts) - 1].as_py() + 1)
    context = {"series": SERIES, "window": {"start": window[0], "end": window[1]}, "now_ns": window[1] - 1}
    checks: list[dict[str, Any]] = []
    ok = True
    with host.PluginSession(plugin, config) as session:
        for check in plugin.checks:
            entry: dict[str, Any] = {"check": check.full_id}
            try:
                entry["findings"] = session.run(check, dict(check.defaults), context, table, window)
            except host.CheckFailedError as exc:
                entry["error"] = str(exc)
                ok = False
            checks.append(entry)
        report = {
            "plugin": {"id": plugin.id, "name": plugin.name, "version": plugin.version},
            "sandbox": {
                "mode": config.mode,
                "layers": session.report.get("layers"),
                "landlock_abi": session.report.get("landlock_abi"),
            },
            "samples": table.num_rows,
            "window": {"start": window[0], "end": window[1]},
            "checks": checks,
        }
    if not ok and session.stderr_tail.strip():
        report["stderr"] = session.stderr_tail.strip().splitlines()[-20:]
    return report, ok


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run; returns the exit code."""
    parser = argparse.ArgumentParser(prog="python -m tabayyun.plugins", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="validate a plugin and run its checks on synthetic data")
    check.add_argument("directory", type=Path, help="the plugin's folder (the one with plugin.yaml)")
    args = parser.parse_args(argv)
    # Standard output carries the report alone; what the host logs goes to standard error.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    # The limits and the sandbox mode come from the same variables the worker reads.
    try:
        config = host.HostConfig.from_settings(Settings())
    except ValidationError as exc:
        # Only what is wrong and where: a message of pydantic's repeats the value it refused.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'settings'}: {e['msg']}" for e in exc.errors()
        )
        sys.stderr.write(f"error: invalid settings: {problems}\n")
        return 1
    try:
        report, ok = check_plugin(args.directory.resolve(), config)
    except ManifestError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    if not ok:
        sys.stderr.write("error: a check did not run; see `error` above\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
