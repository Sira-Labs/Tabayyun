"""The report's CSV (spec 048): its header, one row per listed series, and cells that cannot
become formulas."""

from __future__ import annotations

import csv
import io

from report_content import DIMENSIONS, FORMULA_NAME, content, empty_content
from tabayyun.services import report_csv

HEADER = (
    "series_id,name,asset_path,unit,source,overall,completeness,timeliness,validity,accuracy,"
    "consistency,plausibility,integrity,open_findings,new_findings"
)


def rows_of(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline="")))


def test_header_and_one_row_per_listed_series():
    fixed = content()
    text = report_csv.render(fixed)
    assert text.split("\r\n")[0] == HEADER
    header, *rows = rows_of(text)
    assert len(rows) == len(fixed["series"]["rows"]) == 3
    first = dict(zip(header, rows[0], strict=True))
    stored = fixed["series"]["rows"][0]
    assert first["series_id"] == stored["series_id"] and first["name"] == "feeder-1"
    assert (first["asset_path"], first["unit"], first["source"]) == ("plant/a", "kW", "SCADA")
    assert float(first["overall"]) == stored["overall"]
    assert [float(first[d]) for d in DIMENSIONS] == [stored[d] for d in DIMENSIONS]
    assert (first["open_findings"], first["new_findings"]) == ("1", "1")


def test_a_name_cannot_become_a_formula():
    risky = (FORMULA_NAME, "+1+1", "-2", "@SUM(A1)", "\t=1", "\r=1", 'quote " and, comma', "line\nbreak")
    text = report_csv.render(content(names=risky))
    names = [row[1] for row in rows_of(text)[1:]]
    assert names == [
        "'" + FORMULA_NAME,
        "'+1+1",
        "'-2",
        "'@SUM(A1)",
        "'\t=1",
        "'\r=1",
        'quote " and, comma',
        "line\nbreak",
    ]
    assert not any(name.startswith(("=", "+", "-", "@", "\t", "\r")) for name in names)


def test_missing_values_are_empty_cells():
    fixed = content(names=("only",))
    fixed["series"]["rows"][0] |= {"asset_path": None, "unit": None, "validity": None}
    header, row = rows_of(report_csv.render(fixed))
    cells = dict(zip(header, row, strict=True))
    assert (cells["asset_path"], cells["unit"], cells["validity"]) == ("", "", "")


def test_no_series_gives_the_header_only():
    assert report_csv.render(empty_content()) == HEADER + "\r\n"
    assert report_csv.render({}) == HEADER + "\r\n"
