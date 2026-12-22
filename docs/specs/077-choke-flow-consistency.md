# Spec 077 — Choke-vs-flow consistency, and pressure/temperature pairs as presets

Sprint 16, story S16-5. Depends on: spec 073 (the `well` group and its shut-in mask, ADR-0030),
spec 009 (`tby.correlation_break`), research 05 §1 ("Choke vs flow", "Pressure/temperature
consistency"). Packages: `core/tabayyun-core` (`cross.rs`, `checks/choke_flow.rs`,
`checks/correlation_break.rs`, `registry.rs`), `core/tabayyun-py`,
`api/` (roles `choke`, `flow`; migration 0038), `docs/`.

## Goal

Two oil-and-gas rules research 05 names beside the generic checks. A choke that stands open
while the flow it controls reads zero — or flow while the choke is shut — is a metering or
tag-mapping fault, not a process event, and the generic checks cannot see it: each series
alone looks plausible. And a pressure/temperature pair is known to move together before any
data is seen, so a pair whose temperature runs against its pressure should be flagged from
the start, not learned as "related, negatively".

## User story

As a production engineer I see in the run report that the gas-lift choke of well 3W-1 stood
at 30 % while its gas-lift flow read 0 for four hours, and that the downhole temperature
moves against the downhole pressure all day, so that I fix the tag mapping instead of
trusting a report that says the well flows while the choke is shut.

## Interface

### Group roles `choke` and `flow` (`well` groups; migration 0038)

| Role | Unit | Meaning |
|---|---|---|
| `choke` | % | the opening of a well's choke (`well` groups, optional, at most one) |
| `flow` | the flow's own unit | the flow the choke controls: gas-lift or production flow (`well` groups, optional, at most one) |

A `well` group keeps exactly one `state`, any number of `signal`s and takes at most one
`choke` and at most one `flow`; a group without a `signal` (state, choke and flow alone) is
valid. `choke` and `flow` are optional members (`SeriesGroup::is_optional`): a group whose
choke or flow series has no data still runs, and the rules that do not need it are judged.
The core (`cross.rs`) and the API's `validate_members` carry the same rules (a `well` group,
at most one of each). Migration 0038 only widens the `role` check constraint to include
`choke` and `flow` (keeping every role of 0037 and refusing to downgrade while a member
holds one of the new roles); it does not check the kind or uniqueness, which the core and
the API enforce.

### `tby.choke_flow` (check 40, catalogue 42 ids)

Runs on `well` groups that have both a `choke` and a `flow` member; a group without both is
not judged (no finding, no skip). The choke and the flow are normalised (as every group
check normalises its members) and aligned on the common grid (spec 008). The group's shut-in
windows are built here from its `state` member with the group's `state_max` and `hold`
(spec 073); a bin in a shut-in window is left out.

A bin where both values are finite (usable quality) and the well is not shut in is one of
two faults, or none:

| Rule | Choke opening | \|flow\| | Finding |
|---|---|---|---|
| `choke_open_no_flow` | above `open_at` | at or below `zero_flow` | one finding per run of bins |
| `flow_while_closed` | at or below `closed_at` | above `zero_flow` | one finding per run of bins |

Opening between `closed_at` and `open_at` (throttled) is no verdict; phase order is
`flow_while_closed` when the choke is at or below `closed_at`, `choke_open_no_flow` when
above `open_at`, otherwise none. A bin without both values, a bin in a shut-in window and a
throttled bin each end a run (`cross::runs`, runs are never joined). A run of at least
`min_duration` is one finding on the choke's series, with the bin that violates the rule most
as its worst (largest opening above `open_at`, largest |flow| above `zero_flow`).

- `check_id` `tby.choke_flow`, dimension `consistency`, severity `severity` (default medium),
  window the run's, `affected_fraction` the overlap with the evaluation window.
- `summary`: `<flow> reads <f> while <choke> is open at <c> % for <duration> from <utc> — a
  choke open with no flow is a metering or tag-mapping fault` (the closed rule reads `is
  closed at` and `flow with the choke closed`).
- `evidence`: the group's base keys (`group_id`, `group_name`, `members`), `partner` (the
  flow's id), `rule` (`choke_open_no_flow`, `flow_while_closed`), `samples` (bins of the run),
  `choke` and `flow` (the worst bin's values), `open_at`, `closed_at`, `zero_flow`,
  `worst_ts`, `from`, `to`.
- metrics per UTC day on the choke's series: `choke_open_no_flow_samples` and
  `flow_while_closed_samples` (bins of the day of that rule).

Parameters (group `params` override the check's, key by key):

| Param | Default | Meaning |
|---|---|---|
| `open_at` | `0.5` | opening (%) above which the choke counts as open (finite, above `closed_at`) |
| `closed_at` | `0.0` | opening (%) at or below which the choke counts as closed (finite, 0 or more) |
| `zero_flow` | `0.0` | \|flow\| at or below which the flow counts as no flow (finite, 0 or more) |
| `min_duration` | `"1h"` | shortest run reported; empty: one bin |
| `severity` | `medium` | the findings' severity |

Bad parameters are `InvalidParams` naming the group before any finding is produced.

### `tby.correlation_break` — the `preset` parameter

Check 22 (spec 009) gains `preset`: `none` (default; the direction is learned from the
reference's median ρ, as before) or `pressure_temperature` (the pair is expected to move
together — the reference's median ρ is read by its magnitude, positive, and every judged
segment is compared with that direction). With the preset a pair whose ρ is negative is
reported as `moved against` from its first judged segment instead of being learned as a
consistently inverted relation, and the evidence carries `preset` beside `rho` and `rho_ref`
(`rho_ref` is the expected direction then). Without a preset nothing changes, and the
evidence keys of spec 009 stay as they were (no `preset` key). Any other value of `preset` is
`InvalidParams` naming the group. Presets other than these two are not defined here.

## Behaviour

1. A `well` group with a `choke` and a `flow` member validates; two chokes or two flows are
   refused by the core and the API, and the other kinds do not take the roles. The database
   (migration 0038) checks only that `role` is an allowed value, not the kind or uniqueness.
2. Migration 0038 adds `choke` and `flow` to the role check; its downgrade refuses while a
   member holds one of them, and a downgrade below 0003 drops the tables as before. The kind
   check is untouched.
3. A pair with the choke open (30 %) and the flow at 0 for 30 minutes at the 5-minute grid
   gives no finding under the default `min_duration` (1 h) and one `choke_open_no_flow`
   finding with `min_duration` `30m` or a run of 2 h; a flow of 120 with the choke at 0 is
   one `flow_while_closed` finding. Each finding is filed on the choke's series.
4. A choked opening of 0.25 % (defaults) is throttled: it is no finding and ends a run; so
   does a bin with a missing value.
5. A shut-in window from the group's `state` member (0 at or below `state_max`) hides its
   bins and ends runs: a choke open at 30 % with no flow during a shut-in is no finding, and
   a run split by a shut-in gives two findings, none covering the shut-in.
6. `open_at`, `closed_at` and `zero_flow` are inclusive at the edge as the table says
   (0.5 with the default `open_at` 0.5 is not open; |flow| equal to `zero_flow` counts as no
   flow); the group's `params` override them.
7. A `well` group without a `choke` or a `flow` member, or whose choke or flow series has no
   data, is not judged and not skipped.
8. `tby.correlation_break` with `preset` `pressure_temperature` reports a pair that is
   inverted over the whole window as one `moved against` finding from segment 8 on, with the
   magnitude as `rho_ref` and `preset` in the evidence; the same pair with `preset` `none`
   gives no finding. A pair that moves together keeps its findings.
9. `tby.choke_flow` is in the registry's cross checks (catalogue 42 ids: 28 series, 14
   group), built from its defaults and validated when the check is built.

## Acceptance criteria

- [x] Roles `choke` and `flow` on `well` groups in the core, the API and migration 0038,
      optional, at most one each, with the validation tests.
- [x] `tby.choke_flow` runs on `well` groups with both members: both rules, thresholds,
      `min_duration`, the shut-in mask, worst bin, findings on the choke's series, evidence
      and daily metrics as above.
- [x] `tby.correlation_break` `preset` `pressure_temperature` as described; `none` unchanged.
- [x] The catalogue (42 ids), `TASKS.md`, `docs/roadmap/sprints.md`, `CHANGELOG.md`.
- [x] A well group in a multi-series run: the choke-vs-flow finding is filed on the choke's
      series, and the group with an absent optional choke or flow member is neither skipped
      nor judged.

## Test cases

Unit (Rust, `tabayyun-core`):

- `checks::choke_flow::tests`: open with zero flow (evidence, window, severity, summary);
  flow with the choke closed; consistent open-with-flow and closed-without-flow; throttled
  opening ends a run; `min_duration`; shut-in mask (split run, all shut in); threshold edges
  and group params; worst bin and the daily metric; both faults in time order; a missing
  value ends a run; a group without choke or flow; bad params name the group.
- `checks::correlation_break::tests::the_pressure_temperature_preset_expects_the_pair_to_move_together`:
  an inverted pair silent without the preset and one finding with it; a healthy pair unchanged;
  no `preset` key without a preset; a bad preset is `InvalidParams`.
- `cross::tests::group_validation_counts_and_roles_of_well`: roles, the at-most-one rules, the
  optional members, other kinds refusing them.
- `registry::tests::choke_flow_runs_on_a_well_group_and_files_its_finding_on_the_choke`: the
  multi run, the absent optional members, bad group params.

Integration (`api/tests/db`):

- `test_migrations.py::test_0038_takes_proving_alarm_kinds_and_the_choke_flow_factor_roles`:
  0038's kinds and roles up and down, the refusal (spec 077 and spec 082 share the migration).
- `test_groups_api.py::test_well_group_create_read_and_patch`: choke and flow in a well group,
  a group of state, choke and flow alone, two chokes refused; the 422 table's new rows.
- `test_suites_api.py`, `test_plugins_runs.py`: the catalogue counts (42 built-in ids).

## Out of scope

- Other flows per choke (production choke with its own flow beside the gas-lift pair): one
  `choke` and one `flow` per well group; a well with both uses two groups or a later spec's
  named pairing.
- Choke position from a valve state (`0`, `0.5`, `1`): the `state` role and `state_max` of
  spec 073 already accept a choke opening as the shut-in state; this check reads openings in %.
- Further `correlation_break` presets (upstream ≥ downstream pressure, choke vs flow as a
  correlation) and auto-suggesting the pairs.
- A 3W instance measured on real data (the same open item as S16-1).
