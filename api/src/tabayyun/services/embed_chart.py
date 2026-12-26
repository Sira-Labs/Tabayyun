"""The page of an embedded chart (spec 088, ADR-0035): a pure function from points, findings
and parameters to one self-contained HTML page with the chart as inline SVG.

No I/O and no dependency. The page has no script, no image, no font, no link and no URL:
its style is inline and its response forbids everything else. Every text that comes from the
workspace (the series' name and unit, the names of checks) goes through `_text`, which drops
control characters and escapes for HTML; numbers are formatted here and never taken as text.
"""

from __future__ import annotations

import html
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

Theme = Literal["light", "dark"]

WIDTH, HEIGHT = 800, 360
MARGIN_LEFT, MARGIN_RIGHT, MARGIN_BOTTOM = 64, 16, 44
TOP_WITH_TITLE, TOP_PLAIN = 40, 16
# The legend's row, below the time axis.
LEGEND_Y = HEIGHT - 8
NAME_MAX, UNIT_MAX, CHECK_MAX = 80, 24, 60
BANDS_MAX = 200
NS = 10**9
NOT_AVAILABLE = "This chart is not available."
NO_DATA = "No data in this window"

# surface, text, secondary text, grid, axis, line, estimate, finding band.
PALETTES: dict[Theme, dict[str, str]] = {
    "light": {
        "surface": "#ffffff",
        "text": "#191919",
        "muted": "#666666",
        "grid": "#e8e8e8",
        "axis": "#c2c2c2",
        "line": "#257de0",
        "estimate": "#f47230",
        "finding": "#fbb315",
    },
    "dark": {
        "surface": "#191919",
        "text": "#efefef",
        "muted": "#9c9c9c",
        "grid": "#2c2c2c",
        "axis": "#474747",
        "line": "#338ced",
        "estimate": "#e76624",
        "finding": "#fbb315",
    },
}

# Steps of the time axis, in seconds: the first that gives at most eight ticks is taken.
TIME_STEPS = (
    60,
    300,
    900,
    1800,
    3600,
    3 * 3600,
    6 * 3600,
    12 * 3600,
    86_400,
    2 * 86_400,
    7 * 86_400,
    14 * 86_400,
    30 * 86_400,
    90 * 86_400,
    180 * 86_400,
)
TICKS_MAX = 8
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Band:
    """The window of one finding, `[start_ns, end_ns)`, and the name of its check."""

    start_ns: int
    end_ns: int
    check: str


@dataclass(frozen=True)
class Chart:
    """What one frame shows. `ts` and `values` are the downsampled points in time order, a
    value None where the line breaks; `estimated` are the `[start_ns, end_ns)` runs of
    estimated points; `bands` is None when findings were not asked for."""

    name: str
    unit: str | None
    from_ns: int
    to_ns: int
    ts: Sequence[int]
    values: Sequence[float | None]
    estimated: Sequence[tuple[int, int]] = ()
    bands: Sequence[Band] | None = None
    title: bool = True
    theme: Theme = "light"


def _text(value: str, limit: int) -> str:
    """`value` as text of the page: control characters become spaces, the rest is cut to
    `limit` characters and escaped, quotes included."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "…"
    return html.escape(cleaned, quote=True)


def _n(value: float) -> str:
    """A coordinate: one decimal, no exponent."""
    return f"{value:.1f}"


def _number(value: float) -> str:
    """A value of the axis: six significant digits at most, no trailing zeros."""
    if value == 0:
        return "0"
    text = f"{value:.6g}"
    return text.replace("e+0", "e").replace("e+", "e").replace("e-0", "e-")


def nice_ticks(low: float, high: float, wanted: int = 5) -> list[float]:
    """Round values that cover `[low, high]`: steps of 1, 2 or 5 times a power of ten."""
    if not (math.isfinite(low) and math.isfinite(high)):
        return [0.0, 1.0]
    if high <= low:
        pad = abs(low) * 0.1 or 1.0
        # Clamped: a tenth more than a value near the largest float is none.
        limit = sys.float_info.max
        low, high = max(-limit, low - pad), min(limit, high + pad)
    # Halved before the difference: the span of two finite floats can be none.
    raw = (high / 2 - low / 2) / max(1, wanted - 1) * 2
    if not math.isfinite(raw) or raw <= 0:
        return [low, high]
    power = 10.0 ** math.floor(math.log10(raw))
    if power == 0.0:
        # A span of a few subnormal steps: its power of ten is none, and neither is a step.
        return [low, high]
    step = next((m * power for m in (1.0, 2.0, 5.0, 10.0) if m * power >= raw), 10.0 * power)
    first = math.floor(low / step)
    last = math.ceil(high / step)
    if not (math.isfinite(first * step) and math.isfinite(last * step)) or last - first > 50:
        return [low, high]
    return [i * step for i in range(first, last + 1)]


def time_ticks(from_ns: int, to_ns: int) -> tuple[list[int], int]:
    """The instants of the time axis in ns, aligned to the step in UTC, and the step in
    seconds."""
    span = max(1, (to_ns - from_ns) // NS)
    step = next((s for s in TIME_STEPS if span / s <= TICKS_MAX), None)
    if step is None:
        step = math.ceil(span / TICKS_MAX / 86_400) * 86_400
    step_ns = step * NS
    first = -(-from_ns // step_ns) * step_ns
    return list(range(first, to_ns + 1, step_ns)), step


def _time_label(ns: int, step: int) -> str:
    """A tick of the time axis, in UTC: the day for steps of days, else day and minute."""
    try:
        at = EPOCH + timedelta(seconds=ns // NS)
    except OverflowError:
        return ""
    return at.strftime("%Y-%m-%d") if step >= 86_400 else at.strftime("%m-%d %H:%M")


def _is_estimated(ts: int, runs: Sequence[tuple[int, int]]) -> bool:
    return any(start <= ts < end for start, end in runs)


def _segments(chart: Chart) -> list[tuple[bool, list[tuple[int, float]]]]:
    """The line as runs of points of one kind (estimated or not), broken where a value is
    missing. Where the kind changes inside an unbroken stretch, the new run starts at the
    last point of the one before, so the line stays joined."""
    runs: list[tuple[bool, list[tuple[int, float]]]] = []
    previous: tuple[int, float] | None = None
    for ts, value in zip(chart.ts, chart.values, strict=True):
        if value is None or not math.isfinite(value):
            previous = None
            continue
        kind = _is_estimated(ts, chart.estimated)
        if previous is None:
            runs.append((kind, [(ts, value)]))
        elif runs[-1][0] is kind:
            runs[-1][1].append((ts, value))
        else:
            runs.append((kind, [previous, (ts, value)]))
        previous = (ts, value)
    return runs


def svg(chart: Chart) -> str:
    """The chart as one `<svg>` element."""
    top = TOP_WITH_TITLE if chart.title else TOP_PLAIN
    left, right, bottom = MARGIN_LEFT, WIDTH - MARGIN_RIGHT, HEIGHT - MARGIN_BOTTOM
    span = max(1, chart.to_ns - chart.from_ns)
    name = _text(chart.name, NAME_MAX)
    unit = _text(chart.unit or "", UNIT_MAX)
    label = f"{name} ({unit})" if unit else name

    def x(ts: int) -> float:
        return left + (ts - chart.from_ns) / span * (right - left)

    segments = _segments(chart)
    points = [value for _, run in segments for _, value in run]
    ticks = nice_ticks(min(points), max(points)) if points else []
    low, high = (ticks[0], ticks[-1]) if ticks else (0.0, 1.0)
    half = (high / 2 - low / 2) or 0.5

    def y(value: float) -> float:
        return bottom - (value / 2 - low / 2) / half * (bottom - top)

    out = [
        f'<svg viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{label}">',
        f'<rect class="bg" width="{WIDTH}" height="{HEIGHT}"/>',
    ]
    if chart.title:
        out.append(f'<text class="title" x="{left}" y="22">{label}</text>')
    for tick in ticks:
        at_y = _n(y(tick))
        out.append(f'<line class="grid" x1="{left}" x2="{right}" y1="{at_y}" y2="{at_y}"/>')
        out.append(
            f'<text class="tick" x="{left - 6}" y="{_n(y(tick) + 3.5)}" text-anchor="end">'
            f"{_number(tick)}</text>"
        )
    instants, step = time_ticks(chart.from_ns, chart.to_ns)
    for instant in instants:
        at_x = _n(x(instant))
        out.append(f'<line class="axis" x1="{at_x}" x2="{at_x}" y1="{bottom}" y2="{bottom + 4}"/>')
        # The last label ends at the plot's edge instead of running over it.
        anchor = "end" if x(instant) > right - 36 else "middle"
        out.append(
            f'<text class="tick" x="{at_x}" y="{bottom + 16}" text-anchor="{anchor}">'
            f"{_time_label(instant, step)}</text>"
        )
    out.append(f'<line class="axis" x1="{left}" x2="{right}" y1="{bottom}" y2="{bottom}"/>')
    out.append(f'<text class="tick" x="{right}" y="{LEGEND_Y}" text-anchor="end">UTC</text>')
    if unit and not chart.title:
        out.append(f'<text class="tick" x="{left}" y="11">{unit}</text>')

    bands = [] if chart.bands is None else list(chart.bands)[:BANDS_MAX]
    for band in bands:
        start, end = max(band.start_ns, chart.from_ns), min(band.end_ns, chart.to_ns)
        if end <= start:
            continue
        width = max(1.0, x(end) - x(start))
        out.append(
            f'<rect class="band" x="{_n(x(start))}" y="{top}" width="{_n(width)}" height="{bottom - top}">'
            f"<title>{_text(band.check, CHECK_MAX)}</title></rect>"
        )
    any_estimated = False
    for estimated, run in segments:
        any_estimated = any_estimated or estimated
        kind = "est" if estimated else "line"
        if len(run) == 1:
            ts, value = run[0]
            out.append(f'<circle class="{kind}-dot" cx="{_n(x(ts))}" cy="{_n(y(value))}" r="1.5"/>')
            continue
        path = " ".join(f"{_n(x(ts))},{_n(y(value))}" for ts, value in run)
        out.append(f'<polyline class="{kind}" points="{path}"/>')
    if not points:
        out.append(
            f'<text class="empty" x="{_n((left + right) / 2)}" y="{_n((top + bottom) / 2)}" '
            f'text-anchor="middle">{NO_DATA}</text>'
        )
    at = left
    if any_estimated:
        out.append(f'<line class="est" x1="{at}" x2="{at + 18}" y1="{LEGEND_Y - 4}" y2="{LEGEND_Y - 4}"/>')
        out.append(f'<text class="tick" x="{at + 24}" y="{LEGEND_Y}">estimated</text>')
        at += 100
    if chart.bands is not None:
        out.append(f'<rect class="band" x="{at}" y="{LEGEND_Y - 9}" width="18" height="10"/>')
        out.append(f'<text class="tick" x="{at + 24}" y="{LEGEND_Y}">open finding</text>')
    out.append("</svg>")
    return "".join(out)


def _style(theme: Theme) -> str:
    c = PALETTES[theme]
    return (
        f"html,body{{margin:0;height:100%;background:{c['surface']}}}"
        "svg{display:block;width:100%;height:100%;"
        "font-family:system-ui,-apple-system,'Segoe UI',sans-serif}"
        f".bg{{fill:{c['surface']}}}"
        f".title{{fill:{c['text']};font-size:14px;font-weight:600}}"
        f".tick{{fill:{c['muted']};font-size:11px;font-variant-numeric:tabular-nums}}"
        f".empty{{fill:{c['muted']};font-size:14px}}"
        f".grid{{stroke:{c['grid']};stroke-width:1}}"
        f".axis{{stroke:{c['axis']};stroke-width:1}}"
        f".line{{fill:none;stroke:{c['line']};stroke-width:2;stroke-linejoin:round;stroke-linecap:round}}"
        f".est{{fill:none;stroke:{c['estimate']};stroke-width:2;stroke-linejoin:round;stroke-dasharray:5 3}}"
        f".line-dot{{fill:{c['line']}}}"
        f".est-dot{{fill:{c['estimate']}}}"
        f".band{{fill:{c['finding']};fill-opacity:.22}}"
        "p{margin:0;padding:1rem;font:14px system-ui,-apple-system,'Segoe UI',sans-serif;"
        f"color:{c['muted']}}}"
    )


def _document(title: str, body: str, theme: Theme) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="robots" content="noindex">'
        f"<title>{title}</title><style>{_style(theme)}</style></head><body>{body}</body></html>"
    )


def page(chart: Chart) -> str:
    """The frame: the chart in a page of its own."""
    return _document(_text(chart.name, NAME_MAX), svg(chart), chart.theme)


def refusal_page() -> str:
    """The one page of every refusal: the same bytes whatever was wrong."""
    return _document("Not available", f"<p>{NOT_AVAILABLE}</p>", "light")
