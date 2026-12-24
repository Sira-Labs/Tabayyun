"""One synthetic series per rule of `suggestion_values.RULES` (spec 086), used by the unit
tests (the core run through the binding) and the database tests (a suite's runs): twelve hours
of minute values on which the rule's check raises three mild findings, the ones a person
marks as false positives, and for most checks a strong one that must stay."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
MINUTES = 720
MINUTE_NS = 60 * 10**9
WINDOW = {"start": HOUR0.isoformat(), "end": (HOUR0 + timedelta(minutes=MINUTES)).isoformat()}


def _noise(minute: int) -> float:
    """A value that never repeats twice in a row and has no outlier."""
    return 50 + ((minute * 37) % 11 - 5) * 0.1


def _inside(minute: int, runs: tuple[tuple[int, int], ...]) -> bool:
    return any(start <= minute < start + length for start, length in runs)


def _spikes(minute: int) -> float | None:
    return _noise(minute) + {50: 2.6, 120: 3.0, 190: 3.5, 300: 10.0}.get(minute, 0.0)


FLAT_RUNS = ((30, 62), (200, 70), (400, 80), (560, 120))


def _flat(minute: int) -> float | None:
    return 50.2 if _inside(minute, FLAT_RUNS) else _noise(minute)


GAPS = ((40, 8), (150, 10), (250, 12), (320, 30))
NAN_RUNS = ((40, 3), (150, 2), (250, 4))


def _nan(minute: int) -> float | None:
    return None if _inside(minute, NAN_RUNS) else _noise(minute)


@dataclass(frozen=True)
class Case:
    """The series of one rule and what the rule makes of it with the check's defaults."""

    check_id: str
    value: Callable[[int], float | None]
    # Minutes without a row at all.
    missing: tuple[tuple[int, int], ...] = ()
    # A finding is one of the three mild ones when its statistic is below this.
    mild_below: float = float("inf")
    # The statistics of the three mild findings, rounded to three decimals, in time order.
    mild: tuple[float, float, float] = (0.0, 0.0, 0.0)
    # The parameter's value with the defaults, and the suggestion from the three.
    current: Any = None
    suggested: Any = None
    # The effect: every finding of the check on the series, and how many the value silences.
    findings: int = 0
    silenced: int = 3

    def rows(self) -> list[tuple[int, float | None]]:
        """`(minute, value)` of every stored sample; a value of None is a null."""
        return [(m, self.value(m)) for m in range(MINUTES) if not _inside(m, self.missing)]

    def csv(self) -> bytes:
        """The series as an upload."""
        lines = ["ts,value"]
        for minute, value in self.rows():
            at = (HOUR0 + timedelta(minutes=minute)).isoformat()
            lines.append(f"{at},{'' if value is None else f'{value:.3f}'}")
        return ("\n".join(lines) + "\n").encode()


CASES = {
    case.check_id: case
    for case in (
        # Spikes of 4.9, 7.2 and 6.7 robust standard deviations, and one of 21.4.
        Case(
            "tby.spikes",
            _spikes,
            mild_below=10.0,
            mild=(4.946, 7.195, 6.745),
            current=4.0,
            suggested=7.56,
            findings=4,
        ),
        # Stuck for 62, 70 and 80 minutes, and once for two hours.
        Case(
            "tby.flatline",
            _flat,
            mild_below=100 * MINUTE_NS,
            mild=(62.0 * MINUTE_NS, 70.0 * MINUTE_NS, 80.0 * MINUTE_NS),
            current="auto",
            suggested="84m",
            findings=4,
        ),
        # Gaps of 9, 11 and 13 minutes between samples, and one of 31; the window's
        # completeness is below the minimum too, which is a finding the rule does not decide.
        Case(
            "tby.completeness",
            _noise,
            missing=GAPS,
            mild_below=20 * MINUTE_NS,
            mild=(9.0 * MINUTE_NS, 11.0 * MINUTE_NS, 13.0 * MINUTE_NS),
            current="5m",
            suggested="14m",
            findings=5,
        ),
        # Three runs of nulls, 9 of 720 samples: all raised or none.
        Case(
            "tby.value_type",
            _nan,
            mild=(0.013, 0.013, 0.013),
            current=0.01,
            suggested=0.0132,
            findings=3,
        ),
    )
}
