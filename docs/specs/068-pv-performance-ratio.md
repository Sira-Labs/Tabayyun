# Spec 068 — Check 36: `energy.pv.performance_ratio`, the daily PR against the reference and its gap bias

Sprint 15, story S15-1 (third and last part). Depends on: spec 043 (irradiance units, the
site's location, ADR-0022), spec 064 (checks 31 and 32) and spec 067 (the `reference` group
and check 35). Packages: `core/tabayyun-core` (`checks/performance_ratio.rs`, `cross.rs`,
`registry.rs`), `core/tabayyun-py`, `api/` (group kind `reference` takes `power`), `docs/`.

## Goal

A plant's daily performance ratio (PR) is its energy over the reference insolation on the
same day times its AC capacity. Computed against the clean reference series of spec 067 it
shows a plant that underperforms for days — and, because a day with holes in its power has a
PR that could move with the gaps, every judged day also reports how much of its reference
insolation was unpaired (its gap bias). One new cross-series check, 36, does both on a
`reference` group extended by an optional `power` member.

## User story

As a PV performance engineer I see the days my plant's PR sits under its limit and how much
of each day the figure leaves out to missing data, so that I do not chase a low PR that a
gap produced and do not trust one that half a day of data made.

## Interface

### Group kind `reference`: optional `power` member

A `reference` group keeps its `plant` and `reference` members (exactly one each) and takes
an optional third role `power`: the plant's active power in a unit of power (W, kW, MW, GW),
with `ac_capacity` in its series metadata in the same unit. At most one `power` member.
The DB constraint of migration 0033 already allows the `power` role, so no migration is
needed. API kind `reference`, roles `plant`, `reference`, `power`; the core and the API
check the roles and counts as for the other kinds.

### `energy.pv.performance_ratio` (check 36; cross check, kind `reference`; consistency, medium)

| Param | Default | Meaning |
|---|---|---|
| `min_irradiance` | `100.0` | W/m²; a reference bin must be at least this (and above 0) to count |
| `min_pairs` | `6` | paired bins a judged solar day needs |
| `max_gap` | `0.10` | largest unpaired share of the day's reference insolation a judged day may have |
| `pr_min` | `0.70` | performance ratio at or below which a judged day is flagged |
| `min_days` | `7` | judged days a `low_pr` episode needs |
| `severity` | `medium` | |

The check is skipped for a group without a `power` member (or whose `power` member has no
data) with "no power series in the group": a reference group of spec 067 is judged for
soiling and drift only. The `reference` member must be in W/m² and the `power` member in a
unit of power, otherwise the group is skipped naming the member and its unit. A `power`
member without `ac_capacity` is missing metadata (`ac_capacity`), as in checks 29 and 32.
The check does not read the `plant` member except for the site's location.

Pairs: the reference and the `power` member aligned on the common grid of spec 008 (the
coarsest expected interval of the two). A bin is usable when the reference is finite, at
least `min_irradiance` and above 0; a bin is a pair when the power is finite too. Days are
solar days of the site: the `plant` member's location, else the `reference`'s, else the
`power`'s, else UTC days.

Per solar day:

- `H_a` = the sum of the reference over all its usable bins of the day;
- `H_p` = the sum of the reference over the pairs; `E` = the sum of the power over the
  pairs; `n` = the number of pairs;
- `PR_d = 1000 × E / (ac_capacity × H_p)` (capacity and power in the same unit and the
  interval cancel);
- **gap bias** `gap_d = 1 − H_p / H_a`: the share of the day's reference insolation whose bin
  has no paired power value. A gap at noon counts more than one at dawn.

A day is judged when `n ≥ min_pairs`, `gap_d ≤ max_gap` and `PR_d` is finite. The PR is
computed over the pairs: a gap leaves it unchanged only when the missing power would have
been at the pairs' ratio, and evenly spread gaps alone do not make the paired power
representative. `gap_d` measures the share of the day's reference insolation without a
paired power, not a bound on how far the reported PR can differ from the whole-day PR, is
reported as the `gap_pct` metric (`100 × gap_d`) of the day. A day with a larger gap has no
PR and no metric.

Rule `low_pr`: a judged day with `PR_d ≤ pr_min` is flagged; a run of at least `min_days`
flagged judged days in order is one finding with `rule` (`low_pr`), `days`, `mean_pr`,
`worst_pr`, `worst_day`, `limit` (`pr_min`), `gap_pct` (the mean gap of the episode in
percent), `from`, `to`. Findings are attached to the `power` member; every finding carries
`group_id`, `group_name` and `members` in its evidence (spec 008).

Metrics per judged day on the `power` series: `pr` and `gap_pct`, at the start of the solar
day.

Registration: the id is in `cross_builtin_ids` after `energy.pv.reference_ratio`, in
`build_cross` and `defaults`; the core catalogue has 38 ids (28 series, 10 group).

## Behaviour

1. Units, the power member and `ac_capacity` are checked before any day is built.
2. Values used in a pair are usable samples only (quality good or estimated, as in the
   other checks of the pack); the alignment is the one of spec 008.
3. A day with fewer than `min_pairs` pairs, or with a gap above `max_gap`, is not judged: no
   PR, no metric, and a `low_pr` run passes over it as if the day were absent.
4. Parameters: `min_irradiance` a number of 0 or more; `min_pairs` at least 1; `max_gap` a
   number above 0 and at most 1; `pr_min` a number above 0; `min_days` at least 2; refused
   as `InvalidParams` when the check is saved or the group runs.
5. The check puts `ctx.window.overlap_fraction` into `score_impact` and uses the normalized
   members (sorted, duplicates removed, NaN kept).

## Acceptance criteria

- [x] A plant at PR 0.8 every day of 30 gives no finding, a `pr` metric of 0.8 and a
      `gap_pct` metric of 0 per day.
- [x] Ten days at PR 0.6 inside 30 days give one `low_pr` finding with `days` 10, `mean_pr`
      and `worst_pr` near 0.6, `limit` 0.7, `gap_pct` 0, `worst_day` the first low day and
      the window from the first to the end of the last; six low days or ten days at 0.72 give
      none.
- [x] A day with a fifth of its insolation unpaired (`max_gap` 0.1) is not judged (no `pr`,
      no `gap_pct` metric); two daylight bins missing every day (~5 %) keep PR at 0.8 and
      report `gap_pct` near 5; a gap at noon reports a larger `gap_pct` than the same number
      of bins near dawn.
- [x] A reference member in kW/m² or a power member in W/m² is skipped naming the member and
      its unit; a power member without `ac_capacity` is `MissingMetadata`; a group without a
      power member is skipped with "no power series in the group".
- [x] Members with different intervals align on the coarser one; solar days at 150°E and 0°
      judge the same local days; refused parameters are `InvalidParams`.
- [x] The registry lists the id; the catalogue count is 38 (28 series, 10 group); a
      `reference` group takes at most one `power` member in the core and the API.
- [x] Catalogue row 36 is ✅ with params, evidence and metrics; TASKS.md, CHANGELOG and
      `docs/roadmap/roadmap.md` name the spec.

## Measurement

No public plant was measured in the build environment (PVDAQ and a reference series are
multi-GB downloads): all tests are synthetic (a clear-sky site and a plain daily curve). The
default `pr_min` of 0.70 and `max_gap` of 0.10 follow common PV monitoring practice and are
not tuned against measured data; measuring a public plant against a satellite reference and
tuning the gap limit stay open tasks of S15-1.

## Test cases

Core: `checks::performance_ratio::tests` (one test per criterion,
`bad_params_are_invalid`, registry), `cross::tests` (the `reference` group's roles with
`power`), `registry::tests` (catalogue counts), `tests/extreme_timestamps.rs`
(`performance_ratio_survives_extreme_timestamps`). Bindings:
`test_check_catalogue_and_validate_configs` (counts, defaults) and
`test_spec_068_performance_ratio_runs`. API: `test_groups_api` (a reference group with a
power member, two powers refused), `test_suites_api` (counts, a bad parameter of the id),
`test_plugins_runs` (counts), `test_rescoring` (the across list).

## Out of scope

- A PR trend or degradation rule (a declining PR over a window): a later story.
- Weather correction beyond the reference irradiance: the reference is the weather term.
- A repair for a low PR (no `impute` operation): triage decides.
