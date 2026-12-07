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
`SeriesMeta.irradiance_component` (`ghi`, `dni`, `dhi`, `poa`; metadata key
`irradiance_component`, validated the same way) says which component an irradiance series is.

### Solar position (`core/tabayyun-core/src/solar.rs`, pure)

`position(ts_ns, lat, lon) -> SolarPosition { cos_zenith, zenith_deg, extraterrestrial }`
(`extraterrestrial` = Sa, the solar constant 1361 W/m² corrected for the earth–sun distance);
`solar_noon(day_ts_ns, lon) -> ts_ns` (equation of time). The algorithm
is the NOAA solar calculator's (Meeus); it gives the geometric zenith, without refraction.
Accuracy: zenith within 0.05° of reference values for 2000–2040. The reference values (test
table in the module) are independent of the algorithm: they come from pvlib's implementation
of NREL's SPA.

### `energy.pv.irradiance_limits` (single series; validity, high)

| Param | Default | Meaning |
|---|---|---|
| `component` | null | which component the series is: `ghi`, `dni`, `dhi`; null: the series' `irradiance_component`, else `ghi` |
| `night_zenith` | `95` | zenith (degrees) above which it is night |
| `night_max` | `6` | largest absolute value at night, W/m² |
| `rare` | `false` | also report the extremely-rare tier (severity low) |
| `min_duration` | `"30m"` | shortest episode; empty: one sample |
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
| `sum_tolerance` | `0.08` | allowed deviation of GHI/(DNI·max(cos Z, 0) + DHI) from 1 at zenith < 75° (the direct term is 0 with the sun below the horizon) |
| `sum_tolerance_low_sun` | `0.15` | the same at 75° ≤ zenith < 93° |
| `diffuse_ratio_max` | `1.05` | largest DHI/GHI at zenith < 75° |
| `diffuse_ratio_max_low_sun` | `1.10` | the same at 75° ≤ zenith < 93° |
| `min_irradiance` | `50` | both rules only where GHI is above this, W/m²; `component_sum` also needs the component sum above it (the diffuse rule does not) |
| `min_duration` | `"30m"` | shortest episode |
| `severity` | `medium` | |

The sum rule needs all three members, the diffuse rule GHI and DHI. Evidence: the group's
base keys, `rule` (`component_sum`, `diffuse_ratio`), `samples`, `worst_ratio`, `limit`,
`worst_ts`, `zenith_at_worst`. Finding on the GHI series.

### `energy.pv.time_shift` (single series; integrity, critical)

| Param | Default | Meaning |
|---|---|---|
| `shift_min` | `"30m"` | smallest offset of a stretch that is reported |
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
   bins that pass. The component sum is DNI·max(cos Z, 0) + DHI.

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
   `time_zone` when it is at least 45 minutes and not `dst`; else `other`. The summary names the offset, the span and the pattern in plain words.

Registration:

8. The three ids are in the registry, the catalogue (30 ids: 24 series, 6 group) and the
   default configs. `irradiance` groups run only check 27b. The API takes the kind and roles
   (migration 0026, with the downgrade rule of 0025).

## Acceptance criteria

- [x] Solar position matches the reference table within 0.05° and solar noon within 30 s.
- [x] Clear-sky GHI, DNI and DHI of a synthetic site pass; GHI above the possible limit for
      an hour gives one high finding with the worst sample; a value between the tiers gives a
      low finding, and none with `rare: false`; −5 W/m² gives `possible_min`.
- [x] 40 W/m² at night gives `night`; 5 W/m² does not.
- [x] A series in kW or without location is skipped with its reason.
- [x] A consistent GHI/DNI/DHI group passes; DHI scaled by 1.3 for two hours gives
      `component_sum` (and `diffuse_ratio` where DHI exceeds GHI); below 50 W/m² nothing; a
      group without DNI runs the diffuse rule only.
- [x] A PV curve with timestamps one hour late from day 100 to day 300 of a year gives one
      critical finding over that span with `offset_minutes` near 60 and `pattern: dst`; a
      whole series two hours off gives `time_zone`; an unshifted series gives none; cloudy
      days (noise on the curve's edges) do not split the stretch.
- [x] A site at longitude 150°E and one at 120°W give the same results as one at 0° for the
      same local curves (solar days).
- [x] API: `latitude`/`longitude` are validated on write and reach the core; an irradiance
      group is created and run; migration 0026 up and down; catalogue count 30.
- [x] `deploy/examples/seed.py` has scenarios for the three ids.
- [x] Catalogue rows 27, 27b and 28 marked ✅ with params and evidence keys.
- [x] Measured on a public PV dataset (PVDAQ or the nearest reachable one) with the result
      recorded below, or the reason it could not be fetched from the build environment.

## Test cases

Core: `solar::tests` (reference table, noon, symmetry), `checks::irradiance_limits::tests`,
`checks::irradiance_consistency::tests`, `checks::time_shift::tests` (one test per criterion,
`bad_params_are_invalid`, registry), `cross::tests` (kind validation), `frame` (location
both-or-neither). Bindings: catalogue counts, a run with location in the metas. CLI:
`check_multi` with an irradiance group. API (`api/tests/db/`): series metadata validation,
groups, dataset run with an irradiance group, `test_migrations.py::test_0026_…`, counts.

## Measurement (PVDAQ system 4, NREL Golden CO, 2015; 6 Dec 2026)

One-minute `ac_power` and `poa_irradiance` of PVDAQ system 4 (39.7406°N, 105.1774°W, 40° fixed
tilt; OEDI data lake, 365 files, 525,600 rows), fetched into a scratch directory and run
through the release CLI (`check-multi`, 0.5 s for both series). Nothing of it is in the
repository. Timestamps are local standard time; they were converted to UTC for the first run
and read as UTC unchanged for the second (a true error of −420 minutes).

| Run | Series | Days judged | Findings of check 28 |
|---|---|---|---|
| correct UTC | `ac_power` | 349 of 365 | none (median offset −10.4 min) |
| correct UTC | `poa` | 365 | one: −30.9 min over 5 days, `other` |
| local time as UTC | `ac_power` | 109 | three, all `time_zone`: −439 min / 56 days, −406 / 238, −437 / 64 |
| local time as UTC | `poa` | 101 | two, both `time_zone`: −438 / 61 days, −434 / 290 |

What it showed, and what was changed for it:

- The site's curve is 10 to 20 minutes early all year (the evening is shaded), so the
  catalogue's `shift_min` of 15 minutes reported a correctly stamped plant (two findings on
  `ac_power`, four on `poa`). The default is 30 minutes.
- A wrong time zone is found and named, but in pieces: the summer segment's median is 33
  minutes from its neighbours', and most summer days are not judged because the shifted
  curve crosses the ends of the solar day.
- Plane-of-array irradiance judged with the limits of GHI gave 13,691 findings with the
  first defaults (a pyranometer's night offset between −2 and −4.2 W/m², and a tilted plane
  above horizontal limits). A series marked `poa` is now skipped; `min_duration` is 30
  minutes and the rare tier is off by default (421 findings when the same series is forced
  to `ghi`).
- Check 27b and check 27 on true GHI were not measured: PVDAQ has no horizontal components,
  and NREL's MIDC station data could not be reached from the build environment.

## Implementation edits

- **The component of an irradiance series comes from its metadata** (`irradiance_component`),
  not only from the check's parameter: a suite is shared by series of several components,
  and a DNI series judged as GHI gave false findings in the demo. An explicit parameter
  wins, also over `poa`.
- **Defaults after the measurement:** `shift_min` 30 minutes (catalogue: 15), `min_duration`
  of the limits 30 minutes, `rare` off; `time_zone` is any shifted stretch of 45 minutes or
  more that is not `dst`.
- **The solar position's reference table is from pvlib 0.16.1** (NREL SPA), computed outside
  the repository; the implementation is the NOAA/Meeus algorithm. Worst zenith deviation
  below 0.02°, noon within 30 s.
- **The downgrade of 0025 was changed with 0026:** both now count the rows the older checks
  cannot hold, whichever kind they are, so a downgrade through both works with only one of
  the new kinds present.
- **The API validates location and component on `PATCH`.** Stored values are not trusted
  when a run starts, and the two keys differ in what follows: a stored location that would
  be refused today (also an integer too large for a float) is ignored, and checks 27, 27b and
  28 skip as missing metadata (`latitude`); a stored `irradiance_component` that is no valid
  word is ignored, and the series is then judged as `ghi`, the default.
- **A finding's affected fraction is its part inside the run's window** (review of #143):
  checks 27, 27b and 28 use the window's overlap with the finding, as the older checks do.
  The three metering checks of spec 042 (25, 26, 26b) were changed the same way, so the six
  agree.
- **Check 27b needs its members in W/m²:** when a member a rule uses (GHI, DHI, and DNI when
  it has data) has another unit or none, the check is skipped for the group with the reason
  "<name> is in <unit>, not W/m²"; nothing is converted.
- **Optional members:** `dni` and `dhi` of an irradiance group and `register` and `reactive`
  of a metering group may be without data; the group then runs, and only the rules that
  need the member do not (`SeriesGroup::is_optional`). A group is skipped, as before, when a
  required member (GHI, the interval series, any member of the other kinds) has no data.
- **A relative downgrade target** (`-24`, `head-24`) is resolved to the revision it ends at
  (`env.py`, `migrate.effective_destination`) before 0025 and 0026 decide whether the
  tables go, so it is refused or let through like the absolute target.
- **Check 27:** the skip order is unit, plane of array, location; the limits also apply at
  night to values inside `night_max`; a sample flagged by another rule ends an episode; the
  whole frame is judged; `limit_violations` counts the possible tier.
- **Check 27b:** a bin's solar position is that of its start; GHI with DNI alone gives no
  output; the tests use skies with 40 % and 90 % diffuse share, because scaling the diffuse
  part of a clear sky moves the sum by too little.
- **Check 28:** neighbouring shifted segments join when their medians differ by less than
  `shift_min`; scatter has a floor of one minute; a day needs a dark sample before and after
  its daylight; a positive offset means late; fewer than `2 × min_days` judged days give no
  output, metrics included.
- **Known limits of check 28:** a stretch shorter than about 8 days is removed by the outlier
  rule; a stretch at the series' ends is shortened by up to a week; a shift large enough to
  move the curve across the solar day's ends leaves most days unjudged.
- **The seed's 3000 W/m² hour gives two findings** (limits and component sum); both are the
  planted fault.
- **Left alone:** the compare page offers its residual for an irradiance group of two; the
  CLI's `check` has no location flags (`check-multi --metas` carries it).

## Out of scope

- A turbidity-aware clear-sky model and a finding on the clear-sky index: the metric is
  written; the finding comes with S12-5 or later.
- The DST calendar of a named time zone (the pattern is recognised by size and length, not
  by dates), and shifting the data back: a repair, S14-2.
- Location on assets and a map in the browser: with the asset model.
- Tilted-plane irradiance (POA) limits.
