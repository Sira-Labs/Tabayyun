"""Tables and a child process for the Explorer's tests (spec 093)."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa

HOUR_NS = 3600 * 10**9
SCHEMA = pa.schema([("ts", pa.timestamp("ns", tz="UTC")), ("value", pa.float64()), ("quality", pa.string())])
# A cross join of 9 × 10^12 pairs: hours on any machine, and nothing DataFusion can shorten.
SLOW_SQL = (
    "SELECT sum(x.v * y.v) FROM generate_series(1, 3000000) AS x(v) "
    "CROSS JOIN generate_series(1, 3000000) AS y(v)"
)
CHILD = (sys.executable, "-I", "-m", "tabayyun.explorer.child")


def hourly(values: list[float | None], quality: str = "good") -> pa.Table:
    """A table of hourly samples from the epoch, one per value."""
    return pa.table(
        {
            "ts": pa.array([h * HOUR_NS for h in range(len(values))], pa.timestamp("ns", tz="UTC")),
            "value": pa.array(values, pa.float64()),
            "quality": pa.array([quality] * len(values), pa.string()),
        },
        schema=SCHEMA,
    )


def write_ipc(path: Path, table: pa.Table) -> None:
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, table.schema) as writer:
        writer.write_table(table)


def read_ipc(path: Path) -> pa.Table:
    with pa.OSFile(str(path), "rb") as source:
        return pa.ipc.open_file(source).read_all()


@dataclass
class Ended:
    """How a child ended: its exit code, its status line (None without one) and its result."""

    returncode: int
    status: dict[str, Any] | None
    directory: Path

    @property
    def table(self) -> pa.Table:
        return read_ipc(self.directory / "result.arrow")

    @property
    def rows(self) -> list[dict[str, Any]]:
        return list(self.table.to_pylist())


def run_child(
    directory: Path,
    sql: str,
    tables: dict[str, pa.Table],
    *,
    max_result_rows: int = 100,
    max_result_bytes: int = 1 << 20,
    max_result_cells: int = 100_000,
    memory_mb: int = 64,
    headroom_mb: int = 512,
    timeout: float = 60,
) -> Ended:
    """Run the real child module on `sql` over `tables` in `directory`, as the runner does:
    no shell, an empty environment, isolated mode, the request on stdin."""
    entries = []
    for index, (name, table) in enumerate(tables.items()):
        write_ipc(directory / f"table{index}.arrow", table)
        entries.append({"name": name, "file": f"table{index}.arrow"})
    request = {
        "sql": sql,
        "tables": entries,
        "result_file": "result.arrow",
        "max_result_rows": max_result_rows,
        "max_result_bytes": max_result_bytes,
        "max_result_cells": max_result_cells,
        "memory_bytes": memory_mb << 20,
        "headroom_bytes": headroom_mb << 20,
        "cpu_s": 120,
        "partitions": 2,
    }
    done = subprocess.run(
        CHILD, input=json.dumps(request).encode(), capture_output=True, env={}, cwd=directory, timeout=timeout
    )
    lines = done.stdout.decode().strip().splitlines()
    return Ended(done.returncode, json.loads(lines[-1]) if lines else None, directory)
