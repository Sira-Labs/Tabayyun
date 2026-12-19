"""VEE rule presets (spec 056): the published thresholds of UBP, AEMO, Elexon and MHHS as
suite templates.

A preset is a set of values of built-in check parameters, each with the publication and
section it comes from (the standards' tables in `docs/checks/catalogue.md`, spec 042). A suite
created with one starts with those values as its own overrides; nothing remembers the preset
afterwards, so a later change to this table touches no stored suite.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# The catalogue's check ids (spec 042, 056).
RECONCILE = "energy.metering.register_reconciliation"
PLAUSIBILITY = "energy.metering.usage_plausibility"
REACTIVE = "energy.metering.reactive_without_active"
REDUNDANT = "tby.redundant_disagreement"


@dataclass(frozen=True)
class PresetValue:
    """One parameter of one check as a standard publishes it."""

    check: str
    param: str
    value: Any
    source: str


@dataclass(frozen=True)
class Preset:
    """A named standard's VEE thresholds, in the order the catalogue lists the checks."""

    id: str
    name: str
    standard: str
    summary: str
    values: tuple[PresetValue, ...]

    def params(self) -> dict[str, dict[str, Any]]:
        """The values by check id, in the order the preset lists them."""
        out: dict[str, dict[str, Any]] = {}
        for entry in self.values:
            out.setdefault(entry.check, {})[entry.param] = entry.value
        return out

    def listed(self) -> dict[str, Any]:
        """The preset as `GET /api/suites/presets` returns it: one entry per check it names,
        with its parameters and the citation of every parameter."""
        checks: dict[str, dict[str, Any]] = {}
        for entry in self.values:
            item = checks.setdefault(entry.check, {"id": entry.check, "params": {}, "sources": {}})
            item["params"][entry.param] = entry.value
            item["sources"][entry.param] = entry.source
        return {
            "id": self.id,
            "name": self.name,
            "standard": self.standard,
            "summary": self.summary,
            "checks": list(checks.values()),
        }


PRESETS: tuple[Preset, ...] = (
    Preset(
        id="ubp",
        name="UBP",
        standard="NAESB UBP (Unbundled Metering) §1.4–1.5",
        summary=(
            "The sum within 2 meter multipliers, daily usage within 25 % of the year before, "
            "reactive energy above 4 pulses while active energy is zero."
        ),
        values=(
            PresetValue(PLAUSIBILITY, "pct", 0.25, "UBP §1.5.1"),
            PresetValue(PLAUSIBILITY, "recent", "30d", "UBP §1.5.1"),
            PresetValue(RECONCILE, "multipliers", 2, "UBP §1.4.3"),
            PresetValue(REACTIVE, "reactive_pulses", 4, "UBP §1.4.5"),
        ),
    ),
    Preset(
        id="aemo",
        name="AEMO",
        standard="AEMO Metrology Procedure Part B §10.2–10.3",
        summary=(
            "Zero intervals against the meter's own history at the 0.99 quantile, and the check "
            "meter within 5 % of the main meter as the check measures it: 5 % of the pair's "
            "median magnitude."
        ),
        values=(
            PresetValue(PLAUSIBILITY, "zeros_quantile", 0.99, "AEMO §10.2(c)"),
            PresetValue(
                REDUNDANT,
                "tolerance_pct",
                5.0,  # a percentage: the core multiplies by the members' median magnitude / 100
                "AEMO §10.3 (check meter 5 %; applied to the pair's median magnitude)",
            ),
        ),
    ),
    Preset(
        id="elexon-weekly",
        name="Elexon weekly",
        standard="Elexon BSCP502 App. 4.1.5 (mini-MAR, weekly)",
        summary="The weekly register reconciliation within 0.7 % of the register's advance.",
        values=(
            PresetValue(RECONCILE, "pct", 0.007, "BSCP502 App. 4.1.5 (weekly)"),
            PresetValue(RECONCILE, "period", "7d", "BSCP502 App. 4.1.5 (weekly)"),
            PresetValue(RECONCILE, "multipliers", 0, "BSCP502 App. 4.1.5 (percentage rule alone)"),
        ),
    ),
    Preset(
        id="elexon-daily",
        name="Elexon daily",
        standard="Elexon BSCP502 App. 4.1.5 (mini-MAR, daily)",
        summary="The daily register reconciliation within 5 % of the register's advance.",
        values=(
            PresetValue(RECONCILE, "pct", 0.05, "BSCP502 App. 4.1.5 (daily)"),
            PresetValue(RECONCILE, "period", "1d", "BSCP502 App. 4.1.5 (daily)"),
            PresetValue(RECONCILE, "multipliers", 0, "BSCP502 App. 4.1.5 (percentage rule alone)"),
        ),
    ),
    Preset(
        id="mhhs",
        name="MHHS",
        standard="MHHS METH002 §2.16 (Meter Advance Reconciliation)",
        summary="The site-read Meter Advance Reconciliation within 0.1 % of the register's advance.",
        values=(
            PresetValue(RECONCILE, "pct", 0.001, "MHHS METH002 §2.16"),
            PresetValue(RECONCILE, "multipliers", 0, "MHHS METH002 §2.16 (percentage rule alone)"),
        ),
    ),
)

BY_ID: dict[str, Preset] = {preset.id: preset for preset in PRESETS}


def get(preset_id: str) -> Preset | None:
    """The preset of this id, or None."""
    return BY_ID.get(preset_id)


def known_ids() -> list[str]:
    """The ids of the presets, in their order."""
    return [preset.id for preset in PRESETS]


def listed() -> list[dict[str, Any]]:
    """Every preset in the shape of `GET /api/suites/presets`."""
    return [preset.listed() for preset in PRESETS]
