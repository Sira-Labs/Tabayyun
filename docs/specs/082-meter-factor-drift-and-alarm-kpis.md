# Spec 082 — Meter-factor drift from the proving history and alarm KPIs on an alarm group

Sprint 17, story S17-4. Depends on: spec 008 (series groups), spec 071 (`statistics` group
kind and the statistics rule it carries), spec 073 (`well` group kind), research 05 §3
("Meter-factor drift") and §7 ("Alarms and events"). Packages: `core/tabayyun-core`
(`cross.rs`, `checks/meter_factor_drift.rs`, `checks/alarm_kpis.rs`, `checks/mod.rs`,
`registry.rs`), `core/tabayyun-py`, `core/tabayyun-cli`, `api/` (group kinds and roles,
migration 0039, building on 0038), `docs/`. Check numbers 41 and 42; the catalogue has 44 ids, 28 for a series
and 16 for a group. ADR-0032.

## Goal

Two oil-and-gas quality rules whose evidence is the **asset's own history**, not one series'
shape: a fiscal meter's proving history (API MPMS Chapter 4 — five consecutive prover runs
within 0.05 % repeatability, a meter factor that should not jump or walk from proving to
proving) and the alarm system's own performance (EEMUA 191 / ISA-18.2 — alarm floods,
chattering and stale alarms). Both need more than one series, so both are cross-series checks
on two new group kinds: `proving` and `alarm`.

## User story

As a metering engineer I open the report of a meter whose proving history shows 0.06 %
repeatability on every proving and see it flagged at the API MPMS 0.05 % limit — and silent
when the proving repeats within 0.05 %. When the factor steps 0.1 % between two provings, or
walks 0.09 % over four provings at 0.03 % each, I see the jump or the drift with the factors
and the direction in the evidence. As a control-room lead I point an `alarm` group at the
alarm state series of my operator area: 11 activations within 10 minutes are a flood, an
alarm that comes back three times within a minute chatters, and one that stays active for
25 hours is stale.

## Interface

Both checks are cross-series checks on the two new group kinds, so the API's group validation,
the database constraints and the catalogue counts change and nothing else in the API does.
Group `params` override the check's parameters key by key (`with_group_params`); bad
parameters of a check's configuration are `InvalidParams` when the check is built
(`Registry::validate`), a group's own override is `InvalidParams` naming the group when the
group runs.

### Group kind `proving` (migration 0039)

Exactly three members: one `factor` series (the meter factor of each proving, one sample per
proving, at the proving's time), one `min` and one `max` series (the lowest and highest factor
of that proving's five prover runs). The three members are the same quantity by contract (a
meter factor is dimensionless); the check does not compare their units.

### Group kind `alarm` (migration 0039)

The alarm state series of one operator area: 2 to 32 members, all role `member`, each one
alarm point (a point series whose usable values are its state: `0` normal, `1` active).

### `tby.meter_factor_drift` (check 41)

On the aligned grid of the three members (spec 008) every bin where `factor`, `min` and `max`
all have a usable finite value is one **proving**. The provings are judged in time order:

1. **repeatability**: (max − min) / |factor| > `repeatability_pct` (default 0.05 %) — the
   prover runs of one proving did not repeat within the API MPMS Ch. 4 limit.
2. **jump**: |factor − previous factor| / |previous factor| > `jump_pct` (default 0.05 %).
3. **drift**: at least `drift_provings` (3) provings in a row moving in one direction (every
   step the same sign, non-zero) whose total change |last − first| / |first| exceeds
   `drift_pct` (default 0.05 %).

Consecutive flagged provings of one rule are one finding on the factor series; its window
runs from the first flag to the last flag plus one step — the grid interval, or without a
grid the shortest spacing between the provings (one second for a lone proving). A proving
missing a value is not judged and breaks the sequence: it is skipped, not bridged — a jump
or drift step is judged only between adjacent provings, and a run of flagged provings does
not continue across the gap. When no grid can be chosen from the members (no expected
interval and fewer than three timestamps), the three members are joined on exact timestamps
in time order. A factor of 0 has no relative change: repeatability is not judged and a
change from or to it does not jump or drift. When the aligned grid would need more than
`MAX_CELLS` cells, the check reports itself skipped (`the aligned grid would need too many
cells`).

| Param | Default | Meaning |
|---|---|---|
| `repeatability_pct` | `0.05` | allowed (max − min) / \|factor\| of one proving, in percent; finite, above 0. API MPMS Ch. 4: five consecutive prover runs within 0.05 % |
| `jump_pct` | `0.05` | allowed change from the previous proving, in percent; finite, above 0 |
| `drift_provings` | `3` | provings in a row in one direction that make a drift; at least 2 |
| `drift_pct` | `0.05` | total change over those provings, in percent; finite, above 0 |
| `grid` | `"auto"` | alignment grid: the coarsest expected interval, or a duration |
| `severity` | `medium` | the findings' severity |

- Finding dimension `accuracy`, severity `severity`, window as above, `affected_fraction` the
  share of the evaluation window the finding's window covers, clipped to it (a proving is a
  sample: one proving's finding is small).
- `summary`: `Meter factor <member> is not repeatable: a proving's runs spread <x> % (limit
  <t> %)`; `Meter factor <member> jumps <x> % from <from> to <to> (limit <t> %)`; `Meter
  factor <member> drifts <up|down> <x> % over <n> provings (limit <t> %)`.
- `evidence`: the group's base keys, `rule` (`repeatability`, `jump`, `drift`); for
  `repeatability` `repeatability_pct` and `limit_pct`, `factor`, `min_factor`, `max_factor`;
  for `jump` `jump_pct` and `limit_pct`, `from_factor`, `to_factor`, `direction`
  (`up`/`down`); for `drift` `drift_pct` and `limit_pct`, `from_factor`, `to_factor`,
  `direction`; and `n_provings`, `duration_ns`.
- Metric per UTC day on the factor series, named after the group: `meter_factor:<group>`
  (the day's mean factor).

### `tby.alarm_kpis` (check 42)

On the aligned grid of the alarm state series (spec 008) a bin is **active** (usable value
above `active_above`, default 0.5), **inactive** (usable value at or below it) or **unknown**
(no usable sample). An **activation** is an active bin whose previous bin is not known to be
active (so an alarm that is active in the first bin of the data counts once). Three
independent rules, each finding with `rule` in the evidence:

1. **flood**: more than `flood_count` (10) activations of any members within any
   `flood_window` (10 min). Every activation that lies in such a window is marked; marked
   activations closer than `flood_window` merge into one episode, whose window runs from its
   first to its last activation plus one grid step. The finding is on the member with the
   most activations in the episode (ties: the first member of the group).
2. **chattering**: per member, `chatter_repeats` (3) or more activations where each is within
   `chatter_interval` (1 min) of the previous one; one finding per such run, window from its
   first to its last activation plus one grid step.
3. **stale**: per member, active bins without a break for longer than `stale_after` (24 h);
   the window is the run of active bins (first bin to last bin plus one grid step).

An unknown bin breaks a stale run and a sequence of chatter gaps and is never an activation.
When no grid can be chosen from the members (no expected interval and fewer than three
timestamps), the check reports itself skipped (`expected_interval_ns`) in the output and
gives no findings, like the other group checks on an absent grid (spec 008). When the
aligned grid would need more than `MAX_CELLS` cells, it reports itself skipped (`the aligned
grid would need too many cells`) likewise.

| Param | Default | Meaning |
|---|---|---|
| `active_above` | `0.5` | a usable sample above this value is an active alarm; finite |
| `flood_count` | `10` | activations within `flood_window` above which it is a flood; at least 1. EEMUA 191 / ISA-18.2: > 10 alarms in 10 minutes |
| `flood_window` | `"10m"` | the sliding window a flood is counted in; positive duration |
| `chatter_repeats` | `3` | activations of one member that make it chattering; at least 2 |
| `chatter_interval` | `"1m"` | each within this of the previous one; positive duration |
| `stale_after` | `"24h"` | an alarm active for longer is stale; positive duration |
| `grid` | `"auto"` | alignment grid: the coarsest expected interval, or a duration |
| `severity` | `medium` | the findings' severity |

- Dimension `plausibility`, severity `severity`, `affected_fraction` the share of the
  evaluation window the finding's window covers, clipped to it.
- `summary`: `Alarm flood: <n> alarms of <k> series within <duration> (limit <c> in
  <window>)`; `Alarm <member> chatters: <k> activations within <duration> (limit: <r> within
  <interval>)`; `Alarm <member> stays active for <duration> (limit <stale>)`.
- `evidence`: the group's base keys, `rule` (`flood`, `chattering`, `stale`); for `flood`
  `alarms`, `series` (members with an activation in the episode), `flood_count`,
  `flood_window_ns`, `duration_ns`, `lead` (the series the finding is on); for `chattering`
  `activations`, `chatter_repeats`, `chatter_interval_ns`, `duration_ns`; for `stale`
  `duration_ns`, `stale_after_ns`.
- Metric per UTC day on the first member, named after the group: `alarm_count:<group>`
  (activations of all members that day).

## Tests

Core unit tests (`checks::meter_factor_drift::tests`, `checks::alarm_kpis::tests`): the
acceptance scenarios (a proving history with 0.06 % repeatability flagged at the 0.05 % limit
and silent at 0.04 % or with a 0.1 % limit; 11 alarms of three series within 10 minutes are a
flood and 10 are not; a 0.1 % jump up or down with its direction; a walk of four provings at
0.03 % each is a drift and two provings are not; chattering of three activations 20 s apart;
a stale alarm active for 25 h; a healthy area silent), missing data skipped (a missing
proving breaks the sequence; chatter is not joined across an unknown bin), opposite drift
runs as separate findings, a factor of 0 having no relative change, a short proving history
without a grid still judged, bad parameters
(`InvalidParams` with the message), and the registry running each check on its own group kind
only. Group validation tests in `cross.rs` (`proving` roles and counts, `alarm` role
`member`, lower-case serde words, no optional role). Registry catalogue count 44
(28 series, 16 group). Bindings test (`test_check_catalogue_and_validate_configs`) checks
both default objects and the catalogue length; API tests `test_suites_api.py` and
`test_plugins_runs.py` count 44 (45 with a plugin), `test_rescoring.py` lists both as
cross-series checks, `test_groups_api.py` creates a proving and an alarm group and refuses
bad roles, `test_migrations.py` checks migration 0039 up and down (0038 stays the choke
and flow roles of spec 077). Both checks have a
kernel-benchmark fixture in `benches/support/fixture.rs` (`every_check_is_benchmarked_or_listed`).

## Docs

`docs/checks/catalogue.md`: title, the overview counts, rows 41 and 42, sections 41 and 42,
the repair table (no repair for either). `docs/detection-benchmark.md`: the count of checks
with a scenario (neither has one; group scenarios stay a follow-up). `docs/adr/0032`, a
`proving` and `alarm` note in `TASKS.md`, `CHANGELOG.md` and the sprint table.

## Open

- Benchmark scenarios for both checks (they need a synthetic group fixture) — follow-up in
  `TASKS.md` with the other group scenarios.
- A proving group's unit is not checked by the core (a meter factor is dimensionless); a
  contract that carries the meter factor in another unit (percent) is out of scope.
- Alarm priorities and acknowledgement states (ISA-18.2's fleeting alarm, operator response
  times) need an event model with acknowledgement, not a state series; out of scope.
