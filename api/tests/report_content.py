"""A fixed report issue content (spec 048) for the tests of its PDF, CSV and email."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

DIMENSIONS = (
    "completeness",
    "timeliness",
    "validity",
    "accuracy",
    "consistency",
    "plausibility",
    "integrity",
)
METRICS = ("overall", *DIMENSIONS)
START = date(2026, 12, 7)
END = date(2026, 12, 13)
FORMULA_NAME = "=cmd|' /C calc'!A0"


def _days() -> list[date]:
    return [START + timedelta(days=i) for i in range((END - START).days + 1)]


def series_row(index: int, name: str, overall: float) -> dict[str, Any]:
    """One row of `series.rows`."""
    return {
        "series_id": f"00000000-0000-0000-0000-{index:012d}",
        "name": name,
        "asset_path": "plant/a",
        "unit": "kW",
        "source": "SCADA",
        "overall": overall,
        **{d: min(100.0, overall + 1.5) for d in DIMENSIONS},
        "open_findings": index % 4,
        "new_findings": index % 2,
    }


def content(
    *, name: str = "Plant A, weekly", names: tuple[str, ...] = ("feeder-1", "feeder-2", "pump-7")
) -> dict[str, Any]:
    """A content with one scored series per name, lowest score first."""
    rows = [series_row(i + 1, n, 61.25 + 10 * i) for i, n in enumerate(names)]
    means = {m: 70.0 + i for i, m in enumerate(METRICS)}
    tiles = [
        {
            "metric": m,
            "mean": means[m] + 0.37,
            "min": means[m] - 20,
            "n_series": len(rows),
            "trend": [
                {"day": d.isoformat(), "mean": means[m] + i, "n": len(rows)} for i, d in enumerate(_days())
            ],
        }
        for m in METRICS
    ]
    worst = [
        {
            "series_id": r["series_id"],
            "name": r["name"],
            "asset_path": r["asset_path"],
            "overall": r["overall"],
            "metric": "overall",
            "value": r["overall"],
            "open_findings": r["open_findings"],
            "computed_at": "2026-12-13T05:00:00Z",
        }
        for r in rows
    ]
    return {
        "version": 1,
        "report": {"name": name, "days": 7, "asset": "plant/", "source": {"id": "s-1", "name": "SCADA"}},
        "workspace": "Plant A",
        "generated_at": "2026-12-14T06:00:03Z",
        "overview": {
            "window": {"days": 7, "start": START.isoformat(), "end": END.isoformat()},
            "series": {"total": len(rows) + 2, "scored": len(rows)},
            "tiles": tiles,
            "worst": {"share": 0.05, "n": len(worst), "items": worst},
            "findings": {
                "open": {"critical": 1, "high": 2, "medium": 3, "low": 4},
                "days": [
                    {"day": d.isoformat(), "critical": i % 2, "high": i % 3, "medium": 1, "low": i}
                    for i, d in enumerate(_days())
                ],
            },
            "sources": [
                {
                    "id": "s-1",
                    "name": "SCADA",
                    "type": "opc_ua",
                    "enabled": True,
                    "status": "ok",
                    "last_fetch": "2026-12-13T23:00:00Z",
                    "n_series": 5,
                }
            ],
        },
        "series": {"total": len(rows), "listed": len(rows), "rows": rows},
    }


def empty_content() -> dict[str, Any]:
    """A content of a workspace without scored series and without sources."""
    return {
        "version": 1,
        "report": {"name": "Nothing yet", "days": 7, "asset": None, "source": None},
        "workspace": "Plant A",
        "generated_at": "2026-12-14T06:00:03Z",
        "overview": {
            "window": {"days": 7, "start": START.isoformat(), "end": END.isoformat()},
            "series": {"total": 0, "scored": 0},
            "tiles": [{"metric": m, "mean": None, "min": None, "n_series": 0, "trend": []} for m in METRICS],
            "worst": {"share": 0.05, "n": 0, "items": []},
            "findings": {
                "open": {"critical": 0, "high": 0, "medium": 0, "low": 0},
                "days": [
                    {"day": d.isoformat(), "critical": 0, "high": 0, "medium": 0, "low": 0} for d in _days()
                ],
            },
            "sources": [],
        },
        "series": {"total": 0, "listed": 0, "rows": []},
    }
