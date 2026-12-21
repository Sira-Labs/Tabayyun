# Spec 069 — IEC 61400-12-1 filter presets for the turbine power curve

Sprint 15, story S15-2 (rest, first part). Depends on: spec 044 (turbine groups, ADR-0023),
spec 065 (the optional `temperature` role) and the power-curve bins of check 30. Packages:
`core/tabayyun-core` (`checks/power_curve_outlier.rs`, `cross.rs`), `core/tabayyun-py`,
`api/` (roles `air_pressure`, `wind_direction`, `status`, migration 0034), `docs/`.

## Goal

Wind turbine data is filtered before a power curve is built, as IEC 61400-12-1 prescribes:
wind speeds are normalised to a reference air density (from temperature and air pressure), a
wake-affected wind-direction sector is left out, and only samples whose status code says
normal operation count. Check 30 (`energy.wind.power_curve_outlier`) can now build the
turbine's own curve on such filtered data, so that a wake reading is not reported as off the
curve and a turbine at altitude is compared at its real wind speed.

## User story

As a wind performance engineer I switch on the IEC filter of a turbine's power-curve check
and give the filter the turbine's reference density, wake sector and normal status codes, so
that the curve is built from normal-operation points at the reference air density and an
off-curve reading in the wake sector is not a finding.

## Interface

### Group members (kind `turbine`; all optional, at most one each, new in this spec)

| Role | Unit | Meaning |
|---|---|---|
| `air_pressure` | Pa, hPa, mbar, kPa | air pressure at hub height; converted to Pa |
| `wind_direction` | `°`, `deg`, `degree`, `degrees` | wind direction, degrees from north; taken mod 360 |
| `status` | none | status code per sample (a series without a unit) |

A `turbine` group keeps exactly one `power` and one `wind_speed`; `temperature` (°C),
`air_pressure`, `wind_direction` and `status` are optional and ignored by the checks that do
not use them. The API accepts the three new roles (migration 0034 replaces the role check
constraint, keeping the `plant` and `reference` roles of 0033, and refuses to downgrade while
a member has one of them).

### `energy.wind.power_curve_outlier` — new params (check 30)

| Param | Default | Meaning |
|---|---|---|
| `iec_filter` | `false` | run the IEC filter before binning |
| `ref_air_density` | `1.225` | reference air density, kg/m³ (above 0) |
| `sector_centre` | `0` | centre of the excluded wind-direction sector, degrees (any finite number, taken mod 360) |
| `sector_width` | `0` | half-width of the excluded sector, degrees (0 to 180; 0 = no sector excluded) |
| `status_ok` | `[0]` | status codes of normal operation (at least one when `iec_filter` is on) |

Validation (check 30's `validate`, when the check is built and again with the group's
params): `ref_air_density`, `sector_centre` and `sector_width` finite; `ref_air_density`
above 0; `sector_width` from 0 to 180; with `iec_filter` on, `status_ok` not empty. Without
`iec_filter` the check behaves exactly as before (spec 044); the new members and params are
ignored.

### Filter (`iec_filter` on), before the bins

1. The group must have a member with data for each of `temperature`, `air_pressure`,
   `wind_direction` and `status`; otherwise the check is skipped for the group with
   "iec_filter needs temperature, air_pressure, wind_direction and status in the group
   (missing: …)", naming the roles without a series with data.
2. Units: temperature in °C (as the icing check), air pressure in Pa, hPa, mbar or kPa
   (converted to Pa), wind direction in degrees, status without a unit. Otherwise the check
   is skipped for the group, naming the member and its unit, as for power and wind speed:
   "`<name>` is in `<unit>`, not Pa, hPa, mbar or kPa" / "not °", "not a status code (no
   unit)" / "not °C".
3. Grid: the aligned grid of the six members (spec 008): a point exists where all six have a
   usable value (power and wind speed as before).
4. Air density: ρ = p / (287.058 × (t + 273.15)) in kg/m³ (p in Pa, t in °C). A point whose
   temperature is at or below −273.15 °C or whose pressure is not above 0 cannot be
   normalised and is excluded (step 5).
5. A point is excluded when (a) its air density cannot be computed, (b) `sector_width` is
   above 0 and the circular distance of its wind direction to `sector_centre` (mod 360) is at
   most `sector_width`, or (c) its status code is not one of `status_ok` (a code matches when
   its value equals the whole number: the sample is compared as it is).
6. Every other point's wind speed is normalised: v_n = v × (ρ / `ref_air_density`)^(1/3).
   Bins, bin centres, the range `[cut_in, cut_out]`, the curve judgement, `worst_wind_speed`,
   `wind_speed_mean` and the summaries all use the normalised wind speed.
7. Excluded points are not binned, not judged and count for neither `off_curve_share` nor
   `stopped_minutes`. They are counted in the new per-UTC-day metric `filtered_share`
   (excluded grid points over all grid points of the day), emitted only when `iec_filter` is
   on; a day without a grid point has no row (as before).

Evidence of a finding with `iec_filter` on gains the key `iec_filter`:
`{"ref_air_density": 1.225, "sector_centre": 0, "sector_width": 30, "status_ok": [0]}`; the
summaries add `, normalised to 1.225 kg/m³` after the wind speed.

## Behaviour

1. Without `iec_filter` the check is unchanged: same findings, evidence, metrics and
   summaries (spec 044's tests stand).
2. A group with `iec_filter` on and a missing optional member is skipped, not refused; the
   group stays valid.
3. A wake sector wraps around north: centre 350, width 20 excludes 330 to 10 degrees.
4. The status comparison is exact: a code of 0.4 is no code 0; a status series in a unit is
   skipped.
5. **Not built:** the statistics rule of check 30 (ADR-0023), event-log correlation and the
   manufacturer's curve stay open follow-ups (TASKS.md).

## Acceptance criteria

- [x] A turbine on its curve with a five-week wind (m/s) and the IEC members passes with
  `iec_filter` on: no findings, `filtered_share` 0 for a normal status, density 1.225 and no
  excluded sector.
- [x] Two hours off the curve below give the same finding with `iec_filter` on and the
  evidence carries `iec_filter` and the normalised wind speed in the summary; with
  `iec_filter` off the evidence has no `iec_filter` key.
- [x] A wake sector: points in a wake direction sit off the curve, and with
  `sector_centre`/`sector_width` covering them they give no finding and count in
  `filtered_share`; the sector wraps around north (350 ± 20 excludes 355 and 5, not 30).
- [x] A status code not in `status_ok` excludes the point (no finding, `filtered_share`
  counts it); status 0.4 is not 0.
- [x] Air-density normalisation: at 1013.25 hPa and 20 °C the density is 1.204 and 10 m/s
  normalises to 9.94 m/s; at 900 hPa and 30 °C 10 m/s normalises to 9.45 m/s. A turbine
  whose power is on a curve at normalised wind speed, recorded at another density, is on
  its curve only with the filter on.
- [x] An `air_pressure` in kPa or mbar is converted (1013.25 hPa = 101.325 kPa = 1013.25
  mbar); a pressure in °C or a wind direction in m/s is skipped naming the member and unit;
  a status series with a unit is skipped with "not a status code (no unit)".
- [x] A group with `iec_filter` on and no `air_pressure` member (or one without data) is
  skipped with "iec_filter needs temperature, air_pressure, wind_direction and status in the
  group (missing: air_pressure)".
- [x] Bad params: `ref_air_density` 0 or negative, `sector_width` −1 or 181, a non-finite
  `sector_centre`, an empty `status_ok` with `iec_filter` on are refused with the check's
  `InvalidParams`; `status_ok` `[1, 2]` and `sector_width` 0 are accepted.
- [x] The API stores, reads and patches a turbine group with the three new roles, refuses
  two `air_pressure`/`wind_direction`/`status` members, and migration 0034 lets the roles
  through and refuses to downgrade while one exists.
- [x] `cargo test -p tabayyun-core`, the Python bindings' turbine group test (roles message)
  and the API's group tests are green; the catalogue stays at 38 ids.

## Out of scope (rest of S15-2, follow-ups in TASKS.md)

- **Event-log correlation**: matching an icing or stoppage episode against a turbine's
  event log needs a log structure, not only a status series.
- **Implausible min/max/std**: the statistics rule of check 30 needs a signal's minimum,
  maximum and standard deviation as series of their own (ADR-0023).
- No real Kelmarsh or Penmanshiel record in the build environment: the tests are synthetic.
