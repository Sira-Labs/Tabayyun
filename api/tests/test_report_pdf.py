"""The report's PDF (spec 048, ADR-0026): what it says, that it is the same every time, and
that no content makes the rendering fail."""

from __future__ import annotations

import io

import pytest
from pypdf import PdfReader

from report_content import END, METRICS, START, content, empty_content
from tabayyun.services import report_pdf

A4_POINTS = (595.28, 841.89)


def pages_of(pdf: bytes) -> list[str]:
    """The text of each page, read back from the file."""
    assert pdf.startswith(b"%PDF-")
    return [page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages]


def test_the_pdf_says_what_the_content_holds():
    fixed = content()
    pdf = report_pdf.render(fixed)
    reader = PdfReader(io.BytesIO(pdf))
    box = reader.pages[0].mediabox
    assert (float(box.width), float(box.height)) == pytest.approx(A4_POINTS, abs=0.01)
    text = "\n".join(pages_of(pdf))
    assert "Plant A, weekly" in text and "Workspace: Plant A" in text
    assert f"Window: {START} to {END} (7 days, UTC)" in text
    assert "Filters: asset path starts with plant/; source SCADA" in text
    assert "Generated: 2026-12-14 06:00:03 UTC" in text
    # Each metric's row: mean, lowest value and number of series.
    for tile in fixed["overview"]["tiles"]:
        row = f"{tile['metric'].capitalize()} {tile['mean']:.1f} {tile['min']:.1f} {tile['n_series']}"
        assert row in text, row
    assert len(fixed["overview"]["tiles"]) == len(METRICS)
    # Unresolved findings by severity and the new ones of the window.
    assert "Critical 1 3" in text and "Low 4 21" in text and "All 10 37" in text
    # The worst series with metric, value, overall score and open findings; then the sources.
    for item in fixed["overview"]["worst"]["items"]:
        assert item["name"] in text
    assert "overall 61.2 61.2 1" in text
    assert "SCADA opc_ua ok 5" in text


def test_every_page_has_the_foot():
    many = tuple(f"series-{i:02d}" for i in range(50))
    pages = pages_of(report_pdf.render(content(names=many)))
    assert len(pages) > 1
    for number, page in enumerate(pages, start=1):
        assert f"Plant A, weekly {START} to {END}   Page {number}" in page
    assert all(name in "\n".join(pages) for name in many)


def test_the_same_content_gives_the_same_bytes():
    assert report_pdf.render(content()) == report_pdf.render(content())
    assert report_pdf.render(content()) != report_pdf.render(content(name="Another"))


def test_a_content_without_series_says_so():
    [page] = pages_of(report_pdf.render(empty_content()))
    assert "Nothing yet" in page and f"Window: {START} to {END}" in page
    assert report_pdf.NO_SERIES in page
    assert "Scores" not in page and "Worst series" not in page
    assert "The workspace has no source." in page


def test_a_filter_that_matches_no_source_does_not_say_the_workspace_has_none():
    by_asset = empty_content()
    by_asset["report"]["asset"] = "plant/"
    page = pages_of(report_pdf.render(by_asset))[0]
    assert "No source matches the filter." in page
    assert "The workspace has no source." not in page
    by_source = empty_content()
    by_source["report"]["source"] = {"id": "s-1", "name": "SCADA"}
    page = pages_of(report_pdf.render(by_source))[0]
    assert "No source matches the filter." in page
    assert "The workspace has no source." not in page


def test_an_empty_trend_and_a_single_day_are_drawn():
    none = content()
    for tile in none["overview"]["tiles"]:
        tile["trend"] = []
    assert "No day of this window has a score to draw." in "\n".join(pages_of(report_pdf.render(none)))
    one = content()
    one["overview"]["tiles"][0]["trend"] = one["overview"]["tiles"][0]["trend"][:1]
    assert "Overall score, mean per day" in "\n".join(pages_of(report_pdf.render(one)))


def test_characters_the_font_lacks_become_question_marks():
    assert report_pdf.printable("مضخة 😀") == "???? ?"
    assert report_pdf.printable("a\x00b\nc\td") == "a?b c d"
    assert report_pdf.printable("Größe <kW> & 5 µm") == "Größe <kW> & 5 µm"
    assert report_pdf.printable(None) == "" and report_pdf.printable(7) == "7"


def test_no_name_makes_the_rendering_fail_or_leave_the_page():
    long = "Q" * 120
    odd = content(
        name="تقرير الجودة 😀 \x00 " + "X" * 100,
        names=(long, "مضخة 😀", "a\x00b\nc", "<b>bold</b> & co"),
    )
    odd["workspace"] = "مصنع \x00"
    odd["report"]["asset"] = "<i>" + "/" * 190
    odd["overview"]["sources"][0]["name"] = "S" * 300
    text = "\n".join(pages_of(report_pdf.render(odd)))
    # Markup in a name is text, not markup.
    assert "<b>bold</b> & co" in text
    assert "???? ?" in text and "a?b c" in text
    # The long name is all there, broken over lines: no line holds it whole.
    assert text.count("Q") == 120
    assert max(len(run) for run in text.replace("\n", " ").split(" ") if set(run) == {"Q"}) < 60
    # The foot is one line: the name is cut there.
    foot = next(line for line in text.splitlines() if line.endswith("Page 1"))
    assert "..." in foot and report_pdf.pdfmetrics.stringWidth(foot, report_pdf.FONT, 7) <= 530


def test_content_with_missing_parts_still_renders():
    """An issue of a later content version, or one cut short, is drawn as far as it goes."""
    for broken in ({}, {"overview": {"series": {"scored": 2}}}, {"report": {"name": None}, "overview": {}}):
        assert report_pdf.render(broken).startswith(b"%PDF-")
    odd = content()
    odd["overview"]["tiles"][0]["mean"] = None
    odd["overview"]["tiles"][0]["trend"] = [
        {"day": "not a day", "mean": 5},
        {"day": "2026-12-08", "mean": None},
    ]
    odd["overview"]["window"] = {"start": "x", "end": None}
    odd["overview"]["findings"]["days"] = [{"day": None, "critical": None}]
    assert report_pdf.render(odd).startswith(b"%PDF-")


def test_ninety_days_of_findings_fit_the_chart():
    wide = content()
    wide["overview"]["window"] = {"days": 90, "start": "2026-09-15", "end": "2026-12-13"}
    days = [f"2026-{9 + (15 + i - 1) // 30:02d}-{(15 + i - 1) % 30 + 1:02d}" for i in range(90)]
    wide["overview"]["findings"]["days"] = [
        {"day": d, "critical": i % 2, "high": 1, "medium": 0, "low": i % 5} for i, d in enumerate(days)
    ]
    assert "New findings per day" in "\n".join(pages_of(report_pdf.render(wide)))
