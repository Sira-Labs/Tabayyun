# Spec 043 — Checks 27 and 28: irradiance limits and time shift

Sprint 12, story S12-4. Depends on: spec 008 (groups, cross checks), spec 042 and ADR-0021
(the pattern of a check in two parts and of a new group kind), ADR-0013 (evidence keys),
ADR-0022 (location, irradiance groups; written with this spec). Packages: `core/tabayyun-core`
(`solar.rs`, `frame.rs`, `cross.rs`, `registry.rs`, `checks/`), `core/tabayyun-py`,
`core/tabayyun-cli`, `api/` (series metadata, group kinds, migration 0026, tests),
`deploy/examples/`, `docs/`.

## Goal

Irradiance and PV power are checked against the sun. With a site's latitude and longitude the
core computes the solar position; check 27 flags irradiance that is physically impossible,
extremely rare, or not zero at night, and, where a site measures several components, sums
that do not agree; check 28 finds stretches in which a series' daily curve is shifted in time
against the sun, as a wrong time zone or daylight-saving timestamps make it.

## User story

As a PV performance engineer (persona in `01-product-vision.md`) I see which irradiance
values cannot be true and from when to when a plant's timestamps are an hour off, so that I
do not compute performance ratios from them.

## Interface

### Location

`SeriesMeta.latitude`, `SeriesMeta.longitude`: optional `f64` degrees (north, east positive;
−90..90, −180..180), both or neither. API: keys `latitude` and `longitude` of a series'
`metadata` object; a write with one of them missing, not a number or out of range is `422`
naming the key. They are passed to the core for every run.

### Solar position (`core/tabayyun-core/src/solar.rs`, pure)

`position(ts_ns, lat, lon) -> SolarPosition { cos_zenith, zenith_deg, extraterrestrial }`
(`extraterrestrial` = Sa, the solar constant 1361 W/m² corrected for the earth–sun distance);
`solar_noon(day_ts_ns, lon) -> ts_ns` (equation of time). Accuracy: zenith within 0.05° of
reference values for 2000–2040 (test table in the module, values from the NOAA solar
calculator's algorithm).

### `energy.pv.irradiance_limits` (single series; validity, high)

| Param | Default | Meaning |
|---|---|---|
| `component` | `"ghi"` | which component the series is: `ghi`, `dni`, `dhi` |
| `night_zenith` | `95` | zenith (degrees) above which it is night |
| `night_max` | `6` | largest absolute value at night, W/m² |
| `rare` | `true` | also report the extremely-rare tier (severity low) |
| `min_duration` | `""` | shortest episode; empty: one sample |
| `severity` | `high` | of the physically-possible tier and of night values |

Runs on series with unit `W/m2` (also `W/m²`, `W m-2`, `W·m-2`, any case); others are
skipped with "not an irradiance series". Without location: skipped as missing metadata
(`latitude`).

Limits, with μ0 = max(cos Z, 0) (BSRN QC V2, Long & Dutton):

| Component | Physically possible | Extremely rare | Minimum (possible / rare) |
|---|---|---|---|
| GHI | Sa·1.5·μ0^1.2 + 100 | Sa·1.2·μ0^1.2 + 50 | −4 / −2 |
| DHI | Sa·0.95·μ0^1.2 + 50 | Sa·0.75·μ0^1.2 + 30 | −4 / −2 |
| DNI | Sa | Sa·0.95·μ0^0.2 + 10 | −4 / −2 |

Evidence: `rule` (`possible_max`, `possible_min`, `rare_max`, `rare_min`, `night`),
`component`, `samples`, `worst_value`, `worst_limit`, `worst_ts`, `zenith_at_worst`,
`latitude`, `longitude`. Metrics per UTC day: `limit_violations` (possible tier),
`clearsky_index_max` (largest GHI over the Haurwitz clear-sky GHI at zenith < 80°; GHI only).

### `energy.pv.irradiance_consistency` (cross check, kind `irradiance`; consistency, medium)

Group kind `irradiance`: roles `ghi` (exactly 1), `dni` (0 or 1), `dhi` (0 or 1), at least
two members; the GHI member's location is the group's.

| Param | Default | Meaning |
|---|---|---|
| `sum_tolerance` | `0.08` | allowed deviation of GHI/(DNI·cos Z + DHI) from 1 at zenith < 75° |
| `sum_tolerance_low_sun` | `0.15` | the same at 75° ≤ zenith < 93° |
| `diffuse_ratio_max` | `1.05` | largest DHI/GHI at zenith < 75° |
| `diffuse_ratio_max_low_sun` | `1.10` | the same at 75° ≤ zenith < 93° |
| `min_irradiance` | `50` | both rules only where GHI (and the component sum) is above this, W/m² |
| `min_duration` | `"30m"` | shortest episode |
| `severity` | `medium` | |

The sum rule needs all three members, the diffuse rule GHI and DHI. Evidence: the group's
base keys, `rule` (`component_sum`, `diffuse_ratio`), `samples`, `worst_ratio`, `limit`,
`worst_ts`, `zenith_at_worst`. Finding on the GHI series.

### `energy.pv.time_shift` (single series; integrity, critical)

| Param | Default | Meaning |
|---|---|---|
| `shift_min` | `"15m"` | smallest offset of a stretch that is reported |
| `zscore_cutoff` | `2` | days whose offset is further than this from the 15-day rolling median (robust z) are left out |
| `threshold` | `0.05` | share of a day's maximum above which it is daylight |
| `min_days` | `5` | shortest stretch |
| `penalty` | `3` | changepoint penalty, in units of σ̂²·ln(n) |
| `severity` | `critical` | |

Runs on series with a location and unit of power or irradiance (`W`, `kW`, `MW`, `GW`,
`W/m2` and its spellings); others are skipped ("not a PV or irradiance series", or missing
metadata).

Evidence: `offset_minutes` (median of the stretch), `days`, `from`, `to`, `pattern`
(`dst`, `time_zone`, `other`), `shift_min_minutes`, `latitude`, `longitude`,
`days_judged`, `days_left_out`. Metric per day: `solar_noon_offset_minutes`.

## Behaviour

Check 27:

1. For each usable sample the solar position at its timestamp gives Sa and μ0. A value above
   the physically possible maximum or below the minimum is flagged in the possible tier;
   otherwise, with `rare`, one outside the extremely-rare limits in the rare tier (severity
   low). At zenith above `night_zenith` a value whose absolute value exceeds `night_max` is
   flagged as `night` instead of by the limits.
2. Flagged samples of one rule that follow each other at the expected interval form an
   episode (at least `min_duration`); each gives a finding with the worst sample.
3. Consistency (27b): on the grid of the group, at each bin where the needed members have
   values and the conditions hold (zenith band, `min_irradiance`), the ratio is compared with
   its limit; episodes of at least `min_duration` give findings. Runs are not joined across
   bins that pass.

Check 28:

4. Days are solar days of the site: UTC days shifted by `longitude / 15` hours. A day is
   judged when it has an expected interval of at most 30 minutes, at least 90 % of its
   daylight samples, and a maximum above 0.
5. The day's daylight is from the first to the last sample above `threshold` × its maximum,
   each edge interpolated linearly to the crossing; its midpoint minus the modelled solar
   noon is the day's offset in minutes.
6. Days outside `zscore_cutoff` are left out. On the remaining offsets, changepoints are
   found by PELT with the cost "sum of squared deviations from the segment's mean" and the
   penalty `penalty × σ̂² × ln(n)` (σ̂ from the median absolute first difference), segments of
   at least `min_days` days. Fewer than `2 × min_days` judged days: no output.
7. A segment whose median offset is at least `shift_min` in absolute value gives one finding
   over its days. `pattern` is `dst` when the offset is within 15 minutes of ±60 and the
   segment is between 120 and 250 days long with an unshifted segment before or after it;
   `time_zone` when it is within 10 minutes of a non-zero multiple of 30 minutes and not
   `dst`; else `other`. The summary names the offset, the span and the pattern in plain words.

Registration:

8. The three ids are in the registry, the catalogue (30 ids: 24 series, 6 group) and the
   default configs. `irradiance` groups run only check 27b. The API takes the kind and roles
   (migration 0026, with the downgrade rule of 0025).

## Acceptance criteria

- [ ] Solar position matches the reference table within 0.05° and solar noon within 30 s.
- [ ] Clear-sky GHI, DNI and DHI of a synthetic site pass; GHI above the possible limit for
      an hour gives one high finding with the worst sample; a value between the tiers gives a
      low finding, and none with `rare: false`; −5 W/m² gives `possible_min`.
- [ ] 40 W/m² at night gives `night`; 5 W/m² does not.
- [ ] A series in kW or without location is skipped with its reason.
- [ ] A consistent GHI/DNI/DHI group passes; DHI scaled by 1.3 for two hours gives
      `component_sum` (and `diffuse_ratio` where DHI exceeds GHI); below 50 W/m² nothing; a
      group without DNI runs the diffuse rule only.
- [ ] A PV curve with timestamps one hour late from day 100 to day 300 of a year gives one
      critical finding over that span with `offset_minutes` near 60 and `pattern: dst`; a
      whole series two hours off gives `time_zone`; an unshifted series gives none; cloudy
      days (noise on the curve's edges) do not split the stretch.
- [ ] A site at longitude 150°E and one at 120°W give the same results as one at 0° for the
      same local curves (solar days).
- [ ] API: `latitude`/`longitude` are validated on write and reach the core; an irradiance
      group is created and run; migration 0026 up and down; catalogue count 30.
- [ ] `deploy/examples/seed.py` has scenarios for the three ids.
- [ ] Catalogue rows 27, 27b and 28 marked ✅ with params and evidence keys.
- [ ] Measured on a public PV dataset (PVDAQ or the nearest reachable one) with the result
      recorded below, or the reason it could not be fetched from the build environment.

## Test cases

Core: `solar::tests` (reference table, noon, symmetry), `checks::irradiance_limits::tests`,
`checks::irradiance_consistency::tests`, `checks::time_shift::tests` (one test per criterion,
`bad_params_are_invalid`, registry), `cross::tests` (kind validation), `frame` (location
both-or-neither). Bindings: catalogue counts, a run with location in the metas. CLI:
`check_multi` with an irradiance group. API (`api/tests/db/`): series metadata validation,
groups, dataset run with an irradiance group, `test_migrations.py::test_0026_…`, counts.

## Out of scope

- A turbidity-aware clear-sky model and a finding on the clear-sky index: the metric is
  written; the finding comes with S12-5 or later.
- The DST calendar of a named time zone (the pattern is recognised by size and length, not
  by dates), and shifting the data back: a repair, S14-2.
- Location on assets and a map in the browser: with the asset model.
- Tilted-plane irradiance (POA) limits.
