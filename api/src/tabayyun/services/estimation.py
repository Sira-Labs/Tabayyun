"""Estimation presets: the published order of substitution methods per standard (spec 057).

A preset is a template for a correction, as a suite's rule preset (spec 056) is one for a
suite: it names the imputing operations of the core (spec 034, spec 057) in the order they
are tried over a correction's window, with the parameters and the regulatory substitution
code of each piece of estimated data. The API expands a preset into one `impute.precedence`
operation; the stored correction keeps the expanded steps and no link to the table.

The values and codes are the ones the research gives (`docs/research/02-energy-domain-quality.md`,
"Estimation methods"): AEMO Metrology Procedure Part B's numbered substitution types and
UBP's estimation guideline. Elexon/MHHS's order starts with methods Tabayyun does not have
yet (copy from the check meter, register-advance apportionment, profile-class defaults), so
it has no preset here; `TASKS.md` keeps the follow-up.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

HOUR_NS = 3600 * 10**9


@dataclass(frozen=True)
class Step:
    """One method of a preset: the core's method, its parameters, its code and citation."""

    method: str
    params: dict[str, Any]
    code: str
    source: str


@dataclass(frozen=True)
class Preset:
    """The order in which one standard's estimation methods are tried."""

    id: str
    name: str
    standard: str
    summary: str
    steps: tuple[Step, ...]


PRESETS: tuple[Preset, ...] = (
    Preset(
        id="ubp",
        name="UBP",
        standard="NAESB UBP (Unbundled Metering) guideline, estimation",
        summary=(
            "Gaps of up to 2 hours linearly interpolated; what is left from the same weekday "
            "of the 52 weeks around it. Estimated data carries the code `estimated` (UBP "
            "numbers no substitution types)."
        ),
        steps=(
            Step(
                method="impute.linear",
                params={"max_gap_ns": 2 * HOUR_NS},
                code="estimated",
                source="UBP estimation guideline: gaps ≤ 2 h linearly interpolated",
            ),
            Step(
                method="impute.like_day",
                params={"days": 52, "same_weekday": True},
                code="estimated",
                source="UBP estimation guideline: longer gaps from same weekdays, up to a year of history",
            ),
        ),
    ),
    Preset(
        id="aemo",
        name="AEMO",
        standard="AEMO Metrology Procedure Part B §10.4 (substitution types)",
        summary=(
            "Type 17 linear interpolation up to 2 hours, 14 like-day, 15 average like-day, "
            "51 previous-year like day, 19 zero."
        ),
        steps=(
            Step(
                method="impute.linear",
                params={"max_gap_ns": 2 * HOUR_NS},
                code="17",
                source="AEMO Metrology Part B: substitution type 17, linear interpolation ≤ 2 h",
            ),
            Step(
                method="impute.like_day",
                params={"days": 4, "same_weekday": True},
                code="14",
                source="AEMO: substitution type 14, like-day (the same weekday, as the built-in equivalent)",
            ),
            Step(
                method="impute.like_day",
                params={"days": 4},
                code="15",
                source="AEMO: substitution type 15, average like-day",
            ),
            Step(
                method="impute.previous_year",
                params={"years": 1},
                code="51",
                source="AEMO: substitution type 51, previous-year like day",
            ),
            Step(
                method="impute.zero",
                params={},
                code="19",
                source="AEMO: substitution type 19, zero",
            ),
        ),
    ),
)


def preset(preset_id: str) -> Preset | None:
    """The preset with this id, or None."""
    return next((p for p in PRESETS if p.id == preset_id), None)


def known_ids() -> str:
    """The known preset ids, for a refusal's message."""
    return ", ".join(p.id for p in PRESETS)


def operation_steps(found: Preset) -> list[dict[str, Any]]:
    """The preset as the steps of an `impute.precedence` operation (spec 057)."""
    return [{"method": step.method, **step.params} for step in found.steps]


def to_dict(found: Preset) -> dict[str, Any]:
    """The preset as the API returns it; `*_ns` parameters as strings, as everywhere."""
    return {
        "id": found.id,
        "name": found.name,
        "standard": found.standard,
        "summary": found.summary,
        "steps": [
            {
                "method": step.method,
                "params": {
                    k: str(v) if k.endswith("_ns") and isinstance(v, int) and not isinstance(v, bool) else v
                    for k, v in step.params.items()
                },
                "code": step.code,
                "source": step.source,
            }
            for step in found.steps
        ],
    }


def step_codes(found: Preset) -> list[str]:
    """The codes of the preset's steps, in the preset's order.

    A correction stores them at proposal, beside its expanded steps: editing the table later
    then changes no stored correction's codes (spec 057)."""
    return [step.code for step in found.steps]


def codes_for(step_codes: Sequence[str], steps_out: Any) -> list[str]:
    """The codes of the steps that wrote samples, in precedence order, each once.

    `step_codes` are the codes of the operation's steps in order (stored with the correction;
    a preset's steps for a preview); `steps_out` is the core's `steps` list of a repair
    (`{"method", "filled"}` per step, in the same order). A step that filled nothing
    contributes no code."""
    codes: list[str] = []
    if not isinstance(steps_out, list):
        return codes
    for code, written in zip(step_codes, steps_out, strict=False):
        filled = written.get("filled", 0) if isinstance(written, dict) else 0
        if isinstance(filled, int) and filled > 0 and code not in codes:
            codes.append(code)
    return codes


def codes_used(found: Preset, steps_out: Any) -> list[str]:
    """The codes of the preset's steps that wrote samples (a preview, or a correction stored
    before its codes were kept at proposal)."""
    return codes_for([step.code for step in found.steps], steps_out)
