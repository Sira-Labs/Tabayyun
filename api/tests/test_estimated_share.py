"""Local months and monthly estimated counts of a meter's interval series (spec 058)."""

from __future__ import annotations

from datetime import UTC, datetime

import pyarrow as pa

from tabayyun.services import estimated_share as es


def ns(value: datetime) -> int:
    """Nanoseconds since the epoch of an aware datetime."""
    return int(value.timestamp()) * 1_000_000_000


def utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)  # type: ignore[arg-type]


def test_month_bounds_follow_dst() -> None:
    """Berlin months start at local midnight: 23:00Z in winter, 22:00Z in summer; a March
    with the spring-forward day is 743 hours long, an October with the fall-back day 745."""
    months = es.month_bounds(2026, "Europe/Berlin")
    assert [m.month for m in months] == [f"2026-{m:02d}" for m in range(1, 13)]
    by = {m.month: m for m in months}
    assert by["2026-03"].start_ns == ns(utc(2026, 2, 28, 23))
    assert by["2026-03"].end_ns == ns(utc(2026, 3, 31, 22))
    assert by["2026-10"].start_ns == ns(utc(2026, 9, 30, 22))
    assert by["2026-10"].end_ns == ns(utc(2026, 10, 31, 23))
    assert all(months[i].end_ns == months[i + 1].start_ns for i in range(11))
    hour = 3600 * 10**9
    assert (by["2026-03"].end_ns - by["2026-03"].start_ns) // hour == 31 * 24 - 1
    assert (by["2026-10"].end_ns - by["2026-10"].start_ns) // hour == 31 * 24 + 1
    january = by["2026-01"]
    assert es.year_window(2026, "Europe/Berlin") == (january.start_ns, by["2026-12"].end_ns)


def test_month_bounds_of_a_zone_whose_midnight_is_skipped() -> None:
    """Africa/Cairo jumps 24 April 2026 00:00 → 01:00: the month still runs from the first
    instant of 1 April (22:00Z on 31 March) to the first instant of 1 May (21:00Z on 30 April),
    719 hours, one hour short of 30 days."""
    months = es.month_bounds(2026, "Africa/Cairo")
    by = {m.month: m for m in months}
    assert by["2026-04"].start_ns == ns(utc(2026, 3, 31, 22))
    assert by["2026-04"].end_ns == ns(utc(2026, 4, 30, 21))
    assert by["2026-05"].start_ns == by["2026-04"].end_ns
    assert (by["2026-04"].end_ns - by["2026-04"].start_ns) // (3600 * 10**9) == 30 * 24 - 1
    assert [m.month for m in months if m.start_ns == ns(utc(2026, 4, 23, 22))] == []


def test_year_window_spans_the_local_new_year() -> None:
    """In New York the local year begins at 05:00Z on 1 January (EST, UTC-5)."""
    assert es.year_window(2026, "America/New_York") == (
        ns(utc(2026, 1, 1, 5)),
        ns(utc(2027, 1, 1, 5)),
    )
    assert es.year_window(2026, "UTC") == (ns(utc(2026, 1, 1)), ns(utc(2027, 1, 1)))


def test_monthly_counts_count_estimated_samples() -> None:
    """Only months with rows are listed; `estimated` is quality code 3; `share` is the fraction."""
    months = es.month_bounds(2026, "UTC")
    ts = [
        ns(utc(2026, 1, 31, 23, 45)),
        ns(utc(2026, 2, 1, 0, 0)),
        ns(utc(2026, 2, 1, 0, 15)),
        ns(utc(2026, 12, 31, 23, 45)),
    ]
    quality = [3, 0, 3, 2]
    batch = pa.record_batch({"ts": pa.array(ts, pa.int64()), "quality": pa.array(quality, pa.uint8())})
    counts = es.monthly_counts(batch, months)
    assert [(c.month, c.intervals, c.estimated) for c in counts] == [
        ("2026-01", 1, 1),
        ("2026-02", 2, 1),
        ("2026-12", 1, 0),
    ]
    assert counts[0].share == 1.0 and counts[1].share == 0.5 and counts[2].share == 0.0
    assert es.monthly_counts(None, months) == []
    empty = pa.record_batch({"ts": pa.array([], pa.int64()), "quality": pa.array([], pa.uint8())})
    assert es.monthly_counts(empty, months) == []
