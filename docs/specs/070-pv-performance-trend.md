# Spec 070 — Check 37: `energy.pv.performance_trend`, a declining performance ratio over the window

Sprint 15, story S15-2 (follow-up of spec 068). Depends on: spec 068 (the daily PR of a
`reference` group's optional `power` member), spec 067 (the `reference` group) and spec 008
(alignment). Packages: `core/tabayyun-core` (`checks/performance_ratio.rs` with the shared
daily PR, `checks/performance_trend.rs`, `registry.rs`), `core/tabayyun-py`, `docs/`.

## Goal

Check 36 flags a plant whose daily performance ratio sits at or below `pr_min`. A plant that
falls from 0.90 to 0.75 over a month is still above that limit every day, and nobody sees it
before it crosses. This check reports a decline of the daily performance ratio over the
judged days of the window, beside the absolute limit.

## User story

As a PV performance engineer I see that my plant's daily performance ratio has fallen over
the last weeks even though no single day is below the absolute limit yet, so that I can look
at soiling, an inverter or the sensor before the plant's output is below the limit.

## Interface

### Group kind `reference` (unchanged)

The check runs on the same `reference` group as check 36: a `plant` and a `reference` member
in W/m² and an optional `power` member in a unit of power with `ac_capacity` in its series
metadata. No schema change and no migration.

### `energy.pv.performance_trend` (check 37; cross check, kind `reference`; consistency, medium)

| Param | Default | Meaning |
|---|---|---|
| `min_irradiance` | `100.0` | W/m²; a reference bin must be at least this (and above 0) to count |
| `min_pairs` | `6` | paired bins a judged solar day needs |
| `max_gap` | `0.10` | largest unpaired share of the day's reference insolation a judged day may have |
| `max_drop` | `0.05` | fitted drop of the PR over the judged span at or above which the window is flagged |
| `min_days` | `14` | judged days the trend rule needs |
| `severity` | `medium` | |

The members, units, `ac_capacity` and judged days are those of check 36 and are computed by
the same function (`checks::performance_ratio::judged_days`): the group without a `power`
member is skipped with "no power series in the group", a `reference` not in W/m² or a
`power` not in a unit of power is skipped naming the member and its unit, a `power` member
without `ac_capacity` is missing metadata (`ac_capacity`, named for check 37). Per solar day
of the site (the `plant`'s location, else the `reference`'s, else the `power`'s, else UTC
days) the PR over the pairs is `PR_d = 1000 × E / (ac_capacity × H_p)` and the gap share is
`gap_d = 1 − H_p / H_a`; a day is judged when it has at least `min_pairs` pairs and
`gap_d ≤ max_gap` and its PR is finite.

Rule `declining_pr`: with at least `min_days` judged days in the window, take the
Theil–Sen slope of the daily PR against the day offset since the first judged day (in
days, so a day that is not judged leaves a gap on the x axis and does not compress the
slope), over all judged days of the window. `span` is the last x minus the first; the
fitted drop is `drop = −slope × span` (positive for a decline). One finding when
`drop ≥ max_drop`, attached to the `power` member, with `rule` (`declining_pr`), `days`
(judged days), `slope_per_day`, `drop`, `first_pr`, `last_pr` (the first and the last
judged day's PR), `limit` (`max_drop`), `from`, `to`, and the group's `group_id`,
`group_name` and `members` in its evidence (spec 008). The window is the first judged day's
start to the last judged day's start plus one day. A constant or rising PR is no finding.

No metric: the daily PR is check 36's `pr` metric on the same `power` series; check 37
reports only the trend.

Registration: the id is in `cross_builtin_ids` after `energy.pv.performance_ratio`, in
`build_cross` and `defaults`; the core catalogue has 39 ids (28 series, 11 group).

## Behaviour

1. Units, the power member and `ac_capacity` are checked before any day is built, by the
   shared day builder of check 36.
2. Values used in a pair are usable samples only (quality good or estimated, as in the
   other checks of the pack); the alignment is the one of spec 008.
3. A day with fewer than `min_pairs` pairs, or with a gap above `max_gap`, is not judged:
   it neither counts toward `min_days` nor enters the slope; later days keep their own day
   offset.
4. The slope is Theil–Sen (the median of the pairwise slopes, as in check 35), so one bad
   day among a flat run does not make a trend.
5. Parameters: `min_irradiance` a number of 0 or more; `min_pairs` at least 1; `max_gap` a
   number above 0 and at most 1; `max_drop` a number above 0 and at most 1; `min_days` at
   least 2 (the same minimum as check 36, which shares the `min_days` key in a group's
   `params`: a group that sets it to 2 satisfies both checks); refused as `InvalidParams`
   when the check is saved or the group runs.
6. The check puts `ctx.window.overlap_fraction` into `score_impact` and uses the
   normalized members (sorted, duplicates removed, NaN kept).
7. Checks 36 and 37 are separate checks on the same group: a plant below `pr_min` that also
   falls over the window may get a `low_pr` finding from check 36 and a `declining_pr`
   finding from check 37.

## Acceptance criteria

- [x] A plant whose PR falls linearly from 0.9 on day 0 to 0.7 on day 29 (30 judged days)
      gives one `declining_pr` finding on the power series with `days` 30, `drop` near 0.2,
      `slope_per_day` near −0.0069, `first_pr` 0.9, `last_pr` 0.7, `limit` 0.05, the window
      from day 0 to day 30 and the group's evidence keys.
- [x] A PR falling 0.04 over 30 days (under `max_drop` 0.05) and a PR rising from 0.6 to
      0.8 over 30 days give no finding.
- [x] One low day (0.5) among 30 flat days at 0.8 gives no finding (Theil–Sen slope 0); the
      same with `min_days` 31 gives no finding for 30 judged days; a group with `min_days` 2
      (valid for check 36) runs this check too: a 2-day fall from 0.9 to 0.7 is one finding
      with `days` 2.
- [x] A step from 0.8 to 0.6 after fifteen days gives one finding over the whole span
      (`days` 30, `drop` at least 0.05); judged days with a gap above `max_gap` are left out
      and the remaining days keep the day offset on the x axis (25 of 30 judged, fall 0.2).
- [x] A reference member in kW/m² or a power member in W/m² is skipped naming the member and
      its unit; a power member without `ac_capacity` is `MissingMetadata` named for check 37;
      a group without a power member is skipped with "no power series in the group".
- [x] Members with different intervals align on the coarser one; solar days at 150°E and 0°
      give the same first PR and slope (the judged day count may differ by one at the ends);
      refused parameters are `InvalidParams`.
- [x] The registry lists the id; the catalogue count is 39 (28 series, 11 group); catalogue
      row 37 is ✅ with params, evidence and no metrics; TASKS.md, CHANGELOG and
      `docs/roadmap/roadmap.md` name the spec.

## Measurement

All tests are synthetic (a clear-sky daylight curve and a plain daily PR curve), as in spec
068: no public plant was measured in the build environment. The default `max_drop` of 0.05
over `min_days` 14 is the smallest fall that is not daily noise on a typical plant; it is
not tuned against measured data.

## Test cases

Core: `checks::performance_trend::tests` (one test per criterion, `bad_params_are_invalid`,
registry), `checks::performance_ratio::tests` (unchanged day builder), `registry::tests`
(catalogue counts), `tests/extreme_timestamps.rs`
(`performance_trend_survives_extreme_timestamps`). Bindings:
`test_check_catalogue_and_validate_configs` (counts, defaults) and
`test_spec_070_performance_trend_runs`. API: `test_suites_api` (counts, a bad parameter of
the id), `test_plugins_runs` (counts), `test_rescoring` (the across list).

## Out of scope

- A repair for a declining PR (no `impute` operation): triage decides.
- Measuring a public plant (PVDAQ, Kelmarsh): the run stays open on S15-1/S15-2.
- A separate check for a step change of the PR: check 32 `energy.pv.capacity_shift` judges
  the daily power peak against `ac_capacity`.
