"""A report issue as PDF (spec 048, ADR-0026): drawn with ReportLab from the issue's stored
content alone. No I/O; the same content gives the same bytes.

Text is set in Bitstream Vera, which ReportLab ships. A character the font does not have is
drawn as `?`, so no name can make the rendering fail; scripts that need shaping (Arabic) are
not attempted.
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any
from xml.sax.saxutils import escape

from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.charts.lineplots import LinePlot
from reportlab.graphics.shapes import Drawing, String
from reportlab.graphics.widgets.markers import makeMarker
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Flowable, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FONT = "Vera"
BOLD = "VeraBd"
MISSING = "?"
NO_VALUE = "-"
MARGIN = 18 * mm
PAGE_WIDTH, PAGE_HEIGHT = A4
TEXT_WIDTH = PAGE_WIDTH - 2 * MARGIN
CHART_HEIGHT = 46 * mm
NO_SERIES = "No series was scored in this window"
SEVERITIES = ("critical", "high", "medium", "low")
SEVERITY_COLOURS = {
    "critical": colors.HexColor("#b91c1c"),
    "high": colors.HexColor("#ea580c"),
    "medium": colors.HexColor("#d97706"),
    "low": colors.HexColor("#64748b"),
}
INK = colors.HexColor("#0f172a")
MUTED = colors.HexColor("#475569")
RULE = colors.HexColor("#cbd5e1")
SHADE = colors.HexColor("#f1f5f9")
LINE = colors.HexColor("#0369a1")
# Day labels under a chart: about this many, so 90 days stay readable.
DAY_LABELS = 7

_glyphs: frozenset[int] | None = None


def _known_glyphs() -> frozenset[int]:
    """The code points both faces can draw; the fonts are registered on first use."""
    global _glyphs
    if _glyphs is None:
        faces = []
        for name, file in ((FONT, "Vera.ttf"), (BOLD, "VeraBd.ttf")):
            font = TTFont(name, file)
            pdfmetrics.registerFont(font)
            faces.append(frozenset(font.face.charToGlyph))
        _glyphs = faces[0] & faces[1]
    return _glyphs


def printable(value: Any) -> str:
    """`value` as text the font can draw: white space becomes a blank, and a character the
    font lacks (another script, an emoji, a control character) becomes `?`."""
    known = _known_glyphs()
    text = "" if value is None else str(value)
    return "".join(" " if c.isspace() else c if ord(c) in known else MISSING for c in text)


def _fit(text: str, font: str, size: float, width: float) -> str:
    """`text` cut to `width` points with three dots at the end when it is longer."""
    if pdfmetrics.stringWidth(text, font, size) <= width:
        return text
    while text and pdfmetrics.stringWidth(text + "...", font, size) > width:
        text = text[:-1]
    return text + "..."


def _number(value: Any) -> str:
    """A score with one decimal; `-` where there is none."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return NO_VALUE
    return f"{value:.1f}"


def _count(value: Any) -> str:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else NO_VALUE


def _styles() -> dict[str, ParagraphStyle]:
    _known_glyphs()
    base = ParagraphStyle("base", fontName=FONT, fontSize=9, leading=12, textColor=INK)
    return {
        "body": base,
        "small": ParagraphStyle("small", parent=base, fontSize=7.5, leading=9.5, textColor=MUTED),
        "cell": ParagraphStyle("cell", parent=base, fontSize=8, leading=10),
        "head": ParagraphStyle("head", parent=base, fontName=BOLD, fontSize=8, leading=10),
        "title": ParagraphStyle("title", parent=base, fontName=BOLD, fontSize=17, leading=21, spaceAfter=4),
        "section": ParagraphStyle(
            "section",
            parent=base,
            fontName=BOLD,
            fontSize=11.5,
            leading=15,
            spaceBefore=12,
            spaceAfter=5,
            # A heading stays with what it heads.
            keepWithNext=1,
        ),
    }


def _p(text: Any, style: ParagraphStyle) -> Paragraph:
    """A paragraph of plain text: made drawable, and its markup characters escaped. A word
    longer than the line is split, so a long name cannot leave the page."""
    return Paragraph(escape(printable(text)), style)


def _table(rows: Sequence[Sequence[Any]], widths: Sequence[float], *, numeric_from: int) -> Table:
    """A table with a shaded head that is repeated on every page; columns from
    `numeric_from` on are right-aligned."""
    table = Table(rows, colWidths=list(widths), repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), FONT),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("TEXTCOLOR", (0, 0), (-1, -1), INK),
                ("FONTNAME", (0, 0), (-1, 0), BOLD),
                ("BACKGROUND", (0, 0), (-1, 0), SHADE),
                ("LINEBELOW", (0, 0), (-1, -1), 0.4, RULE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (numeric_from, 0), (-1, -1), "RIGHT"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def _window(content: Mapping[str, Any]) -> tuple[str, str]:
    window = (content.get("overview") or {}).get("window") or {}
    return printable(window.get("start") or NO_VALUE), printable(window.get("end") or NO_VALUE)


def _filters(report: Mapping[str, Any]) -> str:
    parts = []
    if report.get("asset"):
        parts.append(f"asset path starts with {report['asset']}")
    source = report.get("source")
    if isinstance(source, Mapping):
        parts.append(f"source {source.get('name') or source.get('id')}")
    return "; ".join(parts) or "none"


def _head(content: Mapping[str, Any], styles: Mapping[str, ParagraphStyle]) -> list[Flowable]:
    report = content.get("report") or {}
    start, end = _window(content)
    generated = str(content.get("generated_at") or NO_VALUE).replace("T", " ").replace("Z", " UTC")
    lines = [
        f"Workspace: {content.get('workspace') or NO_VALUE}",
        f"Window: {start} to {end} ({report.get('days', NO_VALUE)} days, UTC)",
        f"Filters: {_filters(report)}",
        f"Generated: {generated}",
    ]
    return [
        _p(report.get("name") or "Quality report", styles["title"]),
        *(_p(x, styles["body"]) for x in lines),
    ]


def _day_offset(day: Any, start: date) -> int | None:
    try:
        return (date.fromisoformat(str(day)) - start).days
    except ValueError:
        return None


def _window_days(content: Mapping[str, Any]) -> tuple[date, int] | None:
    """The first day of the window and how many days it has; None when the content has no
    readable window."""
    window = (content.get("overview") or {}).get("window") or {}
    try:
        start, end = date.fromisoformat(str(window.get("start"))), date.fromisoformat(str(window.get("end")))
    except ValueError:
        return None
    return (start, (end - start).days + 1) if end >= start else None


def _day_label(start: date, n_days: int) -> Any:
    """Labels of the day axis: month and day at about `DAY_LABELS` places."""
    step = max(1, -(-n_days // DAY_LABELS))

    def label(offset: float) -> str:
        whole = round(offset)
        if abs(offset - whole) > 1e-6 or not 0 <= whole < n_days or whole % step:
            return ""
        return (start + timedelta(days=whole)).strftime("%m-%d")

    return label


def _trend_chart(trend: Sequence[Mapping[str, Any]], start: date, n_days: int) -> Drawing | None:
    """The overall mean per day as a line from 0 to 100; None without a point to draw."""
    points = sorted(
        (float(offset), float(p["mean"]))
        for p in trend
        if isinstance(p.get("mean"), int | float)
        and (offset := _day_offset(p.get("day"), start)) is not None
        and 0 <= offset < n_days
    )
    if not points:
        return None
    drawing = Drawing(TEXT_WIDTH, CHART_HEIGHT)
    plot = LinePlot()
    plot.x, plot.y = 28, 16
    plot.width, plot.height = TEXT_WIDTH - 40, CHART_HEIGHT - 26
    plot.data = [points]
    plot.lines[0].strokeColor = LINE
    plot.lines[0].strokeWidth = 1.2
    plot.xValueAxis.valueMin, plot.xValueAxis.valueMax = 0, max(n_days - 1, 1)
    plot.xValueAxis.valueStep = 1
    plot.xValueAxis.labelTextFormat = _day_label(start, n_days)
    plot.xValueAxis.visibleTicks = 0
    plot.yValueAxis.valueMin, plot.yValueAxis.valueMax, plot.yValueAxis.valueStep = 0, 100, 25
    plot.yValueAxis.visibleGrid = 1
    plot.yValueAxis.gridStrokeColor = RULE
    for axis in (plot.xValueAxis, plot.yValueAxis):
        axis.labels.fontName, axis.labels.fontSize, axis.labels.fillColor = FONT, 6.5, MUTED
        axis.strokeColor = RULE
    if len(points) == 1:
        # One day has no line: show the point.
        plot.lines[0].symbol = makeMarker("FilledCircle", size=4, fillColor=LINE, strokeColor=LINE)
    drawing.add(plot)
    return drawing


def _findings_chart(days: Sequence[Mapping[str, Any]]) -> Drawing | None:
    """New findings per day as stacked bars by severity; None when the window has none."""
    series = [[int(day.get(s) or 0) for day in days] for s in SEVERITIES]
    highest = max((sum(column) for column in zip(*series, strict=True)), default=0)
    if highest == 0:
        return None
    drawing = Drawing(TEXT_WIDTH, CHART_HEIGHT)
    chart = VerticalBarChart()
    chart.x, chart.y = 28, 16
    chart.width, chart.height = TEXT_WIDTH - 40, CHART_HEIGHT - 26
    chart.data = series
    chart.categoryAxis.style = "stacked"
    step = max(1, -(-len(days) // DAY_LABELS))
    chart.categoryAxis.categoryNames = [
        printable(str(day.get("day") or "")[5:]) if i % step == 0 else "" for i, day in enumerate(days)
    ]
    chart.categoryAxis.labels.fontName, chart.categoryAxis.labels.fontSize = FONT, 6.5
    chart.categoryAxis.labels.fillColor = MUTED
    chart.categoryAxis.strokeColor = RULE
    chart.categoryAxis.visibleTicks = 0
    chart.valueAxis.valueMin = 0
    chart.valueAxis.valueMax = max(highest, 4)
    chart.valueAxis.valueStep = max(1, -(-max(highest, 4) // 4))
    chart.valueAxis.labels.fontName, chart.valueAxis.labels.fontSize = FONT, 6.5
    chart.valueAxis.labels.fillColor = MUTED
    chart.valueAxis.labelTextFormat = "%d"
    chart.valueAxis.strokeColor = RULE
    chart.valueAxis.visibleGrid = 1
    chart.valueAxis.gridStrokeColor = RULE
    chart.barSpacing = 0
    chart.groupSpacing = 1 if len(days) > 31 else 3
    for index, severity in enumerate(SEVERITIES):
        chart.bars[index].fillColor = SEVERITY_COLOURS[severity]
        chart.bars[index].strokeColor = None
    drawing.add(chart)
    x = 28.0
    for severity in SEVERITIES:
        label = String(x, CHART_HEIGHT - 7, severity, fontName=FONT, fontSize=6.5)
        label.fillColor = SEVERITY_COLOURS[severity]
        drawing.add(label)
        x += pdfmetrics.stringWidth(severity, FONT, 6.5) + 10
    return drawing


def _scores(content: Mapping[str, Any], styles: Mapping[str, ParagraphStyle]) -> list[Flowable]:
    overview = content.get("overview") or {}
    tiles = [t for t in overview.get("tiles") or [] if isinstance(t, Mapping)]
    rows: list[list[Any]] = [["Metric", "Mean", "Lowest", "Series"]]
    for tile in tiles:
        rows.append(
            [
                printable(str(tile.get("metric") or "").capitalize()),
                _number(tile.get("mean")),
                _number(tile.get("min")),
                _count(tile.get("n_series")),
            ]
        )
    flow: list[Flowable] = [_p("Scores", styles["section"])]
    flow.append(_table(rows, [TEXT_WIDTH - 75 * mm, 25 * mm, 25 * mm, 25 * mm], numeric_from=1))
    window = _window_days(content)
    trend = tiles[0].get("trend") if tiles else None
    chart = _trend_chart(trend or [], *window) if window else None
    flow.append(Spacer(1, 6))
    if chart is None:
        flow.append(_p("No day of this window has a score to draw.", styles["small"]))
    else:
        flow.append(KeepTogether([_p("Overall score, mean per day", styles["small"]), chart]))
    return flow


def _findings(content: Mapping[str, Any], styles: Mapping[str, ParagraphStyle]) -> list[Flowable]:
    findings = (content.get("overview") or {}).get("findings") or {}
    unresolved = findings.get("open") or {}
    days = [d for d in findings.get("days") or [] if isinstance(d, Mapping)]
    new = {s: sum(int(day.get(s) or 0) for day in days) for s in SEVERITIES}
    rows: list[list[Any]] = [["Severity", "Unresolved now", "New in the window"]]
    rows += [[s.capitalize(), _count(unresolved.get(s, 0)), str(new[s])] for s in SEVERITIES]
    rows.append(["All", str(sum(int(unresolved.get(s) or 0) for s in SEVERITIES)), str(sum(new.values()))])
    flow: list[Flowable] = [_p("Findings", styles["section"])]
    flow.append(_table(rows, [TEXT_WIDTH - 80 * mm, 40 * mm, 40 * mm], numeric_from=1))
    flow.append(Spacer(1, 6))
    chart = _findings_chart(days)
    if chart is None:
        flow.append(_p("No finding was first stored in this window.", styles["small"]))
    else:
        flow.append(KeepTogether([_p("New findings per day", styles["small"]), chart]))
    return flow


def _worst(content: Mapping[str, Any], styles: Mapping[str, ParagraphStyle]) -> list[Flowable]:
    worst = (content.get("overview") or {}).get("worst") or {}
    items = [i for i in worst.get("items") or [] if isinstance(i, Mapping)]
    flow: list[Flowable] = [_p("Worst series", styles["section"])]
    if not items:
        return [*flow, _p("No series to list.", styles["small"])]
    total = worst.get("n")
    if isinstance(total, int) and total > len(items):
        flow.append(_p(f"The first {len(items)} of the {total} lowest series.", styles["small"]))
    rows: list[list[Any]] = [["Series", "Lowest metric", "Value", "Overall", "Open findings"]]
    for item in items:
        name = [_p(item.get("name") or item.get("series_id") or NO_VALUE, styles["cell"])]
        if item.get("asset_path"):
            name.append(_p(item["asset_path"], styles["small"]))
        rows.append(
            [
                name,
                printable(item.get("metric") or NO_VALUE),
                _number(item.get("value")),
                _number(item.get("overall")),
                _count(item.get("open_findings")),
            ]
        )
    widths = [TEXT_WIDTH - 98 * mm, 30 * mm, 20 * mm, 20 * mm, 28 * mm]
    return [*flow, _table(rows, widths, numeric_from=2)]


def _sources(content: Mapping[str, Any], styles: Mapping[str, ParagraphStyle]) -> list[Flowable]:
    sources = [s for s in (content.get("overview") or {}).get("sources") or [] if isinstance(s, Mapping)]
    flow: list[Flowable] = [_p("Sources", styles["section"])]
    if not sources:
        report = content.get("report") or {}
        narrowed = bool(report.get("asset")) or isinstance(report.get("source"), Mapping)
        said = "No source matches the filter." if narrowed else "The workspace has no source."
        return [*flow, _p(said, styles["small"])]
    rows: list[list[Any]] = [["Name", "Type", "Health", "Series"]]
    for source in sources:
        health = str(source.get("status") or "unknown")
        if source.get("enabled") is False:
            health += ", switched off"
        rows.append(
            [
                _p(source.get("name") or NO_VALUE, styles["cell"]),
                printable(source.get("type") or NO_VALUE),
                _p(health, styles["cell"]),
                _count(source.get("n_series")),
            ]
        )
    widths = [TEXT_WIDTH - 95 * mm, 30 * mm, 45 * mm, 20 * mm]
    return [*flow, _table(rows, widths, numeric_from=3)]


def _foot(content: Mapping[str, Any]) -> Any:
    """Draws the foot of a page: report name, window, page number."""
    name = printable((content.get("report") or {}).get("name") or "Quality report")
    start, end = _window(content)
    window = f"{start} to {end}"

    def draw(canvas: Canvas, _doc: Any) -> None:
        canvas.saveState()
        canvas.setStrokeColor(RULE)
        canvas.setLineWidth(0.4)
        canvas.line(MARGIN, 13 * mm, PAGE_WIDTH - MARGIN, 13 * mm)
        canvas.setFont(FONT, 7)
        canvas.setFillColor(MUTED)
        page = f"Page {canvas.getPageNumber()}"
        right = f"{window}   {page}"
        room = TEXT_WIDTH - pdfmetrics.stringWidth(right, FONT, 7) - 12
        canvas.drawString(MARGIN, 9 * mm, _fit(name, FONT, 7, room))
        canvas.drawRightString(PAGE_WIDTH - MARGIN, 9 * mm, right)
        canvas.restoreState()

    return draw


def render(content: Mapping[str, Any]) -> bytes:
    """The issue's `content` as an A4 PDF: head, scores with the trend of the overall mean,
    findings with the new ones per day, the worst series and the sources; every page has a
    foot with the report's name, the window and the page number.

    Pure and deterministic (ReportLab's invariant mode: no clock, no random id), so the mailed
    file and a later download are the same bytes. Never fails on a string: see `printable`.
    """
    styles = _styles()
    overview = content.get("overview") or {}
    scored = (overview.get("series") or {}).get("scored") or 0
    story: list[Flowable] = _head(content, styles)
    if scored:
        story += _scores(content, styles)
    else:
        story += [Spacer(1, 10), _p(f"{NO_SERIES}.", styles["body"])]
    story += _findings(content, styles)
    if scored:
        story += _worst(content, styles)
    story += _sources(content, styles)
    out = io.BytesIO()
    name = printable((content.get("report") or {}).get("name") or "Quality report")
    doc = SimpleDocTemplate(
        out,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=MARGIN,
        bottomMargin=MARGIN,
        title=name,
        author="Tabayyun",
        invariant=1,
    )
    foot = _foot(content)
    doc.build(story, onFirstPage=foot, onLaterPages=foot)
    return out.getvalue()
