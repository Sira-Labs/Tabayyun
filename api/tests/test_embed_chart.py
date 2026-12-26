"""The page of an embedded chart (spec 088): SVG from points, findings and parameters, with
nothing in it that runs or loads (no database, no I/O)."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree

import pytest

from tabayyun.services import embed_chart as ec

HOUR = 3600 * 10**9
DAY = 24 * HOUR
T0 = 1_767_225_600 * 10**9  # 2026-01-01T00:00:00Z
HOSTILE = [
    "</svg><script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "a & b < c > d ' e \" f",
    "</title></style><script src=//evil.example/x.js></script>",
    "x\x00y\x1b[31m\u202e\u2028z",
    "javascript:alert(1)",
    "<a href='https://evil.example'>click</a>",
]


def plain(**changes: Any) -> ec.Chart:
    """A week with one point an hour: a sawtooth."""
    base = ec.Chart(
        name="Feeder 12 load",
        unit="kW",
        from_ns=T0,
        to_ns=T0 + 7 * DAY,
        ts=[T0 + i * HOUR for i in range(7 * 24)],
        values=[float(i % 24) for i in range(7 * 24)],
    )
    return replace(base, **changes)


def band_titles(root: ElementTree.Element) -> list[str]:
    """The check each drawn band names (the legend's swatch has none)."""
    return [title.text or "" for rect in root.findall("rect") for title in rect.findall("title")]


def svg_of(page: str) -> ElementTree.Element:
    """The page's one `<svg>`, parsed as XML: it is well formed whatever went in."""
    [found] = re.findall(r"<svg.*</svg>", page, flags=re.DOTALL)
    return ElementTree.fromstring(found)


def texts(root: ElementTree.Element) -> list[str]:
    return [el.text or "" for el in root.iter("text")]


TAGS = {
    "html", "head", "meta", "title", "style", "body", "svg", "rect", "text", "line", "polyline", "circle",
    "p",
}  # fmt: skip
ATTRIBUTES = {
    "lang", "charset", "name", "content", "viewbox", "role", "aria-label", "class", "width", "height", "x",
    "y", "x1", "x2", "y1", "y2", "cx", "cy", "r", "points", "text-anchor",
}  # fmt: skip


class Markup(HTMLParser):
    """What a browser's parser makes of a page: its elements, their attributes, and the text
    of its style sheet."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.attributes: list[tuple[str, str]] = []
        self.styles: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.attributes += [(name, value or "") for name, value in attrs]
        self._in_style = tag == "style"

    def handle_endtag(self, tag: str) -> None:
        self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self.styles.append(data)


def assert_inert(page: str) -> None:
    """Nothing that runs, loads or links, as an HTML parser reads the page: only the page's
    own elements and attributes (so no `script`, `a`, `img`, `href`, `src`, `style=` or
    `on…=`), no attribute value and no style rule that names a URL. What the workspace wrote
    may say anything, as text."""
    seen = Markup()
    seen.feed(page)
    seen.close()
    assert set(seen.tags) <= TAGS, set(seen.tags) - TAGS
    assert {name for name, _ in seen.attributes} <= ATTRIBUTES
    assert seen.tags.count("style") == 1 and seen.tags.count("title") <= 1 + seen.tags.count("rect")
    for name, value in seen.attributes:
        if name in ("aria-label", "content"):
            continue
        assert re.fullmatch(r"[A-Za-z0-9 .,_-]*", value), (name, value)
    style = "".join(seen.styles).lower()
    for needle in ("url(", "@import", "http", "//", "expression(", "<"):
        assert needle not in style, needle


def test_a_plain_series_is_one_line_with_both_axes():
    page = ec.page(plain())
    assert page.startswith("<!doctype html>") and page.count("<svg") == 1
    root = svg_of(page)
    [line] = root.findall("polyline")
    assert line.get("class") == "line" and len((line.get("points") or "").split()) == 7 * 24
    labels = texts(root)
    assert labels[0] == "Feeder 12 load (kW)"
    assert "UTC" in labels and "2026-01-01" in labels and "2026-01-07" in labels
    assert {"0", "10", "20"} <= set(labels)
    assert ec.NO_DATA not in page and "estimated" not in labels and "open finding" not in labels
    assert_inert(page)


def test_a_gap_is_left_open():
    values: list[float | None] = [float(i % 24) for i in range(7 * 24)]
    values[50] = None
    values[100] = float("nan")
    root = svg_of(ec.page(plain(values=values)))
    lines = root.findall("polyline")
    assert [len((line.get("points") or "").split()) for line in lines] == [50, 49, 67]
    assert not root.findall("circle")


def test_a_point_between_two_gaps_is_a_dot():
    values: list[float | None] = [1.0, None, 2.0, None, 3.0, 4.0]
    chart = plain(ts=[T0 + i * HOUR for i in range(6)], values=values)
    root = svg_of(ec.page(chart))
    assert len(root.findall("circle")) == 2 and len(root.findall("polyline")) == 1


def test_estimated_points_are_in_the_estimate_colour_and_named():
    chart = plain(estimated=[(T0 + 24 * HOUR, T0 + 36 * HOUR)])
    page = ec.page(chart)
    root = svg_of(page)
    kinds = [line.get("class") for line in root.findall("polyline")]
    assert kinds == ["line", "est", "line"]
    # The estimated stretch is joined to what is before and after it.
    counts = [len((line.get("points") or "").split()) for line in root.findall("polyline")]
    assert counts == [24, 13, 7 * 24 - 36 + 1]
    assert "estimated" in texts(root)
    assert ec.PALETTES["light"]["estimate"] in page and ".est{" in page


def test_findings_are_bands_only_when_asked_for():
    bands = [
        ec.Band(T0 + 2 * DAY, T0 + 3 * DAY, "tby.gap"),
        # Reaches out of the window on both sides: clamped to it.
        ec.Band(T0 - DAY, T0 + 9 * DAY, "tby.flatline"),
        # Outside the window: not drawn.
        ec.Band(T0 + 8 * DAY, T0 + 9 * DAY, "tby.spike"),
    ]
    root = svg_of(ec.page(plain(bands=bands)))
    drawn = [r for r in root.findall("rect") if r.get("class") == "band" and r.find("title") is not None]
    assert band_titles(root) == ["tby.gap", "tby.flatline"]
    left, right = ec.MARGIN_LEFT, ec.WIDTH - ec.MARGIN_RIGHT
    assert float(drawn[1].get("x") or 0) == left and float(drawn[1].get("width") or 0) == right - left
    assert "open finding" in texts(root)
    # Asked for and none there: the legend says what a band would be, and no band is drawn.
    none = svg_of(ec.page(plain(bands=[])))
    assert "open finding" in texts(none)
    assert not [r for r in none.findall("rect") if r.find("title") is not None]
    # Not asked for: neither.
    off = svg_of(ec.page(plain()))
    assert "open finding" not in texts(off) and len(off.findall("rect")) == 1


def test_no_data_says_so():
    for chart in (plain(ts=[], values=[]), plain(ts=[T0], values=[None])):
        page = ec.page(chart)
        root = svg_of(page)
        assert ec.NO_DATA in texts(root) and not root.findall("polyline")
        assert_inert(page)


def test_the_dark_theme_has_its_own_colours():
    light, dark = ec.page(plain()), ec.page(plain(theme="dark"))
    assert ec.PALETTES["dark"]["surface"] in dark and ec.PALETTES["dark"]["line"] in dark
    assert ec.PALETTES["light"]["surface"] not in dark
    assert svg_of(light).findall("polyline")[0].get("points") == svg_of(dark).findall("polyline")[0].get(
        "points"
    )


def test_without_a_title_the_unit_stays_on_the_axis():
    root = svg_of(ec.page(plain(title=False)))
    assert "Feeder 12 load (kW)" not in texts(root) and "kW" in texts(root)
    assert root.get("aria-label") == "Feeder 12 load (kW)"


@pytest.mark.parametrize("hostile", HOSTILE)
def test_a_hostile_name_unit_and_check_stay_text(hostile):
    chart = plain(name=hostile, unit=hostile, bands=[ec.Band(T0, T0 + DAY, hostile)])
    for page in (ec.page(chart), ec.page(plain(name=hostile, unit=hostile, title=False))):
        assert_inert(page)
        assert "<script" not in page and "<img" not in page and "<a " not in page
        root = svg_of(page)
        assert all(
            el.tag in {"svg", "rect", "text", "line", "polyline", "circle", "title"} for el in root.iter()
        )
        for ch in ("\x00", "\x1b", "\u202e", "\u2028"):
            assert ch not in page
    # The text is there, as text: what the browser shows is what the workspace wrote.
    shown = (svg_of(ec.page(chart)).get("aria-label") or "").replace(" ", "")
    assert shown.startswith("".join(ch for ch in hostile[:10] if ch.isprintable()).replace(" ", "")[:5])


def test_long_texts_are_cut():
    root = svg_of(ec.page(plain(name="n" * 500, unit="u" * 500, bands=[ec.Band(T0, T0 + DAY, "c" * 500)])))
    title = texts(root)[0]
    assert len(title) <= ec.NAME_MAX + ec.UNIT_MAX + 3 and "…" in title
    [check] = band_titles(root)
    assert len(check) == ec.CHECK_MAX


def test_at_most_two_hundred_bands_are_drawn():
    bands = [ec.Band(T0 + i * HOUR // 4, T0 + (i + 1) * HOUR // 4, "tby.gap") for i in range(500)]
    root = svg_of(ec.page(plain(bands=bands)))
    assert len([r for r in root.findall("rect") if r.find("title") is not None]) == ec.BANDS_MAX


@pytest.mark.parametrize(
    "values",
    [[5.0] * 10, [0.0] * 10, [-3.5, 7.25], [1e-9, 2e-9], [1e12, 3e12], [float("inf"), 1.0], [1e308, -1e308]],
)
def test_any_values_give_a_well_formed_chart(values):
    chart = plain(ts=[T0 + i * HOUR for i in range(len(values))], values=values)
    page = ec.page(chart)
    assert "nan" not in page.lower() and "inf" not in page.lower().replace("font", "")
    svg_of(page)


@pytest.mark.parametrize(
    ("span", "step"),
    [(HOUR, 900), (DAY, 3 * 3600), (7 * DAY, 86_400), (90 * DAY, 14 * 86_400), (366 * DAY, 90 * 86_400)],
)
def test_the_time_axis_has_at_most_nine_ticks(span, step):
    ticks, chosen = ec.time_ticks(T0, T0 + span)
    assert chosen == step and 2 <= len(ticks) <= ec.TICKS_MAX + 1
    assert all(T0 <= t <= T0 + span and t % (step * 10**9) == 0 for t in ticks)


def test_value_ticks_are_round():
    assert ec.nice_ticks(0.0, 23.0) == [0.0, 10.0, 20.0, 30.0]
    assert ec.nice_ticks(5.0, 5.0)[0] < 5.0 < ec.nice_ticks(5.0, 5.0)[-1]
    assert ec.nice_ticks(-1.2, 1.1) == [-2.0, -1.0, 0.0, 1.0, 2.0]


def test_the_refusal_page_is_fixed_and_says_nothing():
    page = ec.refusal_page()
    assert page == ec.refusal_page() and ec.NOT_AVAILABLE in page
    assert "<svg" not in page
    assert_inert(page)


@pytest.mark.parametrize("value", [1.7e308, -1.7e308, 5e-324, -5e-324])
def test_value_ticks_of_a_constant_at_the_edge_of_floats_are_finite(value):
    ticks = ec.nice_ticks(value, value)
    assert len(ticks) >= 2 and all(math.isfinite(t) for t in ticks)


def test_a_span_of_a_few_subnormal_steps_draws_a_chart():
    ticks = ec.nice_ticks(5e-324, 1.5e-323)
    assert ticks and all(math.isfinite(t) for t in ticks)
    chart = ec.Chart(
        name="n", unit=None, from_ns=T0, to_ns=T0 + HOUR, ts=[T0, T0 + 60 * 10**9], values=[5e-324, 1.5e-323]
    )
    drawn = ec.svg(chart)
    assert "inf" not in drawn and "nan" not in drawn
