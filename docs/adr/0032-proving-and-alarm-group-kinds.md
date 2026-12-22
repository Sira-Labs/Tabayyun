# ADR-0032: Proving histories and alarm areas are group kinds of their own; meter-factor drift and alarm KPIs are cross checks on them

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** maintainers (standing decision on technical design)

## Context

Research 05 names meter-factor drift and the alarm KPIs among the top oil-and-gas checks: a
fiscal meter's proving history (API MPMS Chapter 4: five consecutive prover runs within
0.05 % repeatability; a meter factor that should be stable from proving to proving) and an
alarm system's performance (EEMUA 191 / ISA-18.2: about one alarm per 10 minutes per operator,
an alarm flood above 10 alarms in 10 minutes, chattering and stale alarms). Both need several
series that belong together: a proving has a factor and the lowest and highest factor of its
runs; an alarm flood is counted across the alarm points of one operator area. None of the
existing group kinds (`related`, `redundant`, `balance`, `metering`, `irradiance`, `turbine`,
`reference`, `statistics`, `well`) names either relation, and a cross check only runs on the
kinds it declares (`CrossCheck::kinds`), so reusing a kind would make a check judge groups of
another meaning (an `alarm` check on every `related` group of valve states) or need an opt-in
switch no other check has.

## Decision

- **Two new group kinds** (migration 0039): `proving`, exactly three members — one `factor`
  series (the meter factor of each proving) and one `min` and one `max` series (the lowest and
  highest factor of that proving's runs); and `alarm`, 2 to 32 members all of role `member`,
  each one alarm point's state series. The role `factor` is new; `alarm` reuses `member`.
- **`tby.meter_factor_drift` (check 41)** runs on `proving` groups. Every aligned bin where
  all three members have a value is one proving. Three rules on the proving sequence:
  repeatability `(max − min) / |factor| > repeatability_pct` (0.05 %), a jump
  `|factor − previous| / |previous| > jump_pct` (0.05 %) and a drift of `drift_provings` (3)
  provings in one direction with a total change above `drift_pct` (0.05 %). A missing proving
  breaks the sequence: it is skipped, not bridged.
- **`tby.alarm_kpis` (check 42)** runs on `alarm` groups. On the aligned grid a bin is active
  above `active_above` (0.5), inactive or unknown; an activation is an active bin whose
  previous bin is not known to be active. `flood`: more than `flood_count` (10) activations
  of any members within any `flood_window` (10 m), episodes of marked activations closer than
  the window merged, reported on the member with the most of them. `chattering`: per member,
  `chatter_repeats` (3) activations each within `chatter_interval` (1 m) of the previous one.
  `stale`: per member, active without a break longer than `stale_after` (24 h). An unknown
  bin breaks runs.
- **Both checks keep the group's `params` override** (`with_group_params`) and validate their
  parameters when built and when the group runs (`InvalidParams` naming the group).
- **Meter-factor drift is a relative change on a dimensionless factor**: no unit is checked
  between the members (they are the same quantity by contract, as for `statistics`); a factor
  of 0 has no relative change.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Run the proving check on a `statistics` group | no new kind | a proving is not the mean of a signal with its channels; roles `mean`/`min`/`max` would read as statistics and check 38 would judge it too | the relation has its own name and a forcing check |
| Alarm KPIs as a single-series check on any `status` series | no group | every valve or status series would be judged as an alarm point; a flood is across points | a flood cannot be seen in one series |
| `alarm` derived from the existing `event_log` role of a turbine group | no new kind | the log is a turbine's controller log, not an operator area's alarm points | semantics and the `turbine` kind's required power and wind speed |
| One group kind with a `mode` parameter for both | one kind | two unrelated relations in one kind; the core cannot express the roles | kinds carry the structure |
| Drift measured on the run values, one sample per run | no min/max | five runs per proving must be grouped by a run count or a gap; each proving's factor is the mean API MPMS defines | a proving result is the factor with its spread |

## Consequences

- `series_groups.kind` accepts `proving` and `alarm`, `series_group_members.role` accepts
  `factor` (migration 0039, on top of 0038); the catalogue has 44 ids (28 series, 16 group), check numbers 41
  and 42.
- A proving is a sample, not an interval: a finding covers the span of its flagged provings
  and its `affected_fraction` is that span over the evaluation window.
- Alarm priorities, acknowledgements and fleeting alarms need an event model with
  acknowledgement; out of scope. Benchmark scenarios for both checks are follow-ups in
  `TASKS.md`.
- An alarm state series sampled coarser than an alarm's pulse can miss an activation: the
  grid is the coarsest expected interval, as for every group check.
