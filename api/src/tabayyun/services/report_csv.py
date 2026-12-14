"""A report issue's series as CSV (spec 048): one row per listed series. No I/O."""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from typing import Any

from tabayyun.db.models import SCORE_DIMENSIONS
from tabayyun.services.triage import csv_cell

COLUMNS = (
    "series_id",
    "name",
    "asset_path",
    "unit",
    "source",
    "overall",
    *SCORE_DIMENSIONS,
    "open_findings",
    "new_findings",
)


def render(content: Mapping[str, Any]) -> str:
    """The rows of `content["series"]` as CSV text with RFC 4180 line ends: the header, then
    one row per listed series in the stored order. Cells are escaped as the findings export
    escapes them, so a name cannot become a formula in a spreadsheet."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for row in (content.get("series") or {}).get("rows") or []:
        writer.writerow([csv_cell(row.get(column)) for column in COLUMNS])
    return out.getvalue()
