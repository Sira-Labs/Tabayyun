# Spec 056 — VEE rule presets: UBP, AEMO, Elexon and MHHS thresholds as suite templates

Sprint 14, story S14-1. Depends on spec 027 (check suites and the thresholds view), spec 042
(the metering checks 25, 26 and 26b and the standards' parameter values), spec 047 (rules per
series; a preset is a template of plain checks, not a new notation). Packages: `api/`
(`services/presets.py`, `services/suites.py`, `routers/suites.py`, tests), `web/` (the suite
form), `docs/checks/catalogue.md`, `docs/`, `TASKS.md`.

## Goal

The thresholds that UBP, AEMO, Elexon and MHHS publish are parameter values of checks 23, 25,
26 and 26b (spec 042). A person who validates metering data for one of those regimes should
not have to find and type each value: when a suite is created for a dataset, a rule preset of
that standard is selected and the suite starts with the published values as its overrides. A
preset is a template, not a link: what it wrote is the suite's own checks from then on.

## User story

As a metering analyst (persona in `01-product-vision.md`) I create a suite for a meter dataset
and pick the standard my regulator publishes, so the checks run to the values I have to
defend, without setting six parameters by hand in four checks.

## Interface

### The presets

Each preset is a set of values of built-in check parameters, each with the publication and
section it comes from. The values are the ones the catalogue's tables give (spec 042).

| id | name | standard | check | parameters |
|---|---|---|---|---|
| `ubp` | UBP | NAESB UBP (Unbundled Metering) §1.4–1.5 | `energy.metering.usage_plausibility` | `pct` 0.25, `recent` `30d` (UBP §1.5.1) |
| | | | `energy.metering.register_reconciliation` | `multipliers` 2 (UBP §1.4.3) |
| | | | `energy.metering.reactive_without_active` | `reactive_pulses` 4 (UBP §1.4.5) |
| `aemo` | AEMO | AEMO Metrology Procedure Part B §10.2–10.3 | `energy.metering.usage_plausibility` | `zeros_quantile` 0.99 (§10.2(c)) |
| | | | `tby.redundant_disagreement` | `tolerance_pct` 5.0 (§10.3, check meter 5 %; a percentage as check 23 reads it) |
| `elexon-weekly` | Elexon weekly | Elexon BSCP502 App. 4.1.5 (mini-MAR, weekly) | `energy.metering.register_reconciliation` | `pct` 0.007, `period` `7d`, `multipliers` 0 |
| `elexon-daily` | Elexon daily | Elexon BSCP502 App. 4.1.5 (mini-MAR, daily) | `energy.metering.register_reconciliation` | `pct` 0.05, `period` `1d`, `multipliers` 0 |
| `mhhs` | MHHS | MHHS METH002 §2.16 (Meter Advance Reconciliation) | `energy.metering.register_reconciliation` | `pct` 0.001, `multipliers` 0 |

The rows of a preset are in the catalogue's order (the catalogue's registry order, which is
not the check numbers' order: `energy.metering.usage_plausibility` comes before
`energy.metering.register_reconciliation`).

- Elexon's two rules of App. 4.1.5 differ in the period and the percentage, so they are two
  presets: a suite's check 25 has one `period` for the suite (a per-series rule would need the
  same two values in every series' rules).
- `multipliers` 0 in the Elexon and MHHS presets: the tolerance is the larger of
  `multipliers × multiplier` and `pct × advance`, so a percentage rule alone must switch the
  multiplier term off. The catalogue's tables say the same beside the values.
- `recent` `30d` with `pct` 0.25 is the catalogue's reading of UBP §1.5.1 ("average daily
  usage within 25 % of the same period a year earlier", judged over the last 30 days).
- AEMO's check-meter rule is 5 % of the main meter; check 23 applies `tolerance_pct` to the
  members' median magnitude, which is not the same denominator. The preset's summary and the
  citation of the value say "median magnitude" and do not claim the main-meter denominator;
  the exact rule is a follow-up in `TASKS.md`. Check 23's `tolerance_pct` is a **percentage**
  (the core computes `pct / 100 ×` the median magnitude, spec 010): the AEMO value is `5.0`,
  not `0.05`. A test runs the preset's params through the core to pin that unit
  (`test_the_aemo_check_meter_tolerance_is_five_percent_of_the_median_magnitude`).
- A preset holds values only, not enabled switches and not severities; a check a preset does
  not name keeps its defaults and stays enabled like every other built-in check.

### `GET /api/suites/presets`

Any role that reads the workspace (as `GET /api/checks/catalogue`). Returns the presets in the
table's order:

```json
{"items": [
  {"id": "ubp",
   "name": "UBP",
   "standard": "NAESB UBP (Unbundled Metering) §1.4–1.5",
   "summary": "The sum within 2 meter multipliers, daily usage within 25 % of the year before, reactive energy above 4 pulses while active energy is zero.",
   "checks": [
     {"id": "energy.metering.usage_plausibility",
      "params": {"pct": 0.25, "recent": "30d"},
      "sources": {"pct": "UBP §1.5.1", "recent": "UBP §1.5.1"}},
     {"id": "energy.metering.register_reconciliation",
      "params": {"multipliers": 2},
      "sources": {"multipliers": "UBP §1.4.3"}},
     {"id": "energy.metering.reactive_without_active",
      "params": {"reactive_pulses": 4},
      "sources": {"reactive_pulses": "UBP §1.4.5"}}
   ]}
]}
```

`checks` lists one entry per check the preset names, in the check's catalogue order; `params`
holds what the preset sets there and `sources` the citation of every parameter in it.

### `POST /api/suites` with `preset`

The body takes `preset: string | null` (default null).

1. `preset` without `checks`: the suite is stored as without `checks` (every built-in check,
   enabled), with the parameters the preset names stored as the checks' `params`; every other
   check keeps `{}`. Its thresholds show those parameters as `override`, the rest as `default`
   (or their run-time source). A name that is taken is a 409 as before.
2. `preset` and `checks` together: 422 at `preset` — "give a preset or checks, not both".
3. An unknown `preset`: 422 at `preset`, the message names the known ids.
4. `PATCH /api/suites/{id}` and the YAML routes have no preset. A preset is a template for a
   new suite: the stored suite does not remember which one it started from, so editing a
   parameter afterwards is an ordinary override and no stored suite changes when a preset
   table changes. A suite created through YAML or with explicit `checks` can express every
   value a preset writes.

## Behaviour

5. The preset table is one built-in list in `api/src/tabayyun/services/presets.py`
   (`PRESETS`, a tuple of `Preset(id, name, standard, summary, values)`), with one
   `PresetValue(check, param, value, source)` per value. The API reads it for the catalogue
   route and for `POST`; the web reads the same list from `GET /api/suites/presets` and holds
   no copy of the values.
6. Every preset is valid by construction: the checks it names are built-in ids and the
   parameters are parameters of those checks, so a suite created from a preset passes
   `validate_checks` like a hand-written one. A unit test holds the table to the catalogue
   (ids, parameters, value types) and the core's validation, and holds the published numbers
   of each standard.
7. On `/suites/new` the form has a **Rule preset** select above the checks: "None — check
   defaults" and one entry per preset as `<name> — <standard>`. Choosing a preset resets the
   check inputs to the check defaults with the preset's values filled in (and shows the
   preset's summary and every value with its citation). Choosing "None" resets to the
   defaults. The form then submits ordinary checks with those values as overrides, like a
   value typed by hand; a value the user changes after choosing the preset is what is stored.
8. The edit form has no preset select: an existing suite's checks are its own.
9. `docs/checks/catalogue.md` names the presets and their values where it said "selectable
   presets come with S14-1", and points at this spec.

## Acceptance criteria

- [x] `GET /api/suites/presets` lists the five presets in the table's order with `id`, `name`,
      `standard`, `summary` and per check `params` and a `sources` entry for every parameter; a
      viewer reads it.
- [x] `POST /api/suites` with `preset: "ubp"` stores a suite whose checks are all built-in
      checks enabled, with `multipliers` 2, `pct` 0.25, `recent` "30d" and `reactive_pulses` 4
      as `params` on their checks and `{}` on every other check; its thresholds show "override"
      for those and "default" for the rest.
- [x] Each of the five presets creates a suite and its values survive the round trip through
      the API; `preset` with `checks` and an unknown `preset` are 422 at `preset`; the message
      of an unknown id names the known ids.
- [x] The unit tests hold the table to the catalogue and to the core's validation, and assert
      the published numbers of UBP, AEMO, both Elexon rules and MHHS.
- [x] On `/suites/new` choosing a preset fills the check inputs with its values (and switches
      them on), shows each value with its citation, and creates the suite with those values as
      overrides; choosing None or another preset resets the checks to the defaults first.
- [x] The edit form shows no preset select; a suite created from a preset is edited like any
      other suite.
- [x] `docs/checks/catalogue.md` names the presets and their values; `TASKS.md`,
      `CHANGELOG.md` and the roadmap's progress log carry the story.

## Test cases

API unit (`api/tests/test_presets.py`, no database):
- `the_presets_are_the_five_of_the_table` — ids and order.
- `every_value_is_a_parameter_of_a_builtin_check_with_its_type` — each check id is in the
  catalogue, each parameter in the check's defaults, the value has the default's type
  (`int` or `float` for a number, `str` for text); every parameter has a source.
- `every_preset_is_a_valid_suite` — `suites.checks_for_preset` passes `validate_checks` for
  each preset and returns every built-in check enabled.
- `the_published_numbers_are_those_of_the_standards` — UBP: multipliers 2, pct 0.25, recent
  30d, reactive_pulses 4; AEMO: zeros_quantile 0.99, tolerance_pct 5.0 (a percentage); Elexon weekly:
  pct 0.007, period 7d, multipliers 0; Elexon daily: pct 0.05, period 1d, multipliers 0;
  MHHS: pct 0.001, multipliers 0.
- `the_aemo_check_meter_tolerance_is_five_percent_of_the_median_magnitude` — the preset's
  AEMO params through the core's check 23: at a median magnitude of 1000 a 60-unit offset
  disagrees and a 40-unit offset does not (percent, not a fraction).
- `the_summary_and_standard_are_not_empty` — those of every preset.
- `the_api_shape_groups_the_values_by_check` — `presets.listed()` (`items` with `checks`,
  `params`, `sources`).

API database (`api/tests/db/test_suites_api.py`):
- `the_presets_route_lists_the_five_presets` — the route's order, the values of each preset,
  catalogue order, a citation for every parameter; a viewer reads it.
- `a_suite_from_a_preset_starts_with_its_values` — UBP on a fresh suite: checks in catalogue
  order, all enabled, the four overrides, thresholds "override"/"default", and the stored
  suite reads back the same; a PATCH replaces the checks like any suite's.
- `every_preset_creates_a_suite` — each id creates a suite with its values and nothing else.
- `preset_with_checks_and_unknown_preset_are_422` — body field `preset`; the unknown id's
  message names `ubp`, …; no suite is stored; `preset: null` is the default suite; `PATCH`
  with `preset` is refused by the schema (extra field).
- `a_viewer_reads_the_presets_and_cannot_create_from_one` — `GET` 200 for a viewer; `POST`
  with `preset` 403.

Web (`web/src/__tests__/suites.form.test.tsx`, `web/src/__tests__/suitePresets.test.ts`):
- `suites.form` — the select shows "None — check defaults" and the presets; choosing UBP fills
  the check inputs, shows each value with its citation and leaves out what the catalogue
  lacks; the created suite carries those params; choosing Elexon weekly after UBP leaves no
  UBP value behind; choosing None empties them; an edit has no select.
- `suitePresets.test` — `applyPreset` and `presetValueLines` without React: values, pinned
  switches, values the catalogue lacks, defaults without a preset.

## Implementation edits

- A preset is not stored on the suite: no column, no migration. The scenario's "preset
  selectable per dataset" is a suite created for that dataset from a preset.
- `POST /api/suites` with `checks: null` and no `preset` is unchanged (all built-in checks,
  no overrides). `preset: null` is the same as no preset.
- The web's `applyPreset` ignores a check or parameter the catalogue does not have (a preset
  newer than the web bundle), so the form never shows an input that cannot store the value;
  the API stays the authority and refuses a preset it does not know.
- `validate_checks` stays the one gate: `checks_for_preset` builds the checks through
  `default_checks()` and overlays the preset's params, then stores them through the same
  validation as hand-written checks.

## Out of scope

- Time-of-use registers (several registers per meter) and local-time days, which spec 042's
  out-of-scope list gave to S14-1: they change the `metering` group kind, the register
  reconciliation and the day boundaries of check 26, and belong to a spec of their own. They
  are in `TASKS.md` as a follow-up to this story.
- Published rules whose value a check cannot express yet: UBP's spike ratio (1.8 of the third
  highest), AEMO's main-meter denominator for the check-meter tolerance (5 % of the main
  meter; `tolerance_pct` is a share of the members' median magnitude), Elexon's 1.5 × class
  accuracy for main/check meters (an absolute tolerance per meter class), the outstation time
  tolerances (UBP 3 min, Elexon 15 min), the maximum-kWh table and the estimated-share
  guideline (UBP p.105: ≤10 % a month; check 6 counts quality flags, not estimation). Also in
  `TASKS.md`.
- S14-2's estimation methods and substitution types: the presets carry thresholds only, no
  estimation rules.
- A preset that also switches checks off, per-series rules inside a preset, or presets for the
  PV and wind packs (sprint 15).
