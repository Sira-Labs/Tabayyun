# Detection benchmark

Sprint 13, story S13-6 (spec 052). The R1 exit criterion is "≥95 % of injected faults
detected with ≤2 % false positives per check". This page is the table of the run that
measures it, with what the run does and does not cover.

## How to read the table

`tabayyun bench detect` (defaults: 100 series per scenario, seed 42) runs each scenario on
100 synthetic series with one injected fault and on the same 100 series clean. The series
are one daily sinusoid (amplitude 10 around 50) with Gaussian noise (sd 0.5), one sample
per minute (one hour for the seasonality scenario); the baseline profile of a check that
uses one is the profile of the clean twin, standing for the history before the fault.

- **Detected**: a faulted series is detected when the check emits a finding whose window
  overlaps the injected fault's window. Rate = detected / 100.
- **False positive**: a clean series is a false positive when the check emits any finding
  of its own on it. Rate = clean series with a finding / 100.
- **Meets**: detection ≥ 95 % and false positives ≤ 2 %. With 100 clean series the bound
  allows 0, 1 or 2 false alarms.

Run of 2026-12-18 (commit on `main` with spec 052; `cargo run --release -p tabayyun-cli --
bench detect --format markdown`, 2.5 s):

| Check | Injected fault | Injected | Detected | Detection | Clean | False positives | FP rate | Meets |
|---|---|---:|---:|---:|---:|---:|---:|---|
| `tby.completeness` | 30-minute gap | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.staleness` | series ends 2 h before now | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.latency` | every sample 5 min late | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.timestamp_integrity` | conflicting duplicate of one sample | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.sampling_regularity` | last day at 5-minute interval | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.value_type` | run of 50 NaNs | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.flatline` | 2-hour flatline | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.physical_range` | 5 values at 250 % | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.non_negative` | 3 values at -5 m3/h | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.quality_flags` | 20 bad-quality samples | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.operational_range` | 40 values at 95 against the baseline | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.spikes` | one spike of 10 | 100 | 100 | 100.0 % | 100 | 11 | 11.0 % | **no** |
| `tby.rate_of_change` | step of 30 units in one minute | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.resolution_loss` | last day rounded to 5 units | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.interpolation_artifacts` | 500 samples replaced by a straight line | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.scale_shift` | last day multiplied by 1000 | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.noise_level` | day 3 four times noisier | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.level_drift` | 0.6 units per day of trend over 14 days | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.distribution_drift` | last day shifted by 6 units | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.changepoint` | step of 8 units after day 12 | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |
| `tby.seasonality_break` | week 5 flat in a 6-week hourly load series | 100 | 100 | 100.0 % | 100 | 0 | 0.0 % | yes |

## What the table says

- All 21 covered checks detect the fault they are named for in every one of the 100 series
  (100 %), and 20 of the 21 raise no finding on any clean series.
- **`tby.spikes` misses the false-positive bound**: 11 of 100 clean series raise one
  spurious spike finding each (11 findings over 100 × 2 880 = 288 000 clean samples, 0.004 %
  of samples). The check uses a Hampel t of 3 at its default, and its own unit test accepts
  "a small false-positive rate" on Gaussian noise; at series level that is 11 %. Whether to
  raise `t` (or the scale floor) or to call the bound met at sample level is a decision for
  a follow-up in `TASKS.md`, not for this benchmark.
- No check missed the detection bound. A fault the check did not see would be a row with
  `**no**` in Meets and detection below 95 %; the harness has a test for that case.

## Not covered in this pass

22 of the 44 built-in checks have a scenario. The rest need more than one series or domain
metadata, and are follow-ups in `TASKS.md`:

- `energy.metering.usage_plausibility` — needs a metering series (energy unit, kind not
  counter)
- `energy.pv.irradiance_limits` — needs PV metadata (W/m², latitude and longitude)
- `energy.pv.time_shift` — needs PV metadata (power or W/m², latitude and longitude)
- `energy.pv.clipping` — needs PV metadata (ac_capacity, power series)
- `energy.pv.clearsky` — needs PV metadata (W/m² GHI, latitude and longitude)
- `energy.pv.capacity_shift` — needs PV metadata (ac_capacity, power series)
- `energy.wind.speed_limits` — needs a wind-speed series (m/s)
- `energy.wind.icing` — needs a turbine group with a temperature series (°C)
- `energy.wind.event_log` — needs a turbine group with an event log (codes, no unit)
- `energy.pv.reference_ratio` — needs a reference group (plant and reference in W/m²)
- `energy.pv.performance_ratio` — needs a reference group with a power series (`ac_capacity`)
- `energy.pv.performance_trend` — needs a reference group with a power series (`ac_capacity`)
- `tby.statistics_channels` — needs a statistics group (a mean with a min, max or std channel)
- `tby.correlation_break`, `tby.redundant_disagreement`, `tby.balance_residual`,
  `energy.metering.register_reconciliation`, `energy.metering.reactive_without_active`,
  `energy.pv.irradiance_consistency`, `energy.wind.power_curve_outlier`,
  `tby.allocation_imbalance`, `tby.well_test_vs_mpfm` — need a series
  group (two or more series)

## Limits

- Synthetic single-series faults only, one per series, with the checks' default parameters.
  A check tuned for another series shape can behave differently; labelled public data
  (OPSD, PVDAQ, Kelmarsh) and the published corpus are R2.
- False positives are counted per clean series (any finding). A finding whose window is the
  whole run (as `tby.timestamp_integrity` reports) overlaps every mark by construction; the
  clean half is what keeps that honest — the check is silent there.
- The 2 % bound is coarse at 100 series: one false alarm is 1 %, two are 2 %. Run more
  series (`--series 400`) to tell 1.8 % from 2.2 %.
