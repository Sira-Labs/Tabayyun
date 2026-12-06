# Spec 042 — Checks 25 and 26: register reconciliation and usage plausibility

Sprint 12, story S12-3. Depends on: spec 008 (series groups, cross checks), spec 011 (the
last cross check, as the pattern), spec 027 (catalogue and suites), ADR-0013 (stable evidence
keys), ADR-0021 (metering groups; written with this spec). Packages: `core/tabayyun-core`
(`cross.rs`, `registry.rs`, `checks/`), `core/tabayyun-py` (tests), `core/tabayyun-cli`
(tests), `api/` (group kinds, migration 0025, tests), `deploy/examples/seed.py`, `docs/`.

## Goal

A meter's interval data can be checked the way validation rule sets for metering do it. A
metering group names the interval series, optionally the register series and the reactive
series of one meter. Check 25 flags the periods between two register reads in which the sum
of the intervals does not equal the register's advance. Check 26 flags days with unusually
many zero intervals and a usage level that left its history; its group part flags intervals
with reactive energy but no active energy. The thresholds published by UBP, AEMO and
Elexon/MHHS are parameter values with tests of their own.

## User story

As a metering analyst (persona in `01-product-vision.md`) I see which reading periods do not
reconcile with the register and which meters stopped, slowed or jumped, so that I estimate or
re-read before the data is billed.

## Interface

### Group kind `metering` (core `GroupKind::Metering`, API, migration 0025)

| Role | Count | Meaning |
|---|---|---|
| `interval` | exactly 1 | energy per interval (kWh) |
| `register` | 0 or 1 | cumulative register reads, any cadence |
| `reactive` | 0 or 1 | reactive energy per interval (kvarh) |

At least two members. Group params: `multiplier` (number > 0, default 1: register units ×
multiplier = the interval series' unit), `rollover` (number > 0 or null, default null: the
value at which the register starts again at 0). Other roles or counts are refused as the
other kinds refuse theirs (`422` in the API).

### `energy.metering.register_reconciliation` (cross check, kind `metering`; consistency, high)

| Param | Default | Meaning |
|---|---|---|
| `multipliers` | `2` | tolerance in register units × `multiplier` (UBP §1.4.3: 2) |
| `pct` | `0` | tolerance as a fraction of the advance (Elexon: 0.007 weekly, 0.05 daily; MHHS: 0.001) |
| `period` | `""` | shortest span between the two reads of a period (`"1d"`, `"7d"`); empty: consecutive reads |
| `stamp` | `"end"` | whether an interval's timestamp is its `end` or its `start` |
| `severity` | `high` | |

The tolerance of a period is `max(multipliers × multiplier, pct × |advance|)`.

Evidence (keys stable): the group's base keys, `periods` (failing periods of the finding, at
most 20: `from`, `to`, `register_start`, `register_end`, `advance`, `interval_sum`, `diff`,
`tolerance`, `rollover`), `period_count`, `diff_total`, `multiplier`, `rollover_value`,
`params` (`multipliers`, `pct`, `period`, `stamp`), `skipped_periods` (count of periods not
compared, by reason: `incomplete_intervals`, `backwards`).

Metric on the interval series, per period end: `reconciliation_diff` (interval sum − advance).

### `energy.metering.usage_plausibility` (single series; plausibility, medium)

| Param | Default | Meaning |
|---|---|---|
| `zeros_quantile` | `0.99` | quantile of zero intervals per day in the other days (AEMO §10.2(c)) |
| `min_days` | `14` | other days needed for the zero rule |
| `pct` | `0.25` | allowed deviation of average daily usage (UBP §1.5.1: 25 %) |
| `recent` | `"30d"` | span whose average daily usage is judged, ending at the newest full day |
| `min_coverage` | `0.9` | share of a day's intervals needed for the day to count |
| `severity` | `medium` | |

Runs when the series' unit is an energy unit (`wh`, `kwh`, `mwh`, `gwh`, case-insensitive)
and its kind is not `counter`; otherwise it is skipped with the reason "not a metering series".

Evidence, rule `zeros`: `rule`, `day`, `zero_intervals`, `threshold`, `days_compared`,
`quantile`. Rule `high_low`: `rule`, `direction` (`high`, `low`), `recent_from`, `recent_to`,
`recent_daily`, `reference_from`, `reference_to`, `reference_daily`, `reference`
(`same_period_last_year`, `preceding_period`), `deviation`, `pct`.

Metrics per day: `zero_intervals`, `daily_usage`.

### `energy.metering.reactive_without_active` (cross check, kind `metering`; plausibility, medium)

| Param | Default | Meaning |
|---|---|---|
| `reactive_pulses` | `4` | reactive energy above this many register units × `multiplier` while active is 0 (UBP §1.4.5) |
| `min_duration` | `""` | shortest episode; empty: one interval |
| `severity` | `medium` | |

Evidence: the group's base keys, `intervals`, `reactive_max`, `reactive_sum`, `threshold`,
`from`, `to`. Finding on the interval series.

## Behaviour

Check 25:

1. A metering group without a register member gives no output for this check. Usable register
   reads (finite, not bad quality) are taken in time order.
2. Periods run from one read to the next; with `period` set, to the first later read at least
   that far away. The advance is `(end − start) × multiplier`. A negative difference with a
   `rollover` value becomes `end − start + rollover` (evidence `rollover: true`); without
   one, or when still negative, the period is skipped as `backwards` and reported by a finding
   of its own on the register series (summary "register went backwards", severity as set).
3. The interval sum takes the intervals of the period: with `stamp = "end"` those with
   `start < ts ≤ end`, with `"start"` those with `start ≤ ts < end`. A period in which an
   expected interval is missing or unusable (expected interval from metadata, else the
   median step) is skipped as `incomplete_intervals`: completeness is another check's.
4. A period fails when `|interval_sum − advance| > tolerance`. Failing periods that follow
   each other form one finding on the interval series, with the fraction their span has of
   the window. The summary names the span, the sum, the advance and the difference in the
   interval series' unit.
5. Parameters outside their range (`multipliers < 0`, `pct < 0`, unknown `stamp`, a `period`
   that is no duration, `multiplier ≤ 0`, `rollover ≤ 0`) are invalid parameters.

Check 26:

6. Days are UTC days. A day counts when it has at least `min_coverage` of its expected
   intervals with usable values.
7. Zero rule: for each counted day inside the window, the threshold is the `zeros_quantile`
   (nearest rank) of the zero-interval counts of all other counted days in the frame. With
   fewer than `min_days` other days the rule is skipped. A day with more zero intervals than
   the threshold gives a finding; days that follow each other form one finding (evidence of
   the worst day, `days` counted in the summary).
8. High/low rule: the recent span is the last `recent` of counted days ending at the newest
   counted day in the window. The reference is the same span one year earlier when the frame
   has it with coverage, else the span directly before. Each needs counted days for at least
   half its length, else the rule is skipped. A deviation of average daily usage above `pct`
   of the reference gives one finding over the recent span; a reference of 0 with recent
   usage above 0 counts as high.
9. A series with negative values is still judged (negative consumption is the non-negative
   check's finding); they count as usage as they are.

Reactive rule:

10. On the aligned grid of the interval and the reactive series, an interval is flagged when
    active is exactly 0 and reactive is above `reactive_pulses × multiplier`. Episodes of
    flagged intervals (at least `min_duration`) give findings on the interval series. A group
    without a reactive member gives no output.

Registration:

11. The three ids are in the registry, the catalogue API (27 ids: 22 series, 5 group), the
    default suite and the default multi configs. `metering` groups run only these checks;
    the existing cross checks do not list the kind.
12. The API accepts kind `metering` and the three roles (models, router literals, migration
    0025 replacing the two check constraints, with a downgrade that refuses while metering
    groups exist).

## Acceptance criteria

- [x] A synthetic meter whose intervals sum to the register reconciles: no finding, with
      daily and weekly reads, with a rollover inside the window, with a multiplier of 40.
- [x] Intervals scaled by 0.9 for three days give one finding on the interval series over
      those reading periods, with sum, advance, difference and tolerance in the evidence.
- [x] UBP: a difference of 2 multipliers passes and 3 fails. Elexon: 0.7 % of a weekly
      advance passes and 0.8 % fails; 5 % of a daily advance passes and 6 % fails. MHHS:
      0.1 % passes and 0.2 % fails. Each is a test with the standard in its name.
- [x] A period with a missing interval is skipped and counted; a register that goes backwards
      without a rollover value gives the finding on the register series.
- [x] A day with a run of zeros on a meter that has none gives the zero finding; a meter with
      nightly zeros every day gives none; fewer than 14 other days skip the rule.
- [x] Usage 30 % below the same month a year earlier gives `low` against
      `same_period_last_year`; with one year missing, against `preceding_period`; 20 % gives
      nothing. AEMO and UBP named in the tests of their thresholds.
- [x] A temperature series is skipped by check 26 with the reason.
- [x] Reactive 5 units with active 0 is flagged, 4 units is not, and reactive with active
      above 0 is not.
- [x] Group validation: counts and roles of `metering`; other kinds unchanged.
- [x] Registry, bindings and API catalogue list the three ids with scope and defaults;
      counts in existing tests are updated, not removed.
- [x] API: a metering group is created, read and run in a dataset run that produces a
      reconciliation finding; migration 0025 goes up and down.
- [x] `deploy/examples/seed.py` has a scenario for each of the three ids.
- [x] Catalogue rows 25, 26 and 26b marked ✅ with evidence keys and the standards'
      parameter values; `make demo` still runs.

## Test cases

Core (`checks::register_reconciliation::tests`, `checks::usage_plausibility::tests`,
`checks::reactive_without_active::tests`, `cross::tests`, `registry::tests`): one test per
acceptance line above, named for it; `bad_params_are_invalid` per check;
`registry_runs_them_on_metering_groups_only`.
Bindings (`core/tabayyun-py/tests/test_bindings.py`): catalogue counts and scopes; one
`run_checks_multi` call with a metering group.
CLI (`core/tabayyun-cli/tests/check_multi.rs`): a metering group from files.
API (`api/tests/db/`): group create/validate for the kind, dataset run with a metering
group, `test_migrations.py::test_0025_…`, catalogue count, rescoring lists.

## Implementation edits

- **A counter is not judged by check 26** (the first draft said "or kind `counter`"): a
  counter holds cumulative reads, whose level always grows and would trip the high/low rule.
  A register uploaded without its kind and with unit kWh is still judged; set its kind.
- **`multiplier` and `rollover` are group params only**, not fields of the checks, so they
  are not among the catalogue's defaults.
- **`stamp` is an enum**: an unknown value is refused when a suite is validated.
- **The expected interval** is the frame's (metadata, else the snapped modal step), as in the
  other checks, not the median step.
- **The tolerance comparison has a relative slack of 1e-9**, so that "exactly 0.7 %" passes
  despite the rounding of a sum of floats.
- **One year earlier is 365 days**: UTC days carry no calendar.
- **The downgrade of 0025 refuses only when it stops between 0003 and 0024.** A downgrade
  that goes on below 0003 drops both tables, so there is nothing to keep.
- **Metering params are checked by the core when a run starts**, as balance params are; the
  API's `422` covers kind, roles and counts.
- **Rule-level skips of check 26 are silent** (too few days, no reference span); only "not a
  metering series" is reported as skipped.
- **`skipped_periods` is in a reconciliation finding's evidence**; without a failing period
  the counts are not reported.
- **A register that goes backwards** gives one finding per period on the register series,
  with `from`, `to`, `register_start`, `register_end`, `multiplier`, `rollover_value` and the
  group's base keys.
- **A period with an unusable sample** is incomplete, as one with a missing sample is.
- **A reference of 0** gives `deviation: null` (JSON has no infinity) and `direction: high`.
- **Evidence timestamps are ns integers**, as elsewhere.
- **The Elexon and MHHS tests set `multipliers: 0`**: the tolerance is the larger of the two
  terms, and the catalogue says so beside the values.
- **Known limit of the zero rule:** with the 0.99 quantile and fewer than 100 other days the
  threshold is the other days' maximum, so a meter that is dead for several days hides its
  own days from each other; the high/low rule finds that meter.
- **Known limit, left alone:** the compare page offers its "A − B" residual for any group of
  two, so also for a metering group of two, where it means nothing.
- **Every series that is no meter** now has one more skipped check in a default run.
- **After review:** a period is complete only with one usable sample at each position of the
  interval series' grid and none between them (no jitter is allowed: a sample off the grid
  makes the period `incomplete_intervals`); a register that goes backwards is reported also
  when the interval series has no cadence; a day's coverage counts the grid positions of
  that day; the reactive rule compares energy per bin (the sum of a finer series' samples,
  not their mean) and never joins two runs across an interval with active energy; the demo
  seed marks its register as a `counter`.

## Out of scope

- Selectable presets as suite templates: S14-1. Estimation and
  `replace.with_register_apportionment`: S14-2.
- Time-of-use registers (several registers per meter) and local-time days: S14-1.
- A group editor in the browser: groups are made through the API, as the other kinds are.
- Baselines stored by the baseline job for the zero rule: the frame's own days are used.
