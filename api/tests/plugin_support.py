"""Helpers for the plugin tests (spec 046): write a plugin into a folder, build samples."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pyarrow as pa
import yaml

from tabayyun.plugins import host
from tabayyun.plugins.manifest import Plugin, load_manifest

HOUR_NS = 3_600_000_000_000
START_NS = 1_767_225_600_000_000_000  # 2026-01-01T00:00:00Z
WINDOW = (START_NS, START_NS + 24 * HOUR_NS)

# A finding over the whole window; plugin bodies return `[FINDING]` or change a copy.
PRELUDE = """
import os

def finding(context, summary="found", **more):
    return {"window": dict(context["window"]), "severity": "low", "affected_fraction": 0.5,
            "summary": summary, "evidence": {}, **more}
"""


def write_plugin(
    root: Path,
    plugin_id: str,
    checks: dict[str, str],
    *,
    defaults: dict[str, Any] | None = None,
    dimension: str = "plausibility",
) -> Path:
    """Write `<root>/<plugin_id>/` with one check per entry of `checks`: its id and the body
    of its function `(table, params, context)`. Returns the plugin's folder."""
    folder = root / plugin_id
    folder.mkdir(parents=True, exist_ok=True)
    source = [PRELUDE]
    listed = []
    for check_id, body in checks.items():
        listed.append(
            {
                "id": check_id,
                "entry": f"checks:{check_id}",
                "dimension": dimension,
                "summary": f"Test check {check_id}.",
                "defaults": dict(defaults or {}),
            }
        )
        source.append(
            f"def {check_id}(table, params, context):\n{textwrap.indent(textwrap.dedent(body), '    ')}\n"
        )
    # A YAML serializer, so that a default arrives with the type it was given (`repr(1e-9)`
    # is `1e-09`, which YAML reads as text).
    manifest = {"id": plugin_id, "name": f"Test {plugin_id}", "version": "1.0", "checks": listed}
    (folder / "plugin.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    (folder / "checks.py").write_text("\n".join(source))
    return folder


def load(root: Path, plugin_id: str, checks: dict[str, str], **kwargs: Any) -> Plugin:
    """`write_plugin`, loaded."""
    return load_manifest(write_plugin(root, plugin_id, checks, **kwargs))


def samples(n: int = 24, *, value: float = 1.5) -> pa.Table:
    """Hourly samples from the start of the window, as plugins get them."""
    return pa.table(
        {
            "ts": pa.array([START_NS + i * HOUR_NS for i in range(n)], pa.int64()),
            "value": pa.array([value + i for i in range(n)], pa.float64()),
            "quality": pa.array(["good"] * n, pa.string()),
        },
        schema=host.SAMPLES_SCHEMA,
    )


def series(*ids: str) -> list[host.SeriesInput]:
    """Series inputs with the same samples each."""
    return [
        host.SeriesInput(
            id=sid,
            table=samples(),
            info={"id": sid, "name": sid, "unit": None, "kind": "measurement", "expected_interval_ns": None},
        )
        for sid in ids
    ]


def context(series_id: str = "s1") -> dict[str, Any]:
    """A check's `context` for the test window."""
    return {
        "series": {
            "id": series_id,
            "name": None,
            "unit": None,
            "kind": "measurement",
            "expected_interval_ns": None,
        },
        "window": {"start": WINDOW[0], "end": WINDOW[1]},
        "now_ns": WINDOW[1] - 1,
    }
