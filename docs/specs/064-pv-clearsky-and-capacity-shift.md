# Spec 064 — Checks 31 and 32: clear-sky and daily insolation limits, and capacity data shifts

Sprint 15, story S15-1 (first part). Depends on: spec 043 (solar position, Haurwitz clear-sky
GHI, location in series metadata, ADR-0022) and spec 044 (power units, `ac_capacity`,
ADR-0023). Packages: `core/tabayyun-core` (`checks/clearsky.rs`, `checks/capacity_shift.rs`,
`registry.rs`), `core/tabayyun-py`, `docs/`.

## Goal

A PV plant's global horizontal irradiance is judged against the sky: no sample may rise far
above the Haurwitz clear-sky model and no solar day may receive much less or much more energy
than the clear-sky day would give. A PV power series is watched for a lasting step in its
daily peak, as a changed capacity data set, a re-rated inverter or a swapped sensor makes. Two
new single-series checks, 31 and 32, make both findings.

## User story

As a PV performance engineer I see days whose irradiance cannot be right and the day a plant's
power data shifted by a step, so that I do not compute performance ratios from a sensor that
under-reads or compare two halves of a record that do not describe the same plant.

## Interface

### `energy.pv.clearsky` (check 31; single series; validity, high)

| Param | Default | Meaning |
|---|---|---|
| `csi_max` | `1.10` | largest clear-sky index (measured GHI over the clear-sky GHI) a sample may have at zenith below `zenith_max` |
| `zenith_max` | `80` | degrees; the clear-sky index is judged only below this zenith |
| `min_duration` | `"30m"` | shortest episode of samples above `csi_max`; empty: one sample |
| `insolation_min` | `0.4` | smallest daily measured over clear-sky insolation |
| `insolation_max` | `1.25` | largest |
| `min_coverage` | `0.8` | share of the solar day's expected daylight samples a judged day needs |
| `severity` | `high` | |

Runs on series in W/m² (any spelling the irradiance limits accept); others are skipped with
"not an irradiance series". Only global horizontal irradiance is judged: a series whose
`irradiance_component` metadata is `dni`, `dhi` or `poa` is skipped with "only global
horizontal irradiance is judged". Without a location the check is skipped as missing metadata
(`latitude`).

The clear-sky model is the Haurwitz GHI of `solar.rs`, the one the clear-sky index metric of
check 27 uses.

Rules:

- `clearsky_exceedance`: a usable sample with zenith below `zenith_max` whose measured GHI
  over the clear-sky GHI exceeds `csi_max`. The clear-sky GHI of a sample is the mean of the
  model over the expected interval that holds it: the larger of the mean over `[t, t +
  interval)` and the mean over `[t − interval, t)` (midpoint rule over four sub-steps each).
  A sample that is the mean of the model over its interval — labelled at its start or at its
  end, as SCADA 15-minute means and NSRDB hourly records are — is therefore not above the
  model for the sun's movement within the interval. Samples of one rule that follow each other at the
  expected interval form an episode of at least `min_duration`; each episode is one finding
  with the worst (largest) ratio. Evidence: `rule`, `samples`, `worst_value`, `worst_clearsky`
  (the model's GHI over the worst sample's interval), `worst_ratio`, `limit`, `worst_ts`,
  `zenith_at_worst`, `latitude`, `longitude`.
- `insolation_low`, `insolation_high`: on the solar days of the site (UTC days shifted by
  `longitude / 15` hours, as check 28 and 29), the measured insolation is the sum of usable
  GHI samples with the sun above the horizon (zenith below 90°) times their spacing — the
  time to the next usable sample, at most the expected interval — in Wh/m²; the clear-sky
  insolation is the same sum of the Haurwitz model over the expected interval grid positions
  of the day that hold a usable daylight sample (positions of the expected interval from the
  start of the solar day; those with the sun above the horizon at the grid point). A day
  with a gap is compared with the clean sky of the energy it covers. The coverage of the day is the number of expected daylight
  positions that hold a usable daylight sample over the expected daylight positions: a
  sample counts for the position it falls in (a position is a daylight one by its grid
  point), so sampling finer than the expected interval
  fills a position once and two observed hours of a day with hourly positions give a
  coverage of two hours, not one. A day is judged when its coverage is at least
  `min_coverage` and the clear-sky insolation of its occupied positions is above 0; a judged day whose ratio of
  measured to clear-sky insolation is below `insolation_min` or above `insolation_max` is
  flagged.
  Consecutive flagged solar days give one finding over those days: `rule` (`insolation_low`,
  `insolation_high`), `days`, `worst_ratio` (the smallest ratio for low, the largest for
  high), `worst_day` (start of the worst solar day), `worst_measured`, `worst_clearsky`
  (Wh/m² of the worst day), `limit`, `from`, `to`, `latitude`, `longitude`.

Metrics per solar day: `daylight_coverage` (for every solar day between the first and the
last day of the frame that has expected daylight positions, 0 for a solar day without a
sample; a day without samples is tested for daylight at the grid point nearest its middle,
not integrated over its grid) and `insolation_ratio` (for every judged day).

Without an expected interval in the range 1 second to 60 minutes the check gives no output.

### `energy.pv.capacity_shift` (check 32; single series; consistency, medium)

| Param | Default | Meaning |
|---|---|---|
| `min_days` | `7` | days a step needs on each side; a level is taken over `2 × min_days` days |
| `min_change` | `0.10` | smallest relative change of the daily peak share reported |
| `severity` | `medium` | |

Runs on series in a unit of power (`W`, `kW`, `MW`, `GW`); others are skipped with "not a
power series". Without `ac_capacity` in the metadata it is skipped as missing metadata
(`ac_capacity`).

Days are solar days of the site with a location, else UTC days. For every day with at least
one usable sample (quality good, uncertain or estimated; `bad` is left out) its peak is the
largest such value and its peak share is the peak over `ac_capacity`. A day whose peak is not
above 0 is not judged (an outage is no capacity shift).

A step is searched by binary segmentation of the ordered judged days: at each cut (at least
`min_days` judged days on each side) the level of the `2 × min_days` judged days before and of
the `2 × min_days` judged days after, clipped to the segment, are compared. The level of a
side is its nearest-rank 80 % upper quantile (rank `ceil(0.8 × n)`): clear days set a plant's
ceiling and cloudy days only pull days below it, so a cloudy week at the cut — or a single
cloudy day that happens to sit above the new level — does not lower the level of a lasting
change. A cut counts when the lower of the two levels lasts: the old ceiling is no longer
reached, so the nearest-rank 90 % upper quantile (rank `ceil(0.9 × n)`) of the `2 × min_days`
judged days on its own side of the cut — the days after the cut when the series dropped, the
days before it when it rose — lies at or below the midpoint of the two levels (at most one of
fourteen days may still reach above it), and that lower side (the new plateau after a drop,
the old one before a rise) holds the full `2 × min_days` judged days inside the segment:
the other side needs only `min_days` judged days. A cut whose lower side is clipped shorter
is no step, so a cloudy week at the end of the record, or a changed plateau shorter than the
fortnight at its start or end, gives no finding: a drop appears once its new level has
lasted the fortnight, a rise once the old level had lasted the fortnight before it.
Scattered cloudy days pull single days down and leave the ceiling of the fortnight up, so
ordinary cloudy weather in a steady plant is neither a step down nor one back up; a changed
plateau of two `min_days` weeks or more counts between steady stretches of at least
`2 × min_days` days. A cut whose absolute change is below `min_change` is no candidate (as
the level before, `before`). Among
the cuts whose absolute relative change is within 2 % of the largest, the day of the step is
the one with the fewest judged days on the wrong side of the midpoint counted in its two
`2 × min_days` neighbourhoods (for a drop: a left day at or below the midpoint, a right day
above it; the opposite for a rise) — noise moves the quantile of a fortnight by less than a
percent of the change, not the day the plateau changes, while a cut a few days into the
plateau has a different change (a cloudy day above the new level in its window lifts that
side's level and lowers its change). Equal cuts go to the
windows whose values sit closest to their levels, then to the larger change; the halves on
both sides of the kept cut are searched in turn.
Each step is one finding whose window runs from the start of the first judged day after the
cut to the end of the segment the cut was found in. Evidence: `rule` (`capacity_shift`),
`before`, `after` (level peak share), `change_pct` (relative change in percent, signed),
`limit_pct`, `ac_capacity`, `capacity_before`, `capacity_after` (`before` and `after` times
the capacity, in the series' unit), `day_of_change` (start of the first judged day after the
cut), `days_before`, `days_after`, `from`, `to`.

Metric per day with data: `peak_share` (at its solar-day start). Fewer than `2 × min_days`
judged days give no findings; the metrics stay. `days_before` and `days_after` in the
evidence are the `min_days` parameter.

Registration: both ids are in `builtin_ids` after `energy.pv.clipping`, in `build` and
`defaults`; the core catalogue has 36 ids (28 series, 8 group).

## Behaviour

1. Check 31: unit, component and location are checked in that order; an unknown component
   word is refused when the suite is saved, as the other energy checks refuse their
   parameters.
2. A sample of the clear-sky exceedance rule counts when it is usable (quality good or
   estimated, as in the other checks of the pack) and its zenith is below `zenith_max`; the
   model's GHI is positive there. Its clear-sky GHI is the mean of the model over the
   expected interval as described above, so a sample that passes or is missing ends an
   episode and an interval mean of the model itself does not start one.
3. Daily insolation: samples of a solar day are those whose timestamp is on that day; the
   measured sum only takes usable samples with the sun above the horizon. The expected grid
   starts at the start of the solar day and steps by the expected interval; positions with the
   sun above the horizon at their grid point count as expected daylight and carry the model's
   GHI; the clear-sky insolation sums that GHI over the positions that hold a usable daylight
   sample.
4. Metric values are written for every day that has the datum; a day not judged has no
   `insolation_ratio`.
5. Check 32: the level of a side of a cut is the nearest-rank 80 % upper quantile (rank
   `ceil(0.8 × n)`) of the `2 × min_days` judged days on that side of the cut (clipped to the
   segment). A cut whose level before is 0 or below is not a step, and a cut whose absolute
   change is below `min_change` is no candidate; the lower level lasts when the nearest-rank
   90 % upper quantile (rank `ceil(0.9 × n)`) of the `2 × min_days` judged days on its side
   of the cut (after it for a drop, before it for a rise) lies at or below the midpoint of
   the two levels — at most one of fourteen days may still reach above it — and that side
   holds the full `2 × min_days` judged days inside the segment (a clipped lower side is no
   step). Among the candidates within 2 % of the largest change the one with the fewest days on
   the wrong side of the midpoint is the step.
6. Both checks put `ctx.window.overlap_fraction` into `score_impact` and use the normalized
   frame (sorted, duplicates removed, NaN kept).

## Acceptance criteria

- [x] Clear-sky GHI at a synthetic site passes check 31 (no findings; `insolation_ratio`
      near 1 and `daylight_coverage` 1 for clear days).
- [x] GHI at 1.5 times the clear-sky model for an hour gives one `clearsky_exceedance` high
      finding with the worst sample and `worst_ratio`; 1.05 times does not; 30 minutes by
      default, 20 minutes not.
- [x] A day whose irradiance is 25 % of the clear-sky day gives `insolation_low` over that
      day, with `worst_ratio` near 0.25; a day at 1.4 times gives `insolation_high`;
      three such days in a row are one finding with `days` 3.
- [x] A day with fewer than 80 % of its expected daylight samples is not judged (no
      `insolation_ratio`, no finding) but has its `daylight_coverage` metric; a clear-sky day
      with 17 % of its daylight samples missing around noon has a coverage of 0.83, is judged
      and has an `insolation_ratio` near 1 (the sky of the positions it covers, not 0.7).
- [x] Clear-sky means of the model over 15-minute and hourly intervals, labelled at the
      start or at the end of each interval, give no `clearsky_exceedance` and daily ratios
      near 1; the same series at 1.5 times the model is reported with `worst_ratio` near 1.5.
- [x] DNI, DHI and POA series are skipped with their reason; kW and no location are skipped
      or reported as missing metadata; a site at longitude 150°E gives the same solar days as
      one at 0° for the same local curves.
- [x] A power series at 90 % of capacity every day passes check 32; a step from 90 % to 60 %
      on one day gives one `capacity_shift` finding with `change_pct` near −33 and
      `day_of_change` at that day; a step back later gives two findings.
- [x] A single cloudy day does not trigger check 32; a day with zero peak does not; a cloudy
      spell of four to twelve days inside a steady plant gives no finding, while a real step
      after such a spell still gives one; a changed plateau of two `min_days` weeks (14 days)
      between two long steady stretches (14 and 14 days) gives both steps — down and back up —
      and the same plateau at the end of the record gives one, while a ten-day lower plateau
      gives none (a ten-day raised plateau gives both, its lower side being the steady
      stretch around it); fewer than `2 × min_days` days give no
      finding but `peak_share` metrics; a kW series and a series without `ac_capacity` are
      skipped or missing.
- [x] A cloudy week at the end of the record gives no finding, and the mirror at its start
      (eight low days before a steady stretch) none either; a plateau of eight, ten or twelve
      days at the end gives no finding while fourteen days give one, and thirteen give one a
      day early (the fortnight after the day before its first low day holds the one day above
      the midpoint the 90 % quantile tolerates).
- [x] Scattered cloudy days: a steady plant at 90 % of capacity over 90 days gives no step in
      50 seeded series each at 20 % and 30 % cloudy days (the old counting rule took 54 of
      500 series at 30 %); a 0.9 → 0.6 step at day 30 of 60 with 20 % cloudy days gives one
      finding per series with the change of the two clear-day levels, the exact day in most
      series and never more than five days off. In 500 seeded series each at 20 % and 30 %
      cloudy days the step reports the clear-day levels 0.9 and 0.6 (change −33.33 %) in
      every series (the level is the 80 % quantile of the fortnight on each side), the exact
      day in more than 300 of 500 and never more than eight days off; with an overcast week
      at the cut both the drop and its mirror rise report the clear-day levels.
- [x] Coverage counts the expected positions a day holds: an hourly interval with one-minute
      samples in two daylight hours gives a coverage of 2 positions (not one) and no finding,
      while a half-hour series over a whole day gives 1; a day 28 years into the gap between
      two days of data still has `daylight_coverage` 0, and two one-second bursts 2,000 days
      apart run without integrating the empty days in between.
- [x] The registry lists both ids; the bindings' catalogue count is 36 (28 series, 8 group);
      the API accepts both ids in a suite and refuses invalid parameters.
- [x] Catalogue rows 31 and 32 are ✅ with params, evidence and metrics; TASKS.md, CHANGELOG
      and `docs/roadmap/roadmap.md` name the spec.
- [x] Measured on a public PV dataset or the reason it could not be fetched from the build
      environment is recorded below.

## Measurement

No public dataset was fetched in the build environment: PVDAQ (OEDI data lake) is a
multi-GB download and the environment of this session has no copy of it; all tests here are
synthetic (a clear-sky site at 48.137°N, 11.575°E and a sine-curve plant of 100 kW). The
defaults are the pvanalytics values (`clearsky_limits(csi_max=1.1)`, `daily_insolation_limits(0.4,
1.25)`) and are not tuned against measured plant data. Measuring system 4 of PVDAQ, as specs
043 and 044 did, remains an open task of S15-1.

## Test cases

Core: `checks::clearsky::tests`, `checks::capacity_shift::tests` (one test per criterion,
`bad_params_are_invalid`, registry), `registry::tests` catalogue counts. Bindings:
`test_check_catalogue_and_validate_configs` (counts) and
`test_spec_064_clearsky_and_capacity_shift_runs` (a run of each check and a bad parameter of
each). API: `test_suites_api` refuses a bad parameter of each id.

## Out of scope

- Soiling and pyranometer drift against a reference irradiance series, and the sensitivity of
  a performance ratio to gaps (the rest of S15-1): both need a reference series beside the
  plant's own — an irradiance reference group kind — and belong in a second spec.
- A turbidity-aware clear-sky model (Bird/Hoyt or an Ineichen–Perez fit on the site's own
  best days): the Haurwitz model stays, as in check 27.
- A repair for `capacity_shift`: triage decides (accept the new baseline or split the
  record); no repair operation is offered.
- Seed scenarios in `deploy/examples/seed.py` for both ids: follow-up in TASKS.md.
