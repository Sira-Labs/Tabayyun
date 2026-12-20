# Spec 065 — Checks 33 and 34: wind-speed limits and the turbine icing signature

Sprint 15, story S15-2 (first part). Depends on: spec 044 (power units, `turbine` groups,
`rated_power`, `cut_in`, `cut_out`, ADR-0023) and its power-curve bins. Packages:
`core/tabayyun-core` (`checks/wind_speed_limits.rs`, `checks/wind_icing.rs`, `cross.rs`,
`registry.rs`), `core/tabayyun-py`, `api/` (group role `temperature`, migration 0032), `docs/`.

## Goal

Wind data is judged before it is believed. Wind speeds the instrument cannot have measured —
below the lowest value a cup anemometer reads near calm, above the storm a mast survives —
are validity findings, and a turbine that gives no power or sits far below its own curve
while the ambient air freezes is marked with an icing signature: ice on the blades, or a
cold, degraded curve. Two new checks, 33 and 34, make both findings.

## User story

As a wind performance engineer I see a wind speed that cannot be real and the hours a turbine
lost to icing rather than to an outage, so that I do not report an iced turbine as
unavailable and do not compute a power curve from a frozen anemometer.

## Interface

### `energy.wind.speed_limits` (check 33; single series; validity, high)

| Param | Default | Meaning |
|---|---|---|
| `min` | `-0.5` | lowest plausible wind speed, m/s; a sample below is `below_min` |
| `max` | `60` | highest plausible wind speed, m/s; a sample above is `above_max` |
| `min_duration` | `"30m"` | shortest episode; empty: one sample |
| `severity` | `high` | |

Runs on series in m/s (`m/s`, `m s-1`, any case and spelling the wind checks accept); others
are skipped with "not a wind-speed series". `min` must be a number below `max` and `max` a
number above 0.

Rules: `below_min` (usable sample with value < `min`) and `above_max` (usable sample with
value > `max`). Samples of one rule that follow each other at the expected interval (no more
than one and a half intervals apart) form an episode of at least `min_duration`; each episode
is one finding with the worst sample (furthest beyond its limit). Evidence: `rule`, `samples`,
`worst_value`, `worst_limit`, `worst_ts`.

Metrics per UTC day: `limit_violations` (flagged samples) and `max_wind_speed` (largest
usable sample of the day).

### `energy.wind.icing` (check 34; cross check, kind `turbine`; plausibility, medium)

A `turbine` group takes roles `power` and `wind_speed` (exactly one each) and, new in this
spec, at most one optional `temperature` member in °C (API: role `temperature`, migration
0032; a group still runs when the temperature series has no data). Without a temperature
member with data the check is skipped for the group with "no temperature series in the
group". Power, wind speed and temperature must be in a unit of power, m/s and °C
(`°C`, `degC`, `C`, `celsius`, `℃`) respectively; otherwise the check is skipped for the
group, naming the member and its unit, as check 30 does.

| Param | Default | Meaning |
|---|---|---|
| `temp_max` | `0` | temperature at or below which a point is cold, °C |
| `zero_power` | `0.01` | power at or below this share of rated power counts as none |
| `derate` | `0.25` | power at least this share below its bin's centre counts as derated |
| `bin_width` | `0.5` | width of a wind-speed bin, m/s |
| `min_bin` | `20` | points a bin needs to have a centre |
| `min_duration` | `"2h"` | shortest episode of either rule; empty: one point |
| `severity` | `medium` | |

The group's params (`rated_power`, `cut_in` default 3 m/s, `cut_out` default 25 m/s) apply
as in check 30.

Algorithm, on the aligned grid of the three members (spec 008):

- A point is cold when its temperature is at or below `temp_max` and its wind speed is inside
  `[cut_in, cut_out]`. Only cold points are judged.
- `icing_stop`: a cold point whose power is at or below `zero_power` × rated power — there is
  wind to produce and the turbine stands still in freezing air.
- `icing_derate`: a cold point whose power is at least `derate` below the centre of its
  wind-speed bin. The centre is the median power of the turbine's own data in the bin (as
  check 30 builds the curve); a bin with fewer than `min_bin` points has none and its points
  are not judged for the derate.
- A point whose power sample the source marked `estimated` counts as flagged (ADR-0023): it
  is usable, so it stays on the grid, in the bin centres and in the day's metrics, but it
  gives no finding under either rule and ends a run (`cross::runs`). A power sample of quality
  `uncertain` or `bad` is not usable: alignment leaves its bin empty, so it is not on the
  grid, not in a centre and not in the metrics, and is not judged at all. A point of the other
  rule, a warm point and a gap (a bin without all three values) end a run as well.
- Points of one rule that follow each other on the grid for at least `min_duration` give one
  finding on the power series. `icing_stop` takes the coldest point as its worst;
  `icing_derate` the one with the largest shortfall below its bin's centre.

Evidence, with the group's base keys: `rule` (`icing_stop`, `icing_derate`), `samples`,
`from`, `to`, `rated_power`, `temp_max`, `cut_in`, `cut_out`; for `icing_stop`:
`temperature_min`, `temperature_mean`, `wind_speed_mean`, `unflagged_samples`; for
`icing_derate`: `worst_power`, `worst_expected`, `worst_wind_speed`, `worst_temperature`,
`derate`.

Metrics per UTC day on the power series: `icing_minutes` (points of `icing_stop` times the
grid) and `derated_minutes` (points of `icing_derate` times the grid).

Registration: `energy.wind.speed_limits` is in `builtin_ids` after `energy.pv.clipping`,
`energy.wind.icing` last in `cross_builtin_ids`; both in `build`/`build_cross`, `validate`
and `defaults`. The core catalogue has 34 ids (26 series, 8 group).

## Behaviour

1. Check 33: unit first (`m/s`), then the value of every usable sample against `min` and
   `max`; values of quality `bad` or `uncertain` and missing values are not judged.
2. Check 34: required members (power, wind speed) first; then the optional temperature
   ("no temperature series in the group"); then the units, naming the member and its unit;
   then the aligned grid; a turbine that never gave power has no curve and gives no output.
3. A turbine group without a temperature member stays valid (the role is optional in the
   core, the API and the database); check 30 ignores the temperature member.
4. Both checks put `ctx.window.overlap_fraction` into `score_impact` and use the normalized
   frame (sorted, duplicates removed, NaN kept); check 34 aligns the normalized members.
5. A derate whose bin centre is at or below `zero_power` × rated power is no derate (a bin of
   an idling turbine has a centre of no power).

## Acceptance criteria

- [x] A wind-speed series between 2 and 16 m/s passes check 33 (no findings;
  `limit_violations` 0 and `max_wind_speed` above 10 for each day).
- [x] An hour of 64 to 75 m/s gives one `above_max` high finding with the worst sample,
  `worst_limit` 60 and `samples` 6; a 20-minute excursion is not reported with the default
  `min_duration`, a single sample with `min_duration` empty.
- [x] Samples below −0.5 m/s give `below_min`; samples of another rule end an episode; a
  series in kW is skipped with "not a wind-speed series".
- [x] A turbine on its curve at 6 °C passes check 34; the same turbine stopped for three hours
  at −4 °C and 9 m/s gives one `icing_stop` finding with `temperature_min` −4, 180
  `icing_minutes` on that day; at 5 °C or at 1.5 m/s it gives none; at 3 m/s and 0 °C it does.
- [x] Power at half the curve for three hours at −3 °C gives one `icing_derate` finding whose
  `worst_expected` is the bin's centre and `derated_minutes` 180; 10 % below the curve gives
  none.
- [x] A power sample of quality `estimated` inside a run gives no finding and splits it;
  quality `uncertain` is not on the grid at all; marked points stay in the day's metric.
- [x] A group without a temperature member (or with one without data) is skipped with "no
  temperature series in the group"; a temperature in K is skipped with "… is in K, not °C".
- [x] The group's `cut_in`, a `temp_max` of −5 °C and a `min_duration` of 4 h suppress the
  finding; a `cut_in` at or above `cut_out` is refused naming the group.
- [x] The API stores, reads and patches a turbine group with a `temperature` member, refuses
  two of them, and migration 0032 lets the role through and refuses to downgrade while one
  exists.
- [x] `cargo test -p tabayyun-core`, the Python bindings' catalogue test and the API's
  catalogue counts see 34 ids; the kernel benchmark covers both checks.

## Out of scope (rest of S15-2, follow-ups in TASKS.md)

- **IEC 61400-12-1 filter presets**: air-density normalisation of wind speed needs air
  pressure beside the temperature this spec adds, sector exclusion needs a wind direction
  series, and a status filter needs a status series in the group; a turbine group has none of
  those members yet.
- **Event-log correlation**: matching an icing or stoppage episode against a turbine's event
  or status log needs a status member in the group.
- **Implausible min/max/std**: the statistics rule of catalogue check 30 needs a signal's
  minimum, maximum and standard deviation as series of their own (ADR-0023).
- No real Kelmarsh or Penmanshiel record is in the build environment: the tests are synthetic
  with that shape (ten-minute data, a cubic curve, a week to a fortnight).
