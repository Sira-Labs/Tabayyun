# Spec 044 — Checks 29 and 30: PV clipping and the wind power curve

Sprint 12, story S12-5. Depends on: spec 043 and ADR-0022 (metadata keys passed to the core,
solar days), spec 042 (a new group kind, optional members, the overlap rule for a finding's
share), ADR-0013 (evidence keys), ADR-0023 (capacity, turbine groups; written with this
spec). Packages: `core/tabayyun-core` (`frame.rs`, `cross.rs`, `registry.rs`, `checks/`),
`core/tabayyun-py`, `core/tabayyun-cli`, `api/` (series metadata, group kinds, migration
0027, tests), `deploy/examples/`, `docs/`.

## Goal

Two plant-level plausibility checks. Check 29 finds the level at which a PV plant's power is
cut off by its inverters, says what share of each day is clipped, and reports stretches of
clipping that the data does not flag. Check 30 compares a wind turbine's power with the wind
speed at it: points far off the turbine's own power curve, and stretches in which there is
wind to produce but no power.

## User story

As a performance engineer (persona in `01-product-vision.md`) I see when a plant produced
less than the resource allowed and whether the data says so, so that I do not take clipped or
curtailed periods for underperformance or for sensor faults.

## Interface

### Capacity

`SeriesMeta.ac_capacity`: optional `f64` above 0, in the series' unit. API: key `ac_capacity`
of a series' `metadata` object, validated on `PATCH` (`422` naming `metadata.ac_capacity`)
and passed to the core.

### `energy.pv.clipping` (single series; plausibility, low)

| Param | Default | Meaning |
|---|---|---|
| `slope_max` | `0.0035` | largest slope of the daily curve inside a flat top, per minute, as a share of capacity |
| `power_min` | `0.75` | a flat top lies above this share of capacity |
| `power_quantile` | `0.995` | quantile over days that makes the daily curve |
| `min_flat` | `"30m"` | shortest flat top of the daily curve |
| `margin` | `0.01` | a sample is clipped at or above the level minus this share of it |
| `min_duration` | `"30m"` | shortest unflagged clipping of a day that is reported |
| `min_days` | `10` | days with data needed for the daily curve |
| `severity` | `low` | |

Runs on series with `ac_capacity` and a unit of power (`W`, `kW`, `MW`, `GW`, any case);
others are skipped ("not a power series", or missing metadata `ac_capacity`).

Evidence: `level` (the clipping level, in the series' unit), `level_share` (of capacity),
`ac_capacity`, `days` (days of the finding with unflagged clipping), `clipped_samples`,
`unflagged_samples`, `longest_minutes`, `flat_top_from`, `flat_top_to` (time of day of the
curve's flat top, minutes after the start of the day), `from`, `to`.

Metrics per day: `clipped_share` (clipped samples over usable samples above 1 % of
capacity), `clipping_level` (once per run, at the end of the window).

### `energy.wind.power_curve_outlier` (cross check, kind `turbine`; plausibility, medium)

Group kind `turbine`: roles `power` and `wind_speed`, exactly one each. Group params:
`rated_power` (number above 0; default: the largest usable power in the frame), `cut_in`
(m/s, default 3), `cut_out` (m/s, default 25).

| Param | Default | Meaning |
|---|---|---|
| `k` | `2` | distance from a bin's centre, in robust standard deviations, beyond which a point is off the curve |
| `bin_width` | `0.5` | width of a wind-speed bin, m/s |
| `min_bin` | `20` | points a bin needs to have a centre |
| `zero_power` | `0.01` | power at or below this share of rated power counts as none |
| `min_duration` | `"30m"` | shortest episode of either rule |
| `severity` | `medium` | |

The power member's unit must be one of power and the wind member's `m/s`; otherwise the check
is skipped for the group with the member's name and unit.

Evidence: the group's base keys, `rule` (`off_curve`, `stopped`), `samples`, `from`, `to`,
`rated_power`; for `off_curve`: `direction` (`below`, `above`), `worst_power`,
`worst_expected`, `worst_wind_speed`, `worst_sigmas`, `k`; for `stopped`: `wind_speed_mean`,
`cut_in`, `cut_out`, `unflagged_samples`. Finding on the power series.

Metrics on the power series, per day: `off_curve_share`, `stopped_minutes`.

## Behaviour

Check 29:

1. Days are solar days when the series has a location, else UTC days. The daily curve has
   one value per position of the day's grid (the series' expected interval, at most 30
   minutes): the `power_quantile` of the usable samples at that position over all days,
   divided by `ac_capacity`. Fewer than `min_days` days with data: no output.
2. A flat top is the longest run of neighbouring positions whose curve is above `power_min`
   and whose slope to the next position is below `slope_max` per minute. Shorter than
   `min_flat`, or none: the plant does not clip; `clipped_share` is 0 for every day and
   there is no finding.
3. The clipping level is the mean of the curve over the flat top, times `ac_capacity`. A
   usable sample at or above `level × (1 − margin)` is clipped.
4. A day has unflagged clipping when clipped samples of quality `good` follow each other for
   at least `min_duration`. Days with unflagged clipping that follow each other form one
   finding (low), over those days, with the fraction its overlap with the window has.
5. Samples marked `uncertain` or `estimated` are clipped for the metric but never make a
   finding.

Check 30:

6. Power and wind speed are aligned on the group's grid; bins need both. Wind speed is binned
   in `bin_width` steps; a bin with at least `min_bin` points has a centre (the median power)
   and a robust standard deviation (1.4826 × the median absolute deviation, with a floor of
   1 % of rated power).
7. `off_curve`: a point further than `k` robust standard deviations from its bin's centre is
   flagged, with its direction. Runs of flagged points of one direction that follow each
   other for at least `min_duration` give findings; runs are not joined across points on the
   curve. Points in bins without a centre are not judged.
8. `stopped`: wind speed inside `[cut_in, cut_out]` and power at or below `zero_power ×
   rated_power`, of quality `good`, for at least `min_duration`, gives a finding. A point that
   is `stopped` is not also judged for `off_curve`.
9. Parameters outside their range are invalid parameters; a group with a member in another
   unit is skipped with the reason.

Registration:

10. Both ids are in the registry, the catalogue (32 ids: 25 series, 7 group) and the default
    configs. `turbine` groups run only check 30. The API takes the kind and roles (migration
    0027, with the downgrade rule of 0026).

## Acceptance criteria

- [ ] A synthetic PV plant of 100 kW whose inverter cuts at 80 kW: the level is found within
      1 % of 80, `clipped_share` is above 0 on clear days and 0 on overcast ones, and one
      finding covers the clear stretch; the same plant without clipping gives no finding and
      shares of 0.
- [ ] Clipped samples marked `uncertain` count in the metric and give no finding.
- [ ] Fewer than `min_days` days, a series in W/m² and a series without `ac_capacity` give no
      output or the skip with its reason.
- [ ] A synthetic turbine on its curve passes; power at half the curve for two hours gives
      `off_curve` `below`; a point pattern above the curve gives `above`; single off points
      give nothing.
- [ ] Power 0 for an hour at 8 m/s gives `stopped`; the same marked `estimated` gives
      nothing; 0 below cut-in or above cut-out gives nothing.
- [ ] A group with wind speed in km/h is skipped with the member's name and unit.
- [ ] Group validation for `turbine`; other kinds unchanged.
- [ ] API: `ac_capacity` validated on write and passed to the core; a turbine group is
      created and run; migration 0027 up and down (also with a relative target); catalogue
      count 32.
- [ ] `deploy/examples/seed.py` has scenarios for both ids.
- [ ] Catalogue rows 29 and 30 marked ✅ with params and evidence keys; the statistics rule
      of check 30 marked as not built.
- [ ] Measured on public data with the numbers recorded below: check 29 on PVDAQ system 4
      (the files of spec 043's measurement), check 30 on a Kelmarsh turbine or the nearest
      reachable wind SCADA set, or the reason it could not be fetched.

## Test cases

Core: `checks::pv_clipping::tests`, `checks::power_curve_outlier::tests` (one test per
criterion, `bad_params_are_invalid`, the fraction inside the window, registry), `cross::tests`
(kind validation), `frame` (capacity). Bindings: catalogue counts, a run with `ac_capacity`
in the metas and a turbine group. CLI: `check_multi` with a turbine group. API
(`api/tests/db/`): metadata validation, groups, dataset run with a turbine group,
`test_migrations.py::test_0027_…`, counts.

## Out of scope

- The statistics rule of check 30 (minimum above mean, negative standard deviation):
  ADR-0023; with the asset model.
- Status-code series as the flag for clipping, curtailment and stoppages.
- Density correction of wind speed and a manufacturer's power curve: the turbine's own data
  makes the curve.
- Estimating the energy lost to clipping.
