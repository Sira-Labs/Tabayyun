"""The value of a threshold suggestion (spec 086): by how much one parameter of a check has
to be loosened so that the findings a person marked as false positives would not have been
raised, and what that loosening costs.

`RULES` names, per supported check, the one parameter that is loosened and the key of a
finding's evidence that holds what the parameter was compared with. `suggest` does the
arithmetic. Everything here is pure: no database and no core; the job
(`suggestions.refresh`) reads the findings and writes the result.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Literal

Direction = Literal["raise", "lower"]
# How the parameter is stored in a suite: a number, a whole number, or a duration as text
# (`90s`, `15m`, `2h`), which the statistic gives in nanoseconds.
ParamKind = Literal["number", "integer", "duration"]

SIGNIFICANT_DIGITS = 3
I64 = 2**63
NS = {"ns": 1, "us": 10**3, "µs": 10**3, "ms": 10**6, "s": 10**9, "m": 60 * 10**9, "min": 60 * 10**9}
NS |= {"h": 3600 * 10**9, "d": 86400 * 10**9}
# The units a duration is written in, largest first; the largest that divides it is used.
WRITTEN_UNITS = ("d", "h", "m", "s", "ms")
# A duration of ten minutes or more is rounded to whole minutes, a shorter one to whole
# seconds, one below ten seconds to milliseconds.
DURATION_STEPS = ((600 * 10**9, NS["m"]), (10 * 10**9, NS["s"]), (0, NS["ms"]))
# As the core's `parse_duration` reads it: digits and dots, then the unit.
DURATION = re.compile(r"^([0-9.]+)\s*(ns|us|µs|ms|s|min|m|h|d)$")


@dataclass(frozen=True)
class Rule:
    """How one check is loosened: one per supported check.

    `compared_with`, `kind`, `inclusive`, `ceiling` and `floor` were added to the spec's fields during
    the implementation (see the spec's notes): a check's findings come in more than one form,
    and a parameter is not always a plain number.
    """

    check_id: str
    # The parameter that is loosened.
    param: str
    # The key of a finding's evidence that holds what was measured.
    statistic: str
    # Which way loosens.
    direction: Direction
    # Relative step beyond the strongest false positive.
    margin: float
    # The most the parameter may move, as a factor of its current value.
    limit: float
    # The key of the evidence that holds the threshold the statistic was compared with in that
    # run, in the statistic's unit. A finding without it is of another form of the check (a
    # frozen series, a completeness share) that this parameter does not decide, and is not
    # used. It is also the current value where the stored one is no number (`auto`), and for
    # a `floor` parameter where it is the looser of the two.
    compared_with: str
    kind: ParamKind = "number"
    # Whether a statistic equal to the parameter still raises the finding (`>=` in the check).
    inclusive: bool = False
    # A bound of the parameter itself (a share cannot be above 1), whatever `limit` allows.
    ceiling: float | None = None
    # The parameter is a floor under another threshold (`min_gap` under `gap_factor`
    # intervals): what a run compares with can be above the stored value, and is in the
    # evidence under `compared_with`.
    floor: bool = False


RULES: dict[str, Rule] = {
    rule.check_id: rule
    for rule in (
        # A spike is a sample more than `t` robust standard deviations from the local median;
        # a finding is a cluster of spikes and `peak_z` its largest. Above it, none of the
        # cluster's samples is a hit.
        Rule("tby.spikes", "t", "peak_z", "raise", margin=0.05, limit=2.0, compared_with="t"),
        # A stuck run is raised when it lasts at least `min_duration` (and `min_run` samples).
        Rule(
            "tby.flatline",
            "min_duration",
            "run_duration_ns",
            "raise",
            margin=0.05,
            limit=4.0,
            compared_with="min_duration_ns",
            kind="duration",
            inclusive=True,
        ),
        # A gap is raised when it is longer than the larger of `min_gap` and `gap_factor`
        # intervals; `gap_threshold_ns` is that larger one.
        Rule(
            "tby.completeness",
            "min_gap",
            "gap_duration_ns",
            "raise",
            margin=0.05,
            limit=4.0,
            compared_with="gap_threshold_ns",
            kind="duration",
            floor=True,
        ),
        # Runs of NaN are raised when the window's share of NaN is above `max_nan`.
        Rule(
            "tby.value_type",
            "max_nan",
            "nan_ratio",
            "raise",
            margin=0.05,
            limit=5.0,
            compared_with="max_nan",
            ceiling=1.0,
        ),
    )
}


@dataclass(frozen=True)
class Suggested:
    """A suggested value: as the suite stores it, as a number in the statistic's unit, and
    what it would do to the series' recent findings of the check."""

    value: Any
    number: float
    # `{"findings", "silenced", "silenced_confirmed", "capped"}`
    effect: dict[str, Any]


def _number(value: object) -> float | None:
    """A finite number, or None; a boolean is no number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def statistic(rule: Rule, evidence: Mapping[str, Any] | None) -> float | None:
    """What the finding measured, or None when its evidence is not of the form the rule's
    parameter decides (it lacks the statistic or the threshold it was compared with)."""
    if not evidence or _number(evidence.get(rule.compared_with)) is None:
        return None
    return _number(evidence.get(rule.statistic))


def compared(rule: Rule, evidence: Mapping[str, Any] | None) -> float | None:
    """The threshold the finding's statistic was compared with in its run, or None."""
    return None if statistic(rule, evidence) is None else _number((evidence or {}).get(rule.compared_with))


def parse_duration(text: str) -> int | None:
    """Nanoseconds of a duration as the core reads it (`250ms`, `90s`, `15m`, `2h`, `1d`),
    or None for anything else (`auto` included)."""
    match = DURATION.match(text.strip())
    if match is None:
        return None
    try:
        amount = float(match.group(1))
    except ValueError:
        return None
    ns = amount * NS[match.group(2)]
    return round(ns) if math.isfinite(ns) and ns < I64 else None


def format_duration(ns: int) -> str:
    """A whole number of the largest unit that divides `ns` (`95m`, `2h`, `1500ms`)."""
    unit = next((u for u in WRITTEN_UNITS if ns % NS[u] == 0), "ns")
    return f"{ns // NS[unit]}{unit}"


def number_of(rule: Rule, stored: object) -> float | None:
    """The stored value of the rule's parameter as a number in the statistic's unit, or None
    when it is none (`auto`, null, text that is no duration)."""
    if rule.kind == "duration":
        ns = parse_duration(stored) if isinstance(stored, str) else None
        return None if ns is None else float(ns)
    number = _number(stored)
    if rule.kind == "integer" and number is not None and not number.is_integer():
        return None
    return number


def current_number(rule: Rule, stored: object, effective: float | None) -> float | None:
    """The value the parameter has now, as a number: what `limit` is a factor of.

    It is the stored value where that is a number. `effective` (the threshold the newest
    false positive was compared with, from its evidence) stands in only where the stored
    value is not what is compared: it is no number (`auto`), or the rule's parameter is a
    floor under another threshold (`floor`) and `effective` is the looser of the two. A
    threshold a finding was once judged with never replaces a stored number otherwise: the
    suite may have been tightened since, and the bound is of the value shown as current."""
    own = number_of(rule, stored)
    if own is None or effective is None:
        return own if effective is None else effective
    if not rule.floor:
        return own
    return max(own, effective) if rule.direction == "raise" else min(own, effective)


def silences(rule: Rule, value: float, stat: float) -> bool:
    """Whether a finding that measured `stat` is not raised with the parameter at `value`."""
    if rule.direction == "raise":
        return stat < value if rule.inclusive else stat <= value
    return stat > value if rule.inclusive else stat >= value


def _stored(rule: Rule, number: float, *, loosen: bool) -> tuple[Any, float] | None:
    """`number` as the suite stores the parameter, rounded in the loosening direction (or
    against it, towards the current value), with the number that form stands for. None when
    there is no such form: not finite, not positive, beyond 64 bits."""
    if not math.isfinite(number) or number <= 0:
        return None
    up = (rule.direction == "raise") == loosen
    if rule.kind == "number":
        exact = Decimal(repr(number))
        digit = Decimal(1).scaleb(exact.adjusted() - (SIGNIFICANT_DIGITS - 1))
        rounded = float(exact.quantize(digit, rounding=ROUND_CEILING if up else ROUND_FLOOR))
        return (rounded, rounded) if math.isfinite(rounded) and rounded > 0 else None
    if number >= I64:
        return None
    if rule.kind == "integer":
        whole = math.ceil(number) if up else math.floor(number)
        return (whole, float(whole)) if 0 < whole < I64 else None
    step = next(step for least, step in DURATION_STEPS if number >= least)
    ns = (math.ceil(number / step) if up else math.floor(number / step)) * step
    return (format_duration(ns), float(ns)) if 0 < ns < I64 else None


def suggest(
    rule: Rule,
    current: float,
    false_positive_stats: Sequence[float | None],
    all_stats: Sequence[float | None],
    confirmed_stats: Sequence[float | None],
) -> Suggested | None:
    """The smallest loosening of the rule's parameter that would not have raised the false
    positives, and its effect.

    `current` is the parameter's value now, as a number in the statistic's unit. The three
    sequences hold the statistics of the series' findings of the check: those marked as false
    positives, all of them, and those a person confirmed with an approved correction (a part
    of all); None stands for a finding without a usable statistic, which is never silenced.

    The value is the strongest false positive moved by `margin` in the loosening direction
    and rounded that way (three significant digits, a whole number, or a duration of whole
    minutes or seconds). It is never more than `limit` times away from `current`, nor beyond
    the rule's `ceiling`: then it is that bound, rounded towards `current`, and
    `effect["capped"]` is true.

    Returns None when there is no sound value: no false positive has a statistic, `current`
    is not positive (a factor of it is no bound), the value would not be looser than
    `current`, it would silence none of the false positives, or it has no stored form.
    """
    marked = [s for s in false_positive_stats if s is not None and math.isfinite(s)]
    if not marked or not math.isfinite(current) or current <= 0 or rule.limit <= 1 or rule.margin <= 0:
        return None
    if rule.direction == "raise":
        strongest = max(marked)
        target = strongest + rule.margin * abs(strongest)
        bound = current * rule.limit
        if rule.ceiling is not None:
            bound = min(bound, rule.ceiling)
    else:
        strongest = min(marked)
        target = strongest - rule.margin * abs(strongest)
        bound = current / rule.limit

    def beyond(number: float) -> bool:
        return number > bound if rule.direction == "raise" else number < bound

    stored = _stored(rule, target, loosen=True)
    capped = stored is None or beyond(stored[1])
    if capped:
        # Also where the target itself has no stored form (too large): the bound has.
        stored = _stored(rule, bound, loosen=False)
    if stored is None:
        return None
    value, number = stored
    looser = number > current if rule.direction == "raise" else number < current
    if not looser or not any(silences(rule, number, s) for s in marked):
        return None

    def silenced(stats: Sequence[float | None]) -> int:
        return sum(1 for s in stats if s is not None and math.isfinite(s) and silences(rule, number, s))

    effect = {
        "findings": len(all_stats),
        "silenced": silenced(all_stats),
        "silenced_confirmed": silenced(confirmed_stats),
        "capped": capped,
    }
    return Suggested(value=value, number=number, effect=effect)
