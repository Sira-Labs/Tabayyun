# Check catalogue — the first 42

The R1 catalogue. Selection criteria: frequency in real energy/historian data × downstream
damage × implementability in Rust without ML infrastructure. 24 generic checks that run on
any series, 6 energy-pack checks that need domain metadata. Every check follows
`docs/checks/00-check-specification.md`. Evidence for defaults is in
`docs/research/01-sota-timeseries-quality.md`, `docs/research/02-energy-domain-quality.md`
and, for process-historian and oil-and-gas specifics, `docs/research/05-oil-gas-domain-quality.md`.

Legend: **Dim** = primary quality dimension. **Needs** = required series metadata or related
series. **Sev** = default severity. **Auto** = default is learned from the baseline profile.
**Evidence** bullets list the JSON stored with each finding; how findings are stored,
deduplicated across runs (same check, same evidence keys, overlapping window) and triaged is
decided in [ADR-0013](../adr/0013-run-and-finding-lifecycle.md), so a check keeps the evidence
key set of one kind of finding stable.

## Overview

Status column: ✅ implemented in `core/tabayyun-core/src/checks/`, ⬜ planned. Checks 26 and 27
have two rows and two ids each, one for a series and one for a group
([ADR-0021](../adr/0021-metering-groups-and-check-26-in-two-parts.md),
[ADR-0022](../adr/0022-site-location-in-series-metadata-and-irradiance-groups.md)): 44 ids are
built for numbers 1 to 42 (28 for a series, 16 for a group). Check 30 is built without its
statistics rule ([ADR-0023](../adr/0023-capacity-in-series-metadata-and-turbine-groups.md));
the statistics rule of the wind pack is check 38
([ADR-0028](../adr/0028-statistics-channel-groups.md)). Check 39 is the turbine event log
of spec 072 ([ADR-0029](../adr/0029-event-log-role-and-check-39.md)). A `well` group
(spec 073, [ADR-0030](../adr/0030-well-state-group-and-shut-in-masking.md)) masks its `signal`
series during shut-in for checks 8, 9 and 11 (`shut_in_fraction` metric; no check id of its
own). Check 40 is a well group's choke against its flow (spec 077; the roles `choke` and
`flow`, no kind of their own; check 22 gains the pair preset `pressure_temperature`), and
checks 41 and 42 are the proving history and the alarm KPIs of spec 082
([ADR-0032](../adr/0032-proving-and-alarm-group-kinds.md)).

| # | id | Title | Dim | Needs | Sev | Status |
|---|---|---|---|---|---|---|
| 1 | `tby.completeness` | Gaps and missing samples | completeness | expected_interval (auto) | high | ✅ |
| 2 | `tby.staleness` | Series not updating | timeliness | expected_interval (auto) | high | ✅ |
| 3 | `tby.latency` | Late arrival and future timestamps | timeliness | ingest_ts | medium | ✅ |
| 4 | `tby.timestamp_integrity` | Duplicates and out-of-order timestamps | integrity | — | high | ✅ |
| 5 | `tby.sampling_regularity` | Interval change, jitter, wrong count per day | integrity | expected_interval (auto), timezone | medium | ✅ |
| 6 | `tby.quality_flags` | Bad/uncertain/estimated flag share and frozen-good | validity | quality column | high | ✅ |
| 7 | `tby.value_type` | NaN, Inf, non-numeric, dtype change | validity | — | high | ✅ |
| 8 | `tby.flatline` | Stuck / frozen values | plausibility | kind, resolution (auto) | high | ✅ |
| 9 | `tby.physical_range` | Outside physically possible limits | validity | physical_min/max or unit | critical | ✅ |
| 10 | `tby.operational_range` | Outside learned operating band | plausibility | baseline (auto) | medium | ✅ |
| 11 | `tby.non_negative` | Negative values for non-negative quantities | validity | unit / kind | high | ✅ |
| 12 | `tby.scale_shift` | Unit or scale error (×10, ×1000, °C↔°F) | validity | baseline (auto) | critical | ✅ |
| 13 | `tby.spikes` | Point outliers (Hampel) | plausibility | baseline (auto) | medium | ✅ |
| 14 | `tby.rate_of_change` | Slew-rate violation | plausibility | max_rate or baseline (auto) | medium | ✅ |
| 15 | `tby.noise_level` | Variance jump or suspicious smoothness | plausibility | baseline (auto) | medium | ✅ |
| 16 | `tby.resolution_loss` | Quantization / precision drop | validity | baseline (auto) | medium | ✅ |
| 17 | `tby.interpolation_artifacts` | Linear runs from compression/interpolation | validity | baseline (auto) | medium | ✅ |
| 18 | `tby.level_drift` | Slow bias / trend in the level | accuracy | baseline (auto) | medium | ✅ |
| 19 | `tby.distribution_drift` | Distribution changed vs reference | plausibility | baseline (auto) | medium | ✅ |
| 20 | `tby.changepoint` | Abrupt regime change | plausibility | — | medium | ✅ |
| 21 | `tby.seasonality_break` | Periodic pattern lost or changed | plausibility | — | low | ✅ |
| 22 | `tby.correlation_break` | Related series stopped agreeing | consistency | series group (related, redundant) | high | ✅ |
| 23 | `tby.redundant_disagreement` | Redundant sensors disagree | accuracy | series group (redundant), tolerance, SIS discrepancy or learned | high | ✅ |
| 24 | `tby.balance_residual` | Energy/mass balance violated | consistency | balance group definition | high | ✅ |
| 25 | `energy.metering.register_reconciliation` | Interval sum ≠ register advance | consistency | series group (metering) with a register; multiplier, rollover optional | high | ✅ |
| 26 | `energy.metering.usage_plausibility` | Zero runs, high/low vs history | plausibility | unit Wh/kWh/MWh/GWh, kind not `counter` | medium | ✅ |
| 26b | `energy.metering.reactive_without_active` | Reactive energy while active energy is zero | plausibility | series group (metering) with a reactive series | medium | ✅ |
| 27 | `energy.pv.irradiance_limits` | Irradiance outside BSRN limits, not zero at night | validity | unit W/m², latitude and longitude, timestamps in UTC; irradiance_component (else GHI) | high | ✅ |
| 27b | `energy.pv.irradiance_consistency` | Global, direct and diffuse irradiance do not agree | consistency | series group (irradiance): GHI with DHI and/or DNI; location of the GHI series | medium | ✅ |
| 28 | `energy.pv.time_shift` | Timezone/DST error via solar-noon offset | integrity | unit of power or W/m², latitude and longitude, interval ≤ 30 min | critical | ✅ |
| 29 | `energy.pv.clipping` | Inverter clipping / curtailment not flagged | plausibility | unit of power, ac_capacity, interval ≤ 30 min; latitude and longitude (else UTC days) | low | ✅ |
| 30 | `energy.wind.power_curve_outlier` | Power vs wind speed off the curve; stoppages | plausibility | series group (turbine): power and wind speed in m/s; rated_power, cut_in, cut_out optional | medium | ✅ (statistics rule: check 38) |
| 31 | `energy.pv.clearsky` | Clear-sky exceedance and daily insolation limits | validity | unit W/m² (GHI only: no DNI, DHI or POA), latitude and longitude, interval 1 s–60 min | high | ✅ |
| 32 | `energy.pv.capacity_shift` | Lasting step in the daily peak vs capacity | consistency | unit of power, ac_capacity; latitude and longitude (else UTC days) | medium | ✅ |
| 33 | `energy.wind.speed_limits` | Wind speed the anemometer cannot have shown | validity | unit m/s | high | ✅ |
| 34 | `energy.wind.icing` | Icing signature: no power or a derated curve in the cold | plausibility | series group (turbine) with a temperature series in °C; power in a unit of power, wind speed in m/s | medium | ✅ |
| 35 | `energy.pv.reference_ratio` | Plant irradiance sensor vs reference: soiling and drift | consistency | series group (reference): a `plant` and a `reference` series in W/m²; latitude and longitude (else UTC days) | medium | ✅ |
| 36 | `energy.pv.performance_ratio` | Daily performance ratio vs the reference, with its gap bias | consistency | series group (reference): `plant`, `reference` in W/m² and a `power` series with `ac_capacity`; latitude and longitude (else UTC days) | medium | ✅ |
| 37 | `energy.pv.performance_trend` | Declining daily performance ratio over the window | consistency | series group (reference): `plant`, `reference` in W/m² and a `power` series with `ac_capacity`; latitude and longitude (else UTC days) | medium | ✅ |
| 38 | `tby.statistics_channels` | Implausible statistics: min above mean, max below mean, negative std | plausibility | series group (statistics): a `mean` and at least one of `min`, `max`, `std`, in the mean's unit | medium | ✅ |
| 39 | `energy.wind.event_log` | Turbine stoppages matched against the controller's event log | plausibility | series group (turbine): power, wind speed in m/s, an `event_log` member (codes, no unit); temperature in °C optional | low | ✅ |
| 40 | `tby.choke_flow` | Choke open with no flow, or flow with the choke closed | consistency | series group (well) with a `choke` and a `flow` member | medium | ✅ |
| 41 | `tby.meter_factor_drift` | Meter factor from the proving history repeats, jumps or drifts beyond API MPMS Ch. 4 | accuracy | series group (proving): a `factor` series per proving and the proving's `min` and `max` run factors | medium | ✅ |
| 42 | `tby.alarm_kpis` | Alarm flood, chattering and stale alarms (EEMUA 191 / ISA-18.2) | plausibility | series group (alarm): the alarm state series of one operator area, one per alarm point | medium | ✅ |

## Baseline profile

Most defaults are derived from a per-series **baseline profile** computed on a reference
window (default: trailing 28 days, excluding Bad-quality points and windows with open
critical findings):

| Profile field | Method |
|---|---|
| `expected_interval` | mode of inter-arrival times (IAT), rounded to a "nice" duration |
| `iat_p50, iat_p99` | robust IAT quantiles |
| `median, mad, p001, p01, p99, p999` | robust value statistics |
| `resolution` | smallest non-zero |Δ| over the window, and distinct-value count |
| `rate_p999` | 99.9th percentile of |Δvalue/Δt| |
| `noise_mad` | MAD of first differences |
| `dominant_period, seasonal_strength` | shortest candidate with a detrended ACF ≥ 0.3; Hyndman's F_S (spec 012) |
| `acf1` | lag-1 autocorrelation |
| `quality_mix` | share of good/uncertain/bad/estimated |
| `constant_fraction` | fraction of samples in runs longer than 10 samples |

Profiles are versioned and stored; findings link to the profile they used.

---

## Generic checks

### 1. `tby.completeness` — Gaps and missing samples
- **Dim:** completeness. **Sev:** high.
- **Algorithm:** IAT = ts[i] − ts[i−1]. A gap is IAT > `gap_factor × expected_interval`.
  Completeness ratio = observed samples / expected samples per evaluation window (hour/day),
  counting only raw (non-interpolated) samples if the source marks them.
- **Params:** `gap_factor` 3; `min_gap` 5 min; `min_completeness` 0.95 per day; for PV
  daytime-only windows use `daylight_only: true`.
- **Evidence:** list of gaps (start, end, duration), completeness per window, expected_interval.
- **Sources:** arXiv 2501.07154; AEMO §10.2(d); NASPI PARTF (gap rate, mean gap, largest gap);
  pvanalytics `gaps.complete(0.333)`.

### 2. `tby.staleness` — Series not updating
- **Dim:** timeliness. **Sev:** high.
- **Algorithm:** age = now − newest good-quality timestamp. Stale if age > `max_age`.
  Evaluated continuously (not only per run); emits a metric `stale_age`.
- **Params:** `max_age` auto = max(3 × expected_interval, 5 min); `ignore_quality_bad` true.
- **Evidence:** newest_ts, age, expected_interval.
- **Sources:** TrendMiner "Delayed" 4 h; Timeseer stale KPI; AVEVA PI Square stale-tag pattern.

### 3. `tby.latency` — Late arrival and future timestamps
- **Dim:** timeliness. **Sev:** medium.
- **Algorithm:** latency = ingest_ts − event_ts. Flag windows where p95 latency > `sla`.
  Separately flag event_ts > ingest_ts + `future_tolerance` (clock ahead).
- **Params:** `sla` auto = 2 × expected_interval; `future_tolerance` 60 s.
- **Evidence:** latency quantiles, count of future-stamped samples, max lead.
- **Sources:** NASPI PARTF latency attribute; UBP time tolerance 3 min; Elexon 15 min.

### 4. `tby.timestamp_integrity` — Duplicates and out-of-order
- **Dim:** integrity. **Sev:** high.
- **Algorithm:** exact duplicate (same ts, same value) → count and drop; conflicting
  duplicate (same ts, different value) → finding; non-monotonic ts (Δt < 0) → finding.
  Detect the leap-second/DST "duplicate hour" pattern separately (see #5).
- **Params:** `allow_exact_duplicates` true; `conflict_tolerance` = resolution.
- **Evidence:** counts, first 20 offending timestamps, distinct values at conflicts.
- **Sources:** arXiv 2501.12720; OpenOA `duplicate_time_identification`; NASPI leap-second incident.

### 5. `tby.sampling_regularity` — Interval change, jitter, wrong count per day
- **Dim:** integrity. **Sev:** medium.
- **Algorithm:** (a) regularity score = share of IAT within ±`jitter_tol` of
  expected_interval; (b) changepoint on rolling modal IAT (sampling rate changed);
  (c) expected samples per local day of `timezone`: the local day's length divided by the
  expected interval (92/96/100 quarter-hours, 46/48/50 half-hours; the tz database gives
  23 h/25 h days, also where a midnight is skipped or repeated). Only days whose expected
  grid positions all lie in the evaluation window are judged; the samples inside the day are
  counted as they are — each assigned to the nearest grid position, so jitter around midnight
  stays in its day — and a count other than expected, on a normal day or on a clock-change
  day, is one finding (spec 058). An interval that does not divide 86 400 s is not judged.
- **Params:** `jitter_tol` 10 %; `min_regularity` 0.9; `segment_ns` 1 day; `change_tol` 25 %;
  `timezone` `"UTC"` (an IANA zone name, e.g. `Europe/Berlin`; an unknown one is refused when
  the check is built; a suite created in a workspace whose zone is not `UTC` stores the
  workspace's zone here unless the suite sets one itself, spec 060).
- **Evidence:** regularity, old/new interval; per day: `day` (day start, ns UTC), `local_date`,
  `observed`, `expected`, `timezone`, `day_seconds`, `interval_ns`; metric `day_intervals` per
  judged day, `regularity` per run.
- **Sources:** arXiv 2501.07154; BDEW MaBiS 96/92/100; OPSD DST notes; Streamkap DST artefacts.

### 6. `tby.quality_flags` — Flag share and frozen-good
- **Dim:** validity. **Sev:** high.
- **Algorithm:** map source quality (OPC UA StatusCode, PI, Canary, meter A/E, AEMO
  substitution types, PMU STAT word) to Tabayyun quality = good | uncertain | bad |
  estimated. Flag windows with bad > `max_bad`, uncertain > `max_uncertain`, estimated >
  `max_estimated` per month, or estimated runs > `max_estimated_runs` per year. Frozen-good:
  quality is good while #8 or #2 fires → separate finding "quality flag not trustworthy".
  **Sub-findings (spec 076):** when the frame carries the source's raw status codes
  (`quality_code`, OPC UA `StatusCode`), one finding per run of samples whose code is
  `Good_LocalOverride` ("manual override"), `Good_Clamped` ("clamped at limit") or an
  `Uncertain_*` code other than `SubstituteValue` ("uncertain status"), independent of the
  share limits and capped at `max_run_findings`; the evidence names the kind, label and raw
  status code.
- **Params:** `max_bad` 1 %; `max_uncertain` 5 %; `max_estimated` 10 %/month;
  `max_estimated_runs` 3/year.
- **Evidence:** mix, worst windows, mapping used; sub-findings: `sub`, `label`,
  `status_code`, `quality`, `run_samples`, `runs`, `share`.
- **Sources:** OPC UA Part 8; Canary/Cognite status codes; UBP ≤10 %/month, ≤3 estimations/12 months; IEEE C37.118.2 STAT bits.

### 7. `tby.value_type` — NaN, Inf, non-numeric, dtype change
- **Dim:** validity. **Sev:** high.
- **Algorithm:** count NaN/Inf/unparseable; detect dtype change vs catalogue (numeric →
  string, float → bool). Any Inf = finding; NaN ratio > `max_nan`.
- **Params:** `max_nan` 1 %.
- **Evidence:** counts, examples, observed dtype.

### 8. `tby.flatline` — Stuck / frozen values
- **Dim:** plausibility. **Sev:** high.
- **Algorithm:** run length of |Δ| ≤ `atol` (default resolution/2) ≥ `min_run` samples
  **and** ≥ `min_duration`. Skip if series kind is setpoint/status or the profile's
  `constant_fraction` > 0.5 (legitimately constant), unless overridden. **Frozen rule:** a
  frame in which ≥ `frozen_fraction` (99 %) of usable samples equal the first one is reported
  as frozen for the whole window *before* the constant-profile and floor logic, because the
  profile may have been computed on the frozen period itself (9.8 % of real variables in
  Petrobras' 3W corpus are frozen for an entire instance). Floor-aware: a run resting on the
  series' floor (explicit or unit-inferred `physical_min`, zero for a non-negative quantity,
  else the observed minimum) is idling, not a stuck sensor, when the floor is a recurring
  state: at least `floor_fraction` of the usable samples sit on it and at least
  `min_floor_runs` runs rest on it (solar generation at night, a pump that is off). A floor
  run longer than `floor_run_factor` × the median floor run is still reported (a night that
  lasts three days is an outage). **Compression (spec 075, ADR-0031):** on a series whose
  metadata says the historian compresses it (`compression` with a deviation above 0) and
  gives `comp_max_ns`, a stuck run of at most CompMax plus one sampling interval is what a
  signal quieter than the dead band looks like: it gives no stuck finding of its own. The
  held-back runs are counted in `compressed_runs` and give one finding of severity low,
  rule `compressed`, from the first to the last of them. A run longer than that is reported
  as stuck, "longer than CompMax", with the settings: the archive stored a point inside it
  and the value was the same. The frozen rule and the floor rule come first and are
  unchanged; a compression without `comp_max_ns` changes nothing.
  **Shut-in masking (spec 073):** a signal of a `well` group skips samples inside a shut-in
  window (a masked sample is no part of a run and breaks it); the frozen rule counts only
  unmasked samples, a frozen finding's window covers the unmasked usable samples only while
  a mask is set, and `shut_in_fraction` reports the masked share.
- **Params:** `min_run` 6 (pvanalytics) to 10; `min_duration` auto = max(1 h, 10 × interval);
  `atol` auto; `frozen_fraction` 0.99; `ignore_floor` true; `floor_fraction` 0.05;
  `min_floor_runs` 3; `floor_run_factor` 3.0; OpenOA uses 3 intervals for 10-min SCADA.
- **Evidence:** run start/end, run length, value, resolution, floor value, whether the run
  rests on the floor. On a compressed series with CompMax: `compression` (the settings) on
  a stuck finding; `rule` `compressed`, `explained_by_compression`, `compressed_runs`,
  `run_samples`, `longest_run_ns` and `compression` on the low finding. Metric `floor_runs`
  counts the idling runs skipped, `compressed_runs` the runs within CompMax held back.
- **Sources:** pvanalytics `stale_values_diff(window=6)`; OpenOA `unresponsive_flag(3)`; AVEVA `Range()==0`; PMU flat 60.00 Hz; OPSD DE solar (1,149 nightly zero runs, none a fault); Petrobras 3W (frozen downhole gauge).

### 9. `tby.physical_range` — Outside physically possible limits
- **Dim:** validity. **Sev:** critical.
- **Algorithm:** value < physical_min or > physical_max. Limits from metadata, else from
  unit defaults (%, 0–100; K > 0; RH 0–100; kWh per interval ≤ capacity × interval; power ≤
  rated capacity × `capacity_factor_max`).
- **Episodes (spec 016):** excursion runs starting less than `cluster_gap` (auto: max(1 h,
  12 × interval)) after the previous one ends form one finding with the exact count; more
  than `max_findings` (20) episodes collapse into one low-severity summary (ADR-0011).
- **Params:** `min`/`max` (else `physical_min/max` from metadata, else the unit's defaults),
  `cluster_gap`, `max_findings`; `capacity_factor_max` 1.1 is designed, not implemented yet.
  **Shut-in masking (spec 073):** values of a `well` group's signal inside a shut-in window
  are left out (they break a run); `shut_in_fraction` reports the masked share.
- **Evidence:** count, min/max observed, limits, `n_excursions`, `first_ts`, `last_ts`
  (summary: `n_episodes`, `share`, `largest`).
- **Sources:** Timeseer "improbable limits"; Elexon CoP max kWh table; AEMO CT-ratio max; OpenOA `range_flag`.

### 10. `tby.operational_range` — Outside learned operating band
- **Dim:** plausibility. **Sev:** medium.
- **Algorithm:** band = [p0.1 − k·MAD, p99.9 + k·MAD] from baseline (or median ± 5·MAD);
  finding if share out of band > `max_share` per window.
- **Params:** `k` 1; `max_share` 0.5 %.
- **Evidence:** band, share, worst excursions.
- **Sources:** robust statistics practice; Timeseer operational limits.

### 11. `tby.non_negative` — Negative values for non-negative quantities
- **Dim:** validity. **Sev:** high.
- **Algorithm:** for kinds/units flagged non-negative (flow, level, concentration, energy
  import, irradiance with −4 W/m² tolerance), value < −`tolerance` → finding.
  **Shut-in masking (spec 073):** negative values of a `well` group's signal inside a
  shut-in window are left out (they break a run); `shut_in_fraction` reports the masked share.
- **Params:** `tolerance` = resolution (irradiance: 4 W/m² per BSRN).
- **Sources:** MHHS §2.25; Oracle Negative Consumption Check; BSRN min limits.

### 12. `tby.scale_shift` — Unit or scale error
- **Dim:** validity. **Sev:** critical.
- **Algorithm:** ratio r = median(window)/median(baseline). Flag if r within ±10 % of
  {10, 100, 1000, 0.1, 0.01, 0.001} or if window fits `1.8·x + 32` (°C→°F) better than
  identity by `min_gain`. Also fires on step change detected by #20 with a ratio in the set.
- **Params:** `ratio_tol` 10 %; `min_gain` 0.9 R².
- **Evidence:** ratio, candidate transformation, window.

### 13. `tby.spikes` — Point outliers
- **Dim:** plausibility. **Sev:** medium (low for the spiky-signal summary).
- **Algorithm:** Hampel filter: |x − rolling_median| > `t` × 1.4826 × rolling_MAD, window
  `w`, with the scale floored at the series resolution or baseline `noise_mad`, whichever
  is larger. The resolution is the declared one, else the stored baseline's, else read from
  the window (spec 028). A hit is a
  spike only when it is isolated: a run of at most `max_width` consecutive hits bounded by
  ordinary samples. Longer runs are excursions (appliance switching, a solar ramp against a
  night-time median) and are left to rate-of-change, operational-range and changepoint.
  Spikes closer than `cluster_gap` form one finding per cluster with an exact count. When a
  series has more clusters than `max_findings`, spikes are a property of the signal rather
  than isolated faults: one low-severity summary finding reports the spike count, share and
  the largest clusters (ADR-0011). Optional seasonal variant: STL residual + generalized ESD
  when `seasonal_strength` > 0.6. Energy-metering variant (UBP): per 24 h,
  (highest − 3rd highest)/3rd highest > 1.8 and highest > 10 pulses.
- **Params:** `t` 4.0 (pvanalytics hampel 3.0); `w` 21 samples; `max_width` 3;
  `cluster_gap` auto = max(1 h, 12 × interval); `max_findings` 20; `max_listed` 10;
  `ubp_ratio` 1.8.
- **Evidence:** per cluster: count, first/last/peak timestamps, peak value, local median and
  z, listed timestamps and values (up to `max_listed`). Metrics `spike_count`,
  `spike_clusters`, `excursion_runs`.
- **Sources:** Hampel (pracma/MATLAB); S-H-ESD; UBP §1.4.4; Oracle Interval Spike Check; UCI household power (13,884 raw hits, 1.7 % of samples, on a normal signal).

### 14. `tby.rate_of_change` — Slew-rate violation
- **Dim:** plausibility. **Sev:** medium.
- **Algorithm:** |Δx/Δt| > `max_rate`; default `max_rate` = 3 × baseline `rate_p999`, or
  physical slew limit from metadata.
- **Evidence:** events, observed rate, limit.
- **Sources:** IEC 61724-3 abrupt-change filter via derivatives.

### 15. `tby.noise_level` — Variance jump or suspicious smoothness
- **Dim:** plausibility. **Sev:** medium.
- **Algorithm:** per segment (default one day) ratio = robust sigma of first differences /
  baseline `noise_mad`. Noisier if > `high`; too smooth (filtered, interpolated, compression
  changed) if < `low`. With at least `min_segments_relative` segments a segment must also be
  unusual among the window's segments (|log ratio − median| > `unusual_sigmas` robust sigmas):
  household and process signals legitimately vary several-fold in activity from day to day.
  When the median segment is itself beyond the thresholds, the whole window is noisier or
  smoother than the baseline and that is one finding. Consecutive segments off in the same
  direction form one episode finding (ADR-0011).
- **Params:** `high` 2.0; `low` 0.3; `segment_ns` 1 d; `min_samples` 50;
  `min_segments_relative` 8; `unusual_sigmas` 3.0.
- **Evidence:** segments in the episode, most extreme segment sigma and ratio, per-segment
  ratios, direction, `whole_window` flag, `outside_physical_limits`.
- **Values outside the physical limits** are skipped as in check 19 (spec 054).
- **Sources:** Timeseer variance drift; compression research (arXiv 2510.26868).

### 16. `tby.resolution_loss` — Quantization / precision drop
- **Dim:** validity. **Sev:** medium.
- **Algorithm:** distinct-value count and min non-zero |Δ| per window vs baseline; finding
  if distinct count < `min_distinct_ratio` × baseline or step > `step_factor` × baseline.
  **Compression (spec 075, ADR-0031):** on a series whose metadata says the historian
  compresses it, a segment's finding whose observed smallest step is at most 2
  (`COMPRESSION_STEP_FACTOR`) times the dead band (the larger of `comp_dev` and `exc_dev`)
  is what the dead band does to a quiet signal: those segments give one finding of severity
  low together ("the step is CompDev's, not the instrument's") instead of one each. A
  segment with a coarser step is reported as before.
- **Params:** `min_distinct_ratio` 0.2; `step_factor` 5.
- **Evidence:** distinct values, samples, density and step against the baseline's. On the
  low finding of a compressed series: `explained_by_compression`, `segments`,
  `largest_step`, `dead_band`, `step_factor` and `compression` (the settings).

### 17. `tby.interpolation_artifacts` — Linear runs from compression/interpolation
- **Dim:** validity. **Sev:** medium (summary finding: low).
- **Algorithm:** second difference ≈ 0 for ≥ `window` consecutive samples marks a linear
  run (pvanalytics `interpolation_diff`); share of samples in linear runs > `max_share`.
  Also compare IAT to scan rate for deadband-compressed sources (IAT ≫ scan rate with
  perfectly linear segments = over-aggressive CompDev). **Episodes (spec 074, ADR-0011):**
  runs whose windows start within `merge_gap` of an episode's end are one episode finding
  (samples, run count, duration); more episodes than `max_findings` collapse into one
  low summary finding (`summary_of`, `largest_episodes`).
  **Compression (spec 075, ADR-0031):** on a series whose metadata gives a swinging-door
  deviation (`compression.comp_dev` above 0), linear runs are the lines retrieval draws
  between archived points. Where the check would report, it gives one finding of severity
  low instead of one per run: the share of samples on linear runs, their number, the
  longest and the settings. Recorded and interpolated retrieval are not told apart, and
  an interface dead band alone (`exc_dev`) does not explain lines.
- **Params:** `window` 6; `max_share` 20 % (daytime for PV); `merge_gap` auto = max(1 h,
  10 × interval); `max_findings` 5; `max_listed` 10.
- **Evidence (episode):** `samples` (`run_samples`), `runs`, `duration_ns`, `from`, `to`,
  `linear_share`, `atol`, `window`, `merge_gap_ns`. **Evidence (summary, a separate shape):**
  `summary_of`, `runs`, `samples`, `linear_share`, `merge_gap_ns`, `max_findings`,
  `max_listed`, `atol`, `window`, `largest_episodes` (no `run_samples`, `duration_ns`, `from`
  or `to` at the top level; each listed episode carries `samples`, `runs`, `from`, `to`).
  **Evidence (compression, its own shape):** `explained_by_compression`, `linear_share`,
  `linear_runs`, `longest_run_ns`, `atol` and `compression` (the settings). Metric
  `linear_share`, and `compression_linear_share` (the same share) on a compressed series.
- **Sources:** pvanalytics gaps.interpolation_diff; AVEVA exception/compression guidance.

### 18. `tby.level_drift` — Slow bias / trend
- **Dim:** accuracy. **Sev:** medium.
- **Algorithm:** Theil–Sen slope of daily medians over `horizon`; drift if
  |slope × horizon| > `k` × baseline MAD. Online alternative: Page–Hinkley on residuals.
- **Params:** `horizon` 30 d; `k` 3.
- **Sources:** river Page–Hinkley; sensor-drift literature (Teh 2020).

### 19. `tby.distribution_drift` — Distribution changed vs reference
- **Dim:** plausibility. **Sev:** medium.
- **Algorithm:** per segment (default one day) compare usable values with the baseline's
  21-point quantile grid: PSI over 10 bins bounded by the baseline deciles (skipped when the
  deciles are tied, e.g. constant or heavily quantised baselines), and a Wasserstein-1
  distance approximated on the quantile grid and normalised by the baseline inter-quartile
  range. Drift score = max(PSI / `psi_alert`, Wasserstein / `wasserstein_alert`); a segment
  alerts at score ≥ 1 (medium) and warns at PSI ≥ `psi_warn` alone (low). With at least
  `min_segments_relative` segments a segment is only reported on its own when its score is
  also unusual among the window's segments (> `unusual_sigmas` robust sigmas above their
  median): a series with strong daily or seasonal cycles differs from its pooled baseline on
  most days, and listing every day is noise. When the median segment score is ≥ 1 the whole
  window drifted and that is one finding ("re-baseline or accept"). Consecutive drifted
  segments form one episode finding (ADR-0011). Excludes windows with open changepoint
  findings that the user accepted as legitimate (re-baseline).
- **Params:** `psi_warn` 0.1, `psi_alert` 0.25, `wasserstein_alert` 0.1, `segment_ns` 1 d,
  `min_samples` 100, `min_segments_relative` 8, `unusual_sigmas` 3.0.
- **Evidence:** segments in the episode, max and per-segment PSI and Wasserstein,
  `whole_window` flag (with median PSI, Wasserstein and score), baseline source,
  `outside_physical_limits`.
- **Values outside the physical limits** (fault codes like -9999) are skipped, both in the
  segments and in the baseline: they are check 9's findings (spec 054). A run profile that
  holds them is replaced by the masked series' own profile (`baseline: self_within_limits`).
- **Sources:** Evidently defaults; PSI literature; DQSOps drift-aware re-baselining.

### 20. `tby.changepoint` — Abrupt regime change
- **Dim:** plausibility. **Sev:** medium (low for the shifting-level summary).
- **Algorithm:** offline PELT with `l2` cost and BIC-like penalty (`beta` × sigma² × ln m,
  sigma = robust sigma of bucket-to-bucket differences) on daily-aggregated series (median
  per bucket; augurs/ruptures-equivalent); online BOCPD for streaming. A change is reported
  when (a) the level jump ≥ max(`min_jump_sigma` × sigma, `min_jump_spread` × series
  spread); (b) the new level persists ≥ `min_segment_buckets` (one week, so weekday/weekend
  alternation is not a sequence of regime changes); (c) it is abrupt: the medians of the
  `min_segment_buckets` buckets just before and just after the change differ by the same
  margin, which a seasonal ramp cut into a staircase does not satisfy; (d) effect size ≥
  `min_effect_size`: the jump against the pooled robust sigma of the buckets around their
  segment medians. When more than `max_findings` changes survive, shifting level is
  characteristic of the series (weather-driven generation) and one low-severity summary
  reports the count, mean interval and largest changes (ADR-0011). Emits changepoints as
  findings requiring triage: "legitimate (re-baseline)" or "data problem".
- **Params:** `bucket_ns` 1 d; `max_buckets` 2000; `min_segment_buckets` 7; `beta` 3.0;
  `min_jump_sigma` 3.0; `min_jump_spread` 0.5; `min_effect_size` 2.0; `min_buckets` 8;
  `max_findings` 20; `max_listed` 10.
- **Evidence:** change timestamp, jump, local jump, effect size, level before/after,
  duration, sigma, penalty. Metrics `changepoints` (raw PELT) and `level_changes` (reported).
- **Sources:** ruptures PELT; Adams & MacKay BOCPD; pvanalytics `detect_data_shifts`; OPSD DE load (Christmas dips survive, weekend dips do not) and DE solar (weather regimes every 7–11 days → summary).

### 21. `tby.seasonality_break` — Periodic pattern lost
- **Dim:** plausibility. **Sev:** low.
- **Algorithm:** regularise (expected interval, at least 1 h) and cut into epoch-anchored
  segments of max(4 × period, 7 d). Per segment, the dominant period is the shortest candidate
  (1 d, 7 d, 365 d) whose autocorrelation after removing the moving-average trend is ≥ 0.3,
  and strength is Hyndman's F_S from a classical decomposition. Reference = the first 4
  segments (period they agree on, median strength); if it is ≥ 0.6, later segments are
  flagged when their strength drops by > 50 % (`weaker`) or another strong period appears
  (`period_changed`). Consecutive broken segments form one finding; metric
  `seasonal_strength` per segment. Spec 012.
- **Sources:** Hyndman & Athanasopoulos, FPP3 §4.3 (feature F_S); classical decomposition;
  ydata-profiling seasonality alerts. OPSD DE load (silent over normal weeks, a planted flat
  week found) and DE wind (not seasonal, silent).

### 22. `tby.correlation_break` — Related series stopped agreeing
- **Dim:** consistency. **Sev:** high.
- **Algorithm:** for every pair of a `related` or `redundant` series group (spec 008), Spearman ρ
  per UTC segment over the aligned complete bins; the reference is the median ρ of the first
  `ref_segments` usable segments, which are not judged themselves. A segment breaks when
  |ρ − ρ_ref| > `delta` or the sign flips with |ρ| > 0.2; consecutive broken segments form one
  finding. Lag drift: the lag maximising the sign-matched cross-correlation of first
  differences moves by more than one grid step from a stable reference lag and fits at least
  `lag_margin` better than the reference lag in that segment. Findings attach
  to the pair's first member (`partner` names the other); metrics `rho:<partner>`,
  `lag_steps:<partner>`. Auto-suggesting related pairs is S10-2.
- **Params:** `segment` 1d, `delta` 0.3, `min_ref` 0.5, `min_points` 24, `ref_segments` 7,
  `max_lag` 6 steps, `lag_margin` 0.1, `grid` auto, `preset` none (`pressure_temperature`
  expects the pair to move together: the reference's magnitude, positive, is the direction;
  spec 077); group `params` override them.
- **Sources:** Timeseer broken correlations; Li 2022.

### 23. `tby.redundant_disagreement` — Redundant sensors disagree
- **Dim:** accuracy. **Sev:** high; a growing deviation is medium (`growth_severity`).
- **Algorithm:** members of a `redundant` series group (spec 008) on one grid; a bin counts
  when at least two members have a value. Two sensors: |A − B| > tolerance, judged around
  zero so a constant bias is a disagreement. Three or more: |x − bin median| > tolerance per
  member; a lone deviating member is the bin's suspect. Runs shorter than `min_duration` are
  dropped, runs closer than `min_duration` merge; one finding per episode, on the member that
  was the suspect in ≥ 80 % of its bins, else on the first member with `suspect` null.
  Tolerance: `tolerance`, else `sis_discrepancy` (the discrepancy limit the loop's SIS is
  configured with), else `tolerance_pct` (a percentage: 5 % is 5.0) of the members' median
  magnitude, else k × 1.4826 × MAD of the differences (pair) or of the deviations from the bin median without
  the median member's own 0 (three or more), floored at 2 × the coarsest resolution. Metric
  `max_abs_diff:<group>` per member and day.
  Growing deviation (spec 078): for each member a quiet stretch (bins within the tolerance,
  at least two members present; for three or more members only bins with at least three
  present values, since with two the median is the upper one) is fitted over its trailing `growth_window` (at least half a
  window, 6 bins; at most 200 evenly thinned bins) with the Theil–Sen slope of the signed
  deviation (x − bin median; a pair's difference once, which names no suspect). One finding
  (`evidence.rule = growing_deviation`) when the fitted absolute deviation grows by at least
  `growth_min` (default a quarter of the tolerance) away from zero and Kendall's τ between
  time and deviation is at least 0.6 with the sign of the slope — a steady drift, not a daily
  swing. Class-accuracy presets (meters: 1.5 × class
  accuracy at full load) are not a suite preset (spec 056): that tolerance is an absolute
  value per meter class, which the check has no parameter for; it is in `TASKS.md`.
- **Params:** `tolerance`, `sis_discrepancy`, `tolerance_pct`, `k` 4, `min_duration` 15 min,
  `grid` auto, `growth_window` 24 h, `growth_min` (a quarter of the tolerance),
  `growth_severity` medium; group `params` override them.
- **Sources:** Elexon main/check 1.5 × class; AEMO check meter 5 %; research 05 §6 (SIS
  discrepancy override, pre-failure drift).

### 24. `tby.balance_residual` — Energy/mass balance violated
- **Dim:** consistency. **Sev:** high.
- **Algorithm:** for a `balance` series group (inputs, outputs; spec 008) on one grid, bins
  where every member has a value: residual r = Σin − Σout, flagged when r lies outside the
  loss band [`loss_min` · Σin, `loss_max` · Σin] by more than k × σ_r, σ_r = sqrt(Σ σ_i²),
  σ_i = max(u_i · |x_i|, resolution). Runs shorter than `min_duration` are dropped, the rest
  merge into episodes. A single balance cannot isolate a gross error (every member's
  measurement test equals |r| / σ_r), so the suspect comes from change over time: member shares
  of throughput in the episode against the unflagged baseline, common mode removed by the
  median relative change; a member explaining ≥ 80 % is named. Metrics
  `residual_mean:<group>` and `loss_share_mean:<group>` per day.
- **Params:** `k` 3, `uncertainty` 1 % (or per member), `loss_min` −1 %, `loss_max` 5 %,
  `min_duration` 1 h, `grid` auto; group `params` override them. Nodal balance 1 % (AEMO); DSO
  loss band per network (CEER 2–23 %); CGMES interchange 50/200 MW.
- **Sources:** AEMO §10.3; CEER losses; ENTSO-E QoCDC; data-reconciliation literature.

---

## Energy pack (R1 subset)

A meter is a `metering` series group (spec 042, ADR-0021): exactly one `interval` series
(energy per interval), at most one `register` series (cumulative reads, any cadence) and at
most one `reactive` series (reactive energy per interval), at least two members. Group
`params`: `multiplier` (register units × multiplier = the interval series' unit, default 1)
and `rollover` (the value at which the register starts again at 0, default none). The
thresholds that UBP, AEMO, Elexon and MHHS publish are parameter values of the checks below,
and a new suite can start from them as a **rule preset** (spec 056): the presets are listed
under the three checks. The register and the reactive series are optional members: when
one has no data the group still runs, and the check that needs it gives no output.

### 25. `energy.metering.register_reconciliation` — Interval sum vs register advance
- **Dim:** consistency. **Sev:** high. **Needs:** a metering group with a register series;
  `multiplier` and `rollover` in the group's params.
- **Algorithm:** usable register reads (finite, not bad quality) in time order; a period runs
  from one read to the next, or with `period` set to the first later read at least that far
  away. Advance = (R_end − R_start) × `multiplier`; a negative difference plus `rollover` is a
  rollover, and without a rollover value (or still negative) the period is not compared and the
  register series gets a finding ("register went backwards"). The interval sum takes the
  intervals with start < ts ≤ end (`stamp` `end`) or start ≤ ts < end (`start`); a period with
  a missing or unusable interval is not compared (completeness is check 1's). A period fails
  when |sum − advance| > max(`multipliers` × `multiplier`, `pct` × |advance|). Failing periods
  that follow each other form one finding on the interval series. Metric
  `reconciliation_diff` (sum − advance) on the interval series, per period end.
- **Params:** `multipliers` 2, `pct` 0, `period` "" (consecutive reads), `stamp` `end`,
  `severity` high; group `params` override them.

  | Standard | Rule | Parameter values |
  |---|---|---|
  | UBP §1.4.3 | sum within 2 meter multipliers of the advance | `multipliers` 2 (the default) |
  | Elexon BSCP502 App. 4.1.5, weekly | within 0.7 % of the advance | `pct` 0.007, `period` `7d`, `multipliers` 0 |
  | Elexon BSCP502 App. 4.1.5, daily | within 5 % of the advance | `pct` 0.05, `period` `1d`, `multipliers` 0 |
  | MHHS METH002 §2.16 | within 0.1 % of the advance | `pct` 0.001, `multipliers` 0 |

  The tolerance is the larger of the two, so a percentage rule alone sets `multipliers` 0.
- **Evidence:** `group_id`, `group_name`, `members`, `periods` (the failing periods, at most
  20: `from`, `to`, `register_start`, `register_end`, `advance`, `interval_sum`, `diff`,
  `tolerance`, `rollover`), `period_count`, `diff_total`, `multiplier`, `rollover_value`,
  `params` (`multipliers`, `pct`, `period`, `stamp`), `skipped_periods`
  (`incomplete_intervals`, `backwards`). The finding on the register series: the group's keys,
  `from`, `to`, `register_start`, `register_end`, `multiplier`, `rollover_value`.
- **Sources:** UBP §1.4.3; BSCP502 App.4.1.5; MHHS METH002 §2.16.

### 26. `energy.metering.usage_plausibility` — Zeros and high/low
- **Dim:** plausibility. **Sev:** medium. **Needs:** unit Wh, kWh, MWh or GWh (any case) and
  a kind other than `counter` (cumulative reads); any other series is skipped with the reason "not a metering series".
- **Algorithm:** UTC days; a day counts with at least `min_coverage` of its expected
  intervals usable. (a) `zeros`: a day in the window with more zero intervals than the
  `zeros_quantile` (nearest rank) of all other counted days in the frame; needs `min_days`
  other days; days that follow each other form one finding with the evidence of the worst
  day. (b) `high_low`: average daily usage of the last `recent` (ending at the newest counted
  day in the window) against the same span 365 days earlier, or, when the frame does not hold
  that, the span directly before; each span needs counted days for half its length; a
  deviation above `pct` of the reference is one finding over the recent span, and usage where
  the reference had none counts as high. Negative values count as usage as they are. Metrics
  per day: `zero_intervals`, `daily_usage`.
- **Params:** `zeros_quantile` 0.99, `min_days` 14, `pct` 0.25, `recent` `30d`,
  `min_coverage` 0.9, `severity` medium.

  | Standard | Rule | Parameter values |
  |---|---|---|
  | AEMO Metrology Procedure Part B §10.2(c) | zero intervals in a day against the meter's history | `zeros_quantile` 0.99 (the default) |
  | UBP §1.5.1 | average daily usage within 25 % of the same period a year earlier | `pct` 0.25, `recent` `30d` (the defaults) |
- **Evidence:** rule `zeros`: `rule`, `day`, `zero_intervals`, `threshold`, `days_compared`,
  `quantile`. Rule `high_low`: `rule`, `direction` (`high`, `low`), `recent_from`,
  `recent_to`, `recent_daily`, `reference_from`, `reference_to`, `reference_daily`,
  `reference` (`same_period_last_year`, `preceding_period`), `deviation` (null when the
  reference is 0), `pct`.
- **Sources:** AEMO §10.2(c); UBP §1.5.1; Oracle High/Low.

### 26b. `energy.metering.reactive_without_active` — Reactive energy without active energy
- **Dim:** plausibility. **Sev:** medium. **Needs:** a metering group with a reactive series.
- **Algorithm:** the group part of check 26. On the aligned grid of the interval and the
  reactive series (spec 008), an interval is flagged when active energy is exactly 0 and
  reactive energy is above `reactive_pulses` × `multiplier`. Flagged intervals that follow
  each other form episodes of at least `min_duration`; the finding goes to the interval
  series.
- **Params:** `reactive_pulses` 4, `min_duration` "" (one interval), `severity` medium; group
  `params` override them.

  | Standard | Rule | Parameter values |
  |---|---|---|
  | UBP §1.4.5 | kWh = 0 while kvarh is above a number of pulses | `reactive_pulses` 4 (the default) |
- **Evidence:** `group_id`, `group_name`, `members`, `intervals`, `reactive_max`,
  `reactive_sum`, `threshold`, `from`, `to`.
- **Sources:** UBP §1.4.5.

### Rule presets (spec 056)

A new suite can start from one of the VEE rule presets: a standard's published thresholds as
the checks' overrides (`GET /api/suites/presets`; the **Rule preset** select on `/suites/new`).
A preset is a template — once the suite exists its checks are its own, and nothing remembers
the preset.

| Preset | Standard | Values |
|---|---|---|
| `ubp` | NAESB UBP (Unbundled Metering) §1.4–1.5 | 25 `multipliers` 2 (§1.4.3); 26 `pct` 0.25, `recent` `30d` (§1.5.1); 26b `reactive_pulses` 4 (§1.4.5) |
| `aemo` | AEMO Metrology Procedure Part B §10.2–10.3 | 26 `zeros_quantile` 0.99 (§10.2(c)); 23 `tolerance_pct` 5.0 (§10.3, check meter 5 %) |
| `elexon-weekly` | Elexon BSCP502 App. 4.1.5 (mini-MAR, weekly) | 25 `pct` 0.007, `period` `7d`, `multipliers` 0 |
| `elexon-daily` | Elexon BSCP502 App. 4.1.5 (mini-MAR, daily) | 25 `pct` 0.05, `period` `1d`, `multipliers` 0 |
| `mhhs` | MHHS METH002 §2.16 (Meter Advance Reconciliation) | 25 `pct` 0.001, `multipliers` 0 |

`multipliers` 0 in the percentage rules: the tolerance is the larger of `multipliers ×
multiplier` and `pct × advance`, so a percentage rule alone switches the multiplier term off.
Elexon's weekly and daily rules differ in period and percentage, hence two presets. AEMO's
`tolerance_pct` is applied by check 23 to the pair's median magnitude, not to the main meter
alone (spec 056). Published values that no check parameter can express yet (the spike ratio
1.8, the class-accuracy tolerance, the clock tolerances, the maximum-kWh table, the
estimated share) are listed in `TASKS.md`.

A PV site's location is two keys of a series' metadata, `latitude` and `longitude` (degrees,
north and east positive, both or neither; spec 043,
[ADR-0022](../adr/0022-site-location-in-series-metadata-and-irradiance-groups.md)). The core
computes the solar position itself (`solar.rs`, the NOAA solar calculator's algorithm; the
geometric zenith agrees with NREL's SPA within 0.02° for 2000–2040). A series without a
location is skipped by checks 27 and 28 as missing metadata (`latitude`). The irradiance
components of a site are an `irradiance` series group: exactly one `ghi` series, at most one
`dni` and at most one `dhi`, at least two members; the GHI member's location is the group's.
A third metadata key, `irradiance_component` (`ghi`, `dni`, `dhi` or `poa`), says which
irradiance a W/m² series measures.

### 27. `energy.pv.irradiance_limits` — BSRN limits and night-time values
- **Dim:** validity. **Sev:** high (rare tier: low). **Needs:** unit W/m² (`W/m2`, `W/m²`,
  `W m-2`, `W·m-2`, any case; any other series is skipped with the reason "not an irradiance
  series"), latitude and longitude, timestamps in UTC. The component is the `component`
  parameter, else the series' `irradiance_component`, else GHI; a series whose
  `irradiance_component` is `poa` is skipped with the reason "plane-of-array irradiance is
  not judged", unless the parameter names a component.
- **Algorithm:** for every usable sample the solar position gives Sa (1361 W/m² corrected for
  the earth–sun distance) and μ0 = max(cos Z, 0). A value above the physically possible
  maximum of its `component` or below −4 W/m² is flagged (`possible_max`, `possible_min`);
  otherwise, with `rare`, one above the extremely-rare maximum or below −2 W/m² (`rare_max`,
  `rare_min`, severity low). With the sun more than `night_zenith` from the zenith a value
  whose absolute value exceeds `night_max` is flagged as `night` instead. Flagged samples of
  one rule that follow each other at the expected interval form an episode of at least
  `min_duration`; a sample that passes, is missing or is flagged by another rule ends it.

  | Component | Physically possible | Extremely rare |
  |---|---|---|
  | GHI | Sa·1.5·μ0^1.2 + 100 | Sa·1.2·μ0^1.2 + 50 |
  | DHI | Sa·0.95·μ0^1.2 + 50 | Sa·0.75·μ0^1.2 + 30 |
  | DNI | Sa | Sa·0.95·μ0^0.2 + 10 |

  Metrics per UTC day: `limit_violations` (samples outside the possible tier) and, for GHI,
  `clearsky_index_max` (largest GHI over the Haurwitz clear-sky GHI at a zenith below 80°; a
  finding on it comes later).
- **Params:** `component` null (from the series' metadata, else `ghi`; or `ghi`, `dni`,
  `dhi`), `night_zenith` 95, `night_max` 6, `rare` false (the extremely-rare tier is not
  reported), `min_duration` `30m` ("" for one sample), `severity` high.
- **Evidence:** `rule` (`possible_max`, `possible_min`, `rare_max`, `rare_min`, `night`),
  `component`, `samples`, `worst_value`, `worst_limit`, `worst_ts`, `zenith_at_worst`,
  `latitude`, `longitude`.
- **Not covered:** irradiance in the plane of the array (POA): the limits are those of a
  horizontal surface, and a tilted plane exceeds them on most clear days. A pyranometer's
  night offset between −2 and −4 W/m² is in the rare tier.
- **Sources:** BSRN QC V2 (Long & Dutton); pvanalytics `irradiance` module.

### 27b. `energy.pv.irradiance_consistency` — Component sum and diffuse ratio
- **Dim:** consistency. **Sev:** medium. **Needs:** an irradiance group whose members are in
  W/m²; the GHI member's latitude and longitude.
- **Algorithm:** the group part of check 27. On the aligned grid of the members (spec 008;
  the solar position of a bin is that of its start), where the sun is less than 93° from
  the zenith and GHI is above `min_irradiance`: (a) `component_sum`, with all three members
  and the sum also above `min_irradiance`: GHI / (DNI·max(cos Z, 0) + DHI) deviates from 1 by
  more than `sum_tolerance` (zenith below 75°) or `sum_tolerance_low_sun` (with the sun below
  the horizon the direct term is 0, not negative); (b) `diffuse_ratio`,
  with GHI and DHI: DHI / GHI is above `diffuse_ratio_max` (zenith below 75°) or
  `diffuse_ratio_max_low_sun`. Flagged bins that follow each other form an episode of at
  least `min_duration`; runs are not joined across a bin that passes or where the rule does
  not apply. The finding goes to the GHI series. A group of GHI and DNI alone has nothing to
  compare. DNI and DHI are optional: a member without data is absent, and the rule that
  needs it does not run. Every member a rule uses must be in W/m² (the spellings of check
  27); otherwise the check is skipped for the group with the reason "<name> is in <unit>, not
  W/m²", and nothing is converted.
- **Params:** `sum_tolerance` 0.08, `sum_tolerance_low_sun` 0.15, `diffuse_ratio_max` 1.05,
  `diffuse_ratio_max_low_sun` 1.10, `min_irradiance` 50, `min_duration` `30m`, `severity`
  medium; group `params` override them.
- **Evidence:** `group_id`, `group_name`, `members`, `rule` (`component_sum`,
  `diffuse_ratio`), `samples`, `worst_ratio`, `limit` (the tolerance or the largest ratio of
  the worst bin's zenith band), `worst_ts`, `zenith_at_worst`.
- **Sources:** BSRN QC V2 (Long & Dutton), comparison tests; pvanalytics
  `irradiance.check_irradiance_consistency_qcrad`.

### 28. `energy.pv.time_shift` — Timezone/DST error via solar-noon offset
- **Dim:** integrity. **Sev:** critical. **Needs:** unit of power (`W`, `kW`, `MW`, `GW`) or
  W/m² (any other series is skipped with the reason "not a PV or irradiance series"),
  latitude and longitude, an expected interval of at most 30 minutes.
- **Algorithm:** days are solar days of the site (UTC days shifted by longitude / 15 hours).
  A day is judged when its maximum is above 0, at least 90 % of the samples between its
  first and last sample above `threshold` × the maximum are there, and both have a neighbour
  at or below the threshold; the two crossings are interpolated linearly, and their middle
  minus the modelled solar noon is the day's offset in minutes (positive: late). Days further
  than `zscore_cutoff` robust sigmas from the median of the 15 days around them are left out
  (the scatter is taken as at least one minute). On the rest, PELT (cost: squared deviations
  from the segment's mean; penalty `penalty` × σ̂² × ln n, σ̂ from the median absolute first
  difference; segments of at least `min_days` days) finds the changepoints. A segment whose
  median offset is at least `shift_min` is one finding over its days; neighbouring shifted
  segments whose offsets differ by less than `shift_min` are one. `pattern`: `dst` for an
  offset within 15 minutes of one hour over 120 to 250 days beside an unshifted segment;
  else `time_zone` for one of at least 45 minutes; else `other`. Fewer than
  2 × `min_days` judged days give no output. Metric per day: `solar_noon_offset_minutes`.
- **Params:** `shift_min` `30m`, `zscore_cutoff` 2, `threshold` 0.05, `min_days` 5,
  `penalty` 3, `severity` critical.
- **Evidence:** `offset_minutes` (median of the stretch), `days`, `from`, `to`, `pattern`
  (`dst`, `time_zone`, `other`), `shift_min_minutes`, `latitude`, `longitude`,
  `days_judged`, `days_left_out`.
- **Limits:** a stretch shorter than eight days is left out as a run of odd days (it is a
  minority of the 15 days around each of its days), and so are the days of a stretch that
  starts or ends within a week of the series' ends; a curve moved so far that it crosses the
  solar day's ends (a shift of many hours on long summer days) is not judged; a site whose
  horizon or array shades one end of the day has a constant offset of its own (10 to 20
  minutes on the PVDAQ plant it was measured on, hence the default `shift_min`). The DST
  calendar of a named time zone is not used, and the data is not shifted back (a repair).
- **Sources:** pvanalytics `time.shifts_ruptures`, `has_dst`; NREL time-shift study.

### 29. `energy.pv.clipping` — Inverter clipping / curtailment not flagged
- **Dim:** plausibility. **Sev:** low. **Needs:** unit of power (`W`, `kW`, `MW`, `GW`; any
  other series is skipped with the reason "not a power series"), `ac_capacity` in the series'
  metadata (a number above 0 in the series' unit; without it the check is skipped as missing
  metadata), an expected interval of at most 30 minutes.
- **Algorithm:** days are solar days of the site when the series has latitude and longitude,
  else UTC days. The daily curve has one value per position of the day (the expected
  interval, at least five minutes wide): the `power_quantile` of the samples at that position
  over all days, as a share of the capacity. A flat top is the longest run of neighbouring
  positions whose curve is above `power_min` and between which its slope is below
  `slope_max` per minute; every position of the run counts for its length (two neighbouring
  positions of 30 minutes are an hour). One of at least `min_flat` means the plant clips, and
  the mean of the curve over it, in the series' unit, is the clipping level. A sample at or
  above the level × (1 − `margin`) is clipped; with a margin of 0, a sample at the level. A day has unflagged clipping when clipped samples of quality `good` follow each
  other for at least `min_duration`; a sample its source marked `uncertain` or `estimated`
  counts as flagged (there are no status series yet, ADR-0023) and ends such a run, as a
  sample below the level does. Days with unflagged clipping that follow each other give one
  finding over those days. Samples of quality `bad` are left out everywhere; `uncertain`
  ones count for the curve and the metric. Fewer than `min_days` days with data give no
  output; without a flat top `clipped_share` is 0 for every day.
- **Params:** `slope_max` 0.0001 (share of capacity per minute), `power_min` 0.75,
  `power_quantile` 0.995, `min_flat` `1h`, `margin` 0.01, `min_duration` `30m`, `min_days`
  10, `severity` low.
- **Evidence:** `level` (in the series' unit), `level_share` (of capacity), `ac_capacity`,
  `days` (days of the finding), `clipped_samples`, `unflagged_samples` (of quality `good`),
  `longest_minutes` (longest unflagged run of one day), `flat_top_from`, `flat_top_to`
  (minutes after the start of the day), `from`, `to`.
- **Metrics:** per day `clipped_share` (clipped samples over samples above 1 % of capacity);
  once per run, at the end of the window, `clipping_level`.
- **Limits:** the round top of a clear day is flat as well, by a wider measure: with
  pvanalytics' `slope_max` of 0.0035 and a flat top of 30 minutes a plant that does not clip
  was given a level at its maximum (PVDAQ system 4 with a capacity of 1000 W: 876 W, 22 findings in a year),
  hence the tighter slope and the hour. A plant that clips for less than an hour on its best
  days is not found; a tracker's plateau above `power_min` of the capacity may read as one.
  The energy lost to clipping is not estimated.
- **Sources:** pvanalytics `clipping.threshold`.

### 30. `energy.wind.power_curve_outlier` — Off the power curve; stoppages
- **Dim:** plausibility. **Sev:** medium. **Needs:** a turbine group: one `power` member in
  a unit of power and one `wind_speed` member in m/s (`m/s`, `m s-1`); otherwise the check
  is skipped for the group with the reason "<name> is in <unit>, not m/s" (or "not a unit of
  power (W, kW, MW, GW)"), and nothing is converted. With `iec_filter` on (spec 069) also one
  member each of `temperature` (°C), `air_pressure` (Pa, hPa, mbar or kPa), `wind_direction`
  (°, deg) and `status` (a code, no unit): a missing one skips the group with "iec_filter
  needs temperature, air_pressure, wind_direction and status in the group (missing: …)", a
  wrong unit names the member and its unit. Group `params`: `rated_power` (above 0, in the
  power series' unit; default: the largest usable power in the frame), `cut_in` (m/s,
  default 3), `cut_out` (m/s, default 25).
- **Algorithm:** on the aligned grid of the two members (spec 008), wind speed is binned in
  `bin_width` steps; a bin with at least `min_bin` points has a centre (the median power)
  and a robust standard deviation (1.4826 × the median absolute deviation, at least 1 % of
  rated power): the turbine's own data makes the curve. (a) `off_curve`: a point further
  than `k` robust standard deviations from its bin's centre, `below` or `above`. (b)
  `stopped`: a point off the curve below whose power is at or below `zero_power` × rated
  power, with the wind speed inside [`cut_in`, `cut_out`]. A point whose power sample is not
  of quality `good` counts as flagged by its source (ADR-0023): it gives no finding under
  either rule and ends a run, and it stays in its bin's centre and in the day's metrics. A
  bin whose power is `uncertain` or `bad` only has no usable value on the grid and is not
  judged at all. No power outside [`cut_in`, `cut_out`], and points in bins without a
  centre, are not judged. Points of one rule and
  direction that follow each other for at least `min_duration` give a finding on the power
  series; runs are not joined across a point on the curve, a point that is not judged or a
  bin without both values. (c) `iec_filter` (off by default, spec 069): on the aligned grid
  of the six members, air density ρ = p / (287.058 × (t + 273.15)) with p in Pa and t in °C
  normalises the wind speed, v_n = v × (ρ / `ref_air_density`)^(1/3); a point whose density
  cannot be computed (t at or below −273.15 °C, p not above 0), whose wind direction is
  within `sector_width` of `sector_centre` (degrees, mod 360, wrap-around; the direction is
  aligned circularly, a bin of 350° and 10° is 0°) or whose status code is not one of
  `status_ok` (codes are compared per bin, never averaged: a bin whose samples disagree is
  excluded) is excluded (not binned, not judged, in no off_curve_share
  or stopped_minutes); bins, `[cut_in, cut_out]`, evidence wind speeds and summaries use v_n.
- **Params:** `k` 3, `bin_width` 0.5, `min_bin` 20, `zero_power` 0.01, `min_duration` `30m`,
  `severity` medium; `iec_filter` false, `ref_air_density` 1.225, `sector_centre` 0,
  `sector_width` 0 (0 to 180; 0 excludes no direction), `status_ok` `[0]` (at least one
  code with the filter on); group `params` override them.
- **Evidence:** `group_id`, `group_name`, `members`, `rule` (`off_curve`, `stopped`),
  `samples`, `from`, `to`, `rated_power`; for `off_curve`: `direction` (`below`, `above`),
  `worst_power`, `worst_expected` (the bin's centre), `worst_wind_speed`, `worst_sigmas`,
  `k`; for `stopped`: `wind_speed_mean`, `cut_in`, `cut_out`, `unflagged_samples`; with
  `iec_filter` on, `iec_filter` (`ref_air_density`, `sector_centre`, `sector_width`,
  `status_ok`) and the wind speeds in it and in the summary are normalised (", normalised to
  1.225 kg/m³").
- **Metrics:** per UTC day on the power series, `off_curve_share` (points off the curve
  over points judged for it) and `stopped_minutes` (stopped points whose power is `good` or
  `estimated`, times the grid; bins whose power is `uncertain` or `bad` are not usable on the
  grid, are not judged and count for no metric); with `iec_filter` on also `filtered_share`
  (excluded grid points over all grid points of the day).
- **Statistics rule:** built as check 38 (`tby.statistics_channels`, spec 071) on a
  `statistics` group of the mean and its min, max and std channels (ADR-0028). The IEC filter is
  off by default and does not mark samples (the flag stays the sample's quality, ADR-0023);
  a manufacturer's curve is not used, and event-log correlation is check 39
  (`energy.wind.event_log`, spec 072).
- **Limits:** `k` 2, the first default, gave 183 `off_curve` findings in a year of one
  Kelmarsh turbine, most of them above the curve at 2 to 5 m/s, where a bin holds idling and
  producing points and its deviation is at the floor; `k` 3 gives 59. A turbine that stands
  still for most of the points of a bin has a centre of no power there, and is not reported
  as stopped in it.
- **Sources:** OpenOA `bin_filter`, `cluster_mahalanobis_2d(3.0)`; CARE dataset filters; IEC 61400-12-1 method of bins.

### 31. `energy.pv.clearsky` — Clear-sky exceedance and daily insolation limits
- **Dim:** validity. **Sev:** high. **Needs:** unit W/m² (any spelling the irradiance limits
  accept; others are skipped with "not an irradiance series"), global horizontal irradiance
  (a series whose `irradiance_component` is `dni`, `dhi` or `poa` is skipped with "only
  global horizontal irradiance is judged"), latitude and longitude, an expected interval of
  1 second to 60 minutes (otherwise no output).
- **Algorithm:** the clear-sky model is the Haurwitz GHI of `solar.rs` (the model of check
  27's clear-sky index metric). (a) `clearsky_exceedance`: a usable sample (quality good or
  estimated) at a zenith below `zenith_max` whose measured GHI over the clear-sky GHI
  exceeds `csi_max`; the clear-sky GHI of a sample is the mean of the model over the
  expected interval that holds it — the larger of the mean over `[t, t + interval)` and over
  `[t − interval, t)`, four midpoint sub-steps each — so an interval mean of the model,
  labelled at its start or at its end, is not above the model for the sun's movement within
  the interval. Samples of the rule that
  follow each other at the expected interval form an episode of at least `min_duration`, the
  worst (largest) ratio is the finding's. (b) `insolation_low`, `insolation_high`: on the
  solar days of the site (UTC days shifted by `longitude / 15` hours), the measured insolation
  is the sum of usable samples with the sun above the horizon (zenith below 90°) times their
  spacing — the time to the next usable sample, at most the expected interval — in Wh/m²; the
  clear-sky insolation is the same sum of the model over the expected interval grid positions
  of the day that hold a usable daylight sample, so a day with a gap is compared with the
  clean sky of the energy it covers. Coverage is the expected daylight positions (a position
  is daylight by its grid point) that hold a usable daylight sample over the expected
  daylight positions (a sample fills the position it falls
  in, so finer sampling fills a position once); a day is judged when coverage is at least
  `min_coverage` and the clear-sky
  insolation of its occupied positions is above 0. A judged day whose ratio is below `insolation_min` or above
  `insolation_max` is flagged; consecutive flagged solar days of one rule give one finding,
  with the worst day's numbers.
- **Params:** `csi_max` 1.10, `zenith_max` 80, `min_duration` `30m`, `insolation_min` 0.4,
  `insolation_max` 1.25, `min_coverage` 0.8, `severity` high.
- **Evidence:** for `clearsky_exceedance`: `rule`, `samples`, `worst_value`,
  `worst_clearsky`, `worst_ratio`, `limit`, `worst_ts`, `zenith_at_worst`, `latitude`,
  `longitude`; for `insolation_low` / `insolation_high`: `rule`, `days`, `worst_ratio`,
  `worst_day`, `worst_measured`, `worst_clearsky`, `limit`, `from`, `to`, `latitude`,
  `longitude`.
- **Metrics:** per solar day `daylight_coverage` (every solar day between the first and the
  last that has expected daylight positions, 0 for a day without a sample) and
  `insolation_ratio` (judged days only).
- **Limits:** the Haurwitz model needs the zenith only and has no turbidity term, so a hazy
  day at high sun can read below the model; `insolation_min` 0.4 and `csi_max` 1.1 are the
  pvanalytics defaults. A sample is compared with the model averaged over the expected
  interval that holds it; a series whose timestamps sit in the middle of their interval (a
  centred average) is compared with the brighter of the two neighbouring interval means and
  is therefore judged a little leniently near sunrise and sunset. Soiling and pyranometer
  drift against a reference series are check 35 (spec 067); the sensitivity of a performance
  ratio to gaps is a follow-up (spec 064, out of scope).
- **Sources:** pvanalytics `clearsky_limits(csi_max=1.1)`, `daily_insolation_limits(0.4, 1.25)`;
  Haurwitz (1945); research 02 §2.

### 32. `energy.pv.capacity_shift` — Lasting step in the daily peak vs capacity
- **Dim:** consistency. **Sev:** medium. **Needs:** unit of power (`W`, `kW`, `MW`, `GW`;
  others are skipped with "not a power series"), `ac_capacity` in the series' metadata
  (without it the check is skipped as missing metadata).
- **Algorithm:** days are solar days of the site with a location, else UTC days. Each day
  with at least one sample that is not of quality `bad` has its peak (largest such value)
  over the capacity as `peak_share`; a day whose peak is not above 0 is not judged (an
  outage is no capacity shift). Binary segmentation over the judged days: at each cut (at
  least `min_days` judged days on each side) the level (nearest-rank 80 % upper quantile) of
  the `2 × min_days` judged days on each side, clipped to the segment, are compared — a
  cloudy week at the cut or a single cloudy day above the new level does not lower the level
  of a lasting change. A cut counts only when the old ceiling is no longer reached: the
  nearest-rank 90 % upper quantile of the `2 × min_days` judged days on its side of the cut
  (after it for a drop, before it for a rise) lies at or below the midpoint of the two
  levels, so at most one of fourteen days still reaches above it — scattered cloudy days
  pull single days down and leave the ceiling of the fortnight up, so they are no step. That
  lower side (the new plateau after a drop, the old one before a rise) must hold the full
  `2 × min_days` judged days inside the segment while the other side needs `min_days`: a
  cloudy week at the end of the record (or a short changed plateau at its start or end) is
  no step — a drop appears once its new level has lasted the fortnight, a rise once the old
  level had lasted the fortnight before it. A cut
  whose absolute change is below `min_change` is no candidate. Among the candidate cuts
  whose absolute relative change is within 2 % of the largest, the one with the fewest judged
  days on the wrong side of the midpoint in its two `2 × min_days` neighbourhoods is the day
  of the step; equal cuts go to the windows whose values sit closest to their levels, then
  to the larger change. The two halves are searched in turn. Each step is one finding whose
  window runs from the first judged day after the cut to the end of the segment it was found
  in.
- **Params:** `min_days` 7, `min_change` 0.10, `severity` medium.
- **Evidence:** `rule` (`capacity_shift`), `before`, `after`, `change_pct`, `limit_pct`,
  `ac_capacity`, `capacity_before`, `capacity_after`, `day_of_change`, `days_before`,
  `days_after`, `from`, `to`.
- **Metrics:** per day with data `peak_share`.
- **Limits:** a changed lower plateau of fewer than about `2 × min_days` days is not told
  from a cloudy spell (a ten-day lower plateau gives no step; fourteen days give both steps;
  a raised plateau of ten days gives both, since the lower side of each cut is the steady
  stretch around it); the lower side of a cut must hold the full `2 × min_days` judged days
  inside the segment (the higher side needs `min_days`), so a drop needs its new level to
  have lasted the fortnight after the cut and a rise the old level to have lasted the
  fortnight before it — a cloudy week at the end of the record is no step, and thirteen low
  days at the end report a drop a day early; a second step within `min_days` of the first is
  not reported; a lasting drop from clouds of
  several dull weeks can still look like a step; a heavy cloudy stretch right after a cut
  can leave the right segment with the level of its clouds and read a spurious rise (1 of
  500 series at 30 % cloudy days); at high latitudes the season alone moves the
  clear-day peak by more than `min_change` within a week in mid-winter (6 findings on a
  clear-sky year at 52.5°N, none at 48.1°N — unmeasured against a plant until the PVDAQ
  measurement is done); days judged on both sides of a long data gap (or a run of zero-peak
  days) are neighbours, so a gap between two seasons can read as a step; the day of a step
  in cloudy weather can be a few days off (the end of a cloudy week at a new higher plateau);
  and a plant whose capacity data itself never
  changes still steps when its real capacity does. No repair is offered: triage decides
  between accepting a new baseline and splitting the record.
- **Sources:** pvanalytics `data_shifts.detect_data_shifts`; solar-data-tools capacity-change
  detector; research 02 §2.
### 33. `energy.wind.speed_limits` — Wind speed the anemometer cannot have shown
- **Dim:** validity. **Sev:** high. **Needs:** unit m/s (`m/s`, `m s-1`, any case and
  spelling the wind checks accept; others are skipped with "not a wind-speed series").
- **Algorithm:** a usable sample below `min` (default −0.5 m/s: the offset a cup anemometer
  reads near calm) is `below_min`, one above `max` (default 60 m/s: a storm the mast does not
  survive) is `above_max`. Samples of one rule that follow each other at the expected interval
  (no more than one and a half intervals apart) form an episode of at least `min_duration`;
  each episode is one finding with the worst sample.
- **Params:** `min` −0.5, `max` 60, `min_duration` `30m`, `severity` high.
- **Evidence:** `rule` (`below_min`, `above_max`), `samples`, `worst_value`, `worst_limit`,
  `worst_ts`.
- **Metrics:** per UTC day `limit_violations` and `max_wind_speed` (largest usable sample).
- **Statistics rule:** built as check 38 (`tby.statistics_channels`, spec 071) on a
  `statistics` group (ADR-0028).
- **Sources:** IEC 61400-12-1 clause 8.4 data rejection; research 02 §5 (wind).

### 34. `energy.wind.icing` — Icing signature: no power or a derated curve in the cold
- **Dim:** plausibility. **Sev:** medium. **Needs:** series group (turbine) with one power
  series (a unit of power), one wind-speed series (m/s) and one `temperature` series (°C;
  optional in the group, but without data the check is skipped with "no temperature series in
  the group").
- **Algorithm:** on the aligned grid of the three members, a point is cold when its
  temperature is at or below `temp_max` (default 0 °C) and its wind speed is inside
  `[cut_in, cut_out]`. (a) `icing_stop`: a cold point whose power is at or below `zero_power`
  × rated power — wind to produce and a turbine standing still in freezing air. (b)
  `icing_derate`: a cold point whose power is at least `derate` below the centre of its
  wind-speed bin (the median power of the turbine's own data, as check 30 builds it); a bin
  with fewer than `min_bin` points has no centre. A point whose power sample is marked
  `estimated` counts as flagged (ADR-0023): it is on the grid and in the centres and the
  day's metrics, but gives no finding and ends a run; a bin whose power is `uncertain` or
  `bad` only has no usable value on the grid and is not judged at all. A point of the other
  rule, a warm point and a gap end a run as well. Points of one rule that follow each other
  for at least `min_duration` (default 2h) give one finding on the power series, with the
  coldest (`icing_stop`) or the most derated point as its worst.
- **Params:** `temp_max` 0, `zero_power` 0.01, `derate` 0.25, `bin_width` 0.5, `min_bin` 20,
  `min_duration` `2h`, `severity` medium; group params `rated_power`, `cut_in` (3), `cut_out`
  (25) as check 30.
- **Evidence:** the group's base keys, `rule` (`icing_stop`, `icing_derate`), `samples`,
  `from`, `to`, `rated_power`, `temp_max`, `cut_in`, `cut_out`; for `icing_stop`:
  `temperature_min`, `temperature_mean`, `wind_speed_mean`, `unflagged_samples`; for
  `icing_derate`: `worst_power`, `worst_expected`, `worst_wind_speed`, `worst_temperature`,
  `derate`.
- **Metrics:** per UTC day on the power series `icing_minutes` and `derated_minutes`.
- **Not built:** the IEC 61400-12-1 filter presets (check 30's `iec_filter`, spec 069, does
  not filter this check's bins), event-log correlation and the statistics rule, which are
  check 39 (`energy.wind.event_log`, spec 072) and check 38 (spec 071, ADR-0028).
- **Limits:** without a temperature series a turbine is not judged for icing; a cold stoppage
  is also reported by check 30 (`stopped`) beside this one; a derated curve in mild air (ice
  that formed overnight and stayed) is check 30's `off_curve`.
- **Sources:** Pandit 2024 icing review (deviation from the power curve); research 02 §5
  (wind).

### 35. `energy.pv.reference_ratio` — Plant irradiance sensor vs reference: soiling and drift
- **Dim:** consistency. **Sev:** medium. **Needs:** series group (`reference`): one `plant`
  series (the plant's own irradiance sensor) and one `reference` series (a reference
  measurement of the same quantity), both in W/m²; a location (else UTC days). Both in the
  same `irradiance_component` when both say one (a GHI sensor against a POA reference is
  skipped: "plant measures ghi, reference poa").
- **Algorithm:** the two members are aligned on the common grid (the coarsest expected
  interval). A bin is a pair when both sides are finite, the reference is at least
  `min_irradiance` and above 0 and the plant value is above 0. Per solar day the daily ratio is the sum
  of the plant values over the sum of the reference values of the day's pairs; a day with at
  least `min_pairs` pairs is judged. A judged day at least `recovery_gain` above the previous
  judged day opens a new cycle (a cleaning); the clean level of a cycle is its largest daily
  ratio so far. (a) `soiling`: a judged day at or below `clean_level × (1 − soiling_loss)`;
  a run of at least `min_days` flagged judged days in order is one finding with the worst day.
  (b) `pyranometer_drift`: over all judged days of the window, with at least
  `drift_min_days` of them and when no day opened a new cycle and no `soiling` episode was
  reported, the Theil–Sen slope of the daily ratio over time gives the change over the
  window; at least `drift_change` is one finding.
- **Params:** `min_irradiance` 100, `min_pairs` 6, `soiling_loss` 0.03, `recovery_gain` 0.01,
  `min_days` 7, `drift_change` 0.02, `drift_min_days` 28, `severity` medium.
- **Evidence:** the group's base keys, `rule` (`soiling`, `pyranometer_drift`), `days`, `from`,
  `to`, `limit_pct`; for `soiling`: `clean_ratio`, `worst_ratio`, `worst_day`, `loss_pct`;
  for `pyranometer_drift`: `slope_per_day`, `change_pct`, `first_ratio`, `last_ratio`.
- **Metrics:** per judged solar day on the plant series `ratio` (the daily ratio).
- **Not built:** a repair (triage decides: clean the sensor, recalibrate or accept). The
  performance ratio against the reference is check 36 (spec 068).
- **Limits:** a loss of `soiling_loss` or more that lasts `min_days` is soiling, a slower
  monotone change that never recovers is drift, a change that recovers is soiling; a step
  below `soiling_loss` that is not a trend is neither; without rain data a cleaning is only
  seen as the rise of the ratio.
- **Sources:** pvanalytics soiling defaults (a 3 % loss over a week); research 02 §2
  (pyranometer soiling/drift against a reference).

---

### 36. `energy.pv.performance_ratio` — Daily performance ratio vs the reference, with its gap bias
- **Dim:** consistency. **Sev:** medium. **Needs:** series group (`reference`): one `plant`
  series, one `reference` series in W/m² and an optional `power` series in a unit of power
  with `ac_capacity` in its metadata; a location (else UTC days). A group without a `power`
  series is skipped ("no power series in the group").
- **Algorithm:** the reference and the power member are aligned on the common grid (the
  coarsest expected interval). A bin is usable when the reference is finite, at least
  `min_irradiance` and above 0; a bin is a pair when the power is finite too. Per solar day:
  `H_a` the sum of the reference over all usable bins, `H_p` over the pairs, `E` the sum of
  the paired power, `n` the pairs. `PR_d = 1000 × E / (ac_capacity × H_p)`; the gap bias is
  `gap_d = 1 − H_p / H_a`, the share of the day's reference insolation left unpaired. A day
  is judged with `n ≥ min_pairs` and `gap_d ≤ max_gap`. `low_pr`: a judged day at or below
  `pr_min` is flagged; a run of at least `min_days` flagged judged days is one finding with
  the worst day.
- **Params:** `min_irradiance` 100, `min_pairs` 6, `max_gap` 0.1, `pr_min` 0.7,
  `min_days` 7, `severity` medium.
- **Evidence:** the group's base keys, `rule` (`low_pr`), `days`, `mean_pr`, `worst_pr`,
  `worst_day`, `limit`, `gap_pct` (mean gap of the episode, percent), `from`, `to`.
- **Metrics:** per judged solar day on the power series `pr` (the daily performance ratio)
  and `gap_pct` (the unpaired share of the day's reference insolation, percent).
- **Not built:** a repair (triage decides).
- **Limits:** the PR is computed over the pairs, so a gap leaves it unchanged only when the
  missing power would have been at the pairs' ratio, and evenly spread gaps alone do not
  make the paired power representative; `gap_pct` measures the missing reference
  insolation, not a bound on the PR difference, and a day with a larger gap than `max_gap`
  is not judged; a plant whose `ac_capacity` is not its real AC capacity gets a PR off by
  that ratio.
- **Sources:** IEC 61724-1 performance ratio; research 02 §2 (performance ratio against the
  reference).

---

### 37. `energy.pv.performance_trend` — Declining daily performance ratio over the window
- **Dim:** consistency. **Sev:** medium. **Needs:** series group (`reference`): one `plant`
  series, one `reference` series in W/m² and an optional `power` series in a unit of power
  with `ac_capacity` in its metadata; a location (else UTC days). A group without a `power`
  series is skipped ("no power series in the group").
- **Algorithm:** the judged solar days are those of check 36 (the same function: the
  reference aligned with the power on the common grid, `PR_d = 1000 × E / (ac_capacity ×
  H_p)` over the pairs, a day with `n ≥ min_pairs` and `gap_d ≤ max_gap`). With at least
  `min_days` judged days, the Theil–Sen slope of the daily PR against the day offset since
  the first judged day gives the fitted drop `drop = −slope × span`; `drop ≥ max_drop` is
  one `declining_pr` finding. A constant or rising PR is no finding, and one bad day among
  a flat run does not move the median slope.
- **Params:** `min_irradiance` 100, `min_pairs` 6, `max_gap` 0.1, `max_drop` 0.05,
  `min_days` 14, `severity` medium.
- **Evidence:** the group's base keys, `rule` (`declining_pr`), `days`, `slope_per_day`,
  `drop`, `first_pr`, `last_pr`, `limit` (`max_drop`), `from`, `to`.
- **Metrics:** none; the daily PR is check 36's `pr` metric on the same power series.
- **Not built:** a repair (triage decides); a separate step-change rule (check 32 judges the
  daily power peak against `ac_capacity`).
- **Limits:** the slope is fitted over all judged days of the window, so a step change and a
  slow decline look alike here, and a window shorter than `min_days` judged days is silent;
  the PR carries the same `ac_capacity` and gap limits as check 36.
- **Sources:** IEC 61724-1 performance ratio; research 02 §2 (performance ratio against the
  reference).

### 39. `energy.wind.event_log` — Turbine stoppages matched against the controller's event log
- **Dim:** plausibility. **Sev:** low. **Needs:** series group (turbine): one `power` series
  (a unit of power), one `wind_speed` series (m/s) and an `event_log` member with data (a
  series of event codes at their own timestamps; no unit — a unit skips the group naming the
  member and its unit, a missing or empty log skips with "no event log in the group");
  optionally a `temperature` series (°C).
- **Algorithm:** on the aligned grid of power and wind speed, the turbine's own curve gives
  every wind-speed bin (`bin_width` 0.5 m/s) with at least `min_bin` points a centre (the
  median power of its points). A point is a **stop point** when its power is usable and at or
  below `zero_power` × rated power, its wind speed is inside `[cut_in, cut_out]` and its
  bin's centre is above `zero_power` × rated power (a bin whose centre gives no power expects
  none there). A point whose power sample is `estimated` counts as flagged (ADR-0023): it is
  on the grid, gives no finding, ends a run and is in no episode's minutes; a power sample of
  `uncertain` or `bad` quality is not usable and not on the grid. Consecutive unflagged stop
  points of at least `min_duration` give an episode, its window `[first point, last point +
  grid)`. The **event log** is read as it is (never aligned or averaged): its usable samples
  with an integer code are the events. The log explains an episode when an event with a code
  in `codes` (any code when `codes` is empty) lies within `[start − match_before, end +
  match_after]`, both ends inclusive. An explained episode gives no finding. An episode the
  log does not explain gives one finding on the power series: `unlogged_icing` when the group
  has a `temperature` series with data and the mean of its usable samples inside the
  episode's window is at or below `temp_max` (default 0 °C), else `unlogged_stop`.
- **Params:** `temp_max` 0, `zero_power` 0.01, `bin_width` 0.5, `min_bin` 20, `min_duration`
  `30m`, `match_before` `15m`, `match_after` `15m`, `codes` `[]`, `severity` low; group
  params `rated_power`, `cut_in` (3), `cut_out` (25) as check 30.
- **Evidence:** the group's base keys, `rule` (`unlogged_stop`, `unlogged_icing`), `samples`,
  `from`, `to`, `rated_power`, `cut_in`, `cut_out`, `wind_speed_mean`, `match_before`,
  `match_after`, `codes`, `nearby_codes` (the distinct codes of the log's usable events
  inside the match window, sorted; empty when none); for `unlogged_icing` also
  `temperature_mean` and `temp_max`.
- **Metrics:** per UTC day on the power series `logged_minutes` (stop points of episodes the
  log explains, times the grid) and `unlogged_minutes` (stop points of episodes it does not).
- **Not built:** matching a `status` series instead of a log (the role `status` stays the
  IEC filter's, spec 069), a text message per code, and check 34's `icing_derate` episodes
  or check 30's `off_curve` points (S15-2 is closed with the stoppage correlation).
- **Limits:** a cold stop is still check 34's `icing_stop` as well (this check asks only
  whether the log has an entry); a stoppage whose wind-speed bin the turbine mostly stood
  still in has a centre of no power and is not judged (as check 30); `match_before` and
  `match_after` are the whole allowance — an event a moment further out is no near miss.
- **Sources:** turbine controller event and alarm logs (SCADA); IEC 61400-12-1 §8.1
  (non-operational data and filtering).

---

### 38. `tby.statistics_channels` — Implausible statistics: min above mean, max below mean, negative std
- **Dim:** plausibility. **Sev:** medium. **Needs:** series group (`statistics`): one `mean`
  series and at least one of `min`, `max` and `std`, all in the mean's unit (trimmed,
  compared without regard to case); a channel without data is optional and its rule does
  not run.
- **Algorithm:** the mean and the channels are aligned on the common grid (the coarsest
  expected interval, spec 008). In a bin where the mean and a channel have a usable finite
  value, with `a = tolerance × |mean|`: `min_above_mean` when `min − mean > a`,
  `max_below_mean` when `mean − max > a`, `negative_std` when `std < −a`. Flagged bins of
  one rule that follow each other on the grid for at least `min_duration` are one finding
  on the channel's series, with the bin whose excess is largest as its worst; a passing or
  empty bin ends a run.
- **Params:** `tolerance` 0.001 (a share of |mean|), `min_duration` `""` (one bin),
  `severity` medium.
- **Evidence:** the group's base keys, `rule` (`min_above_mean`, `max_below_mean`,
  `negative_std`), `channel` (`min`, `max`, `std`), `samples`, `worst_value`, `worst_mean`,
  `tolerance`, `worst_ts`, `from`, `to`.
- **Metrics:** per UTC day on the channel's series `implausible_samples` (bins of the day
  that violate its rule).
- **Limits:** the values are the grid's bin means: a channel on the mean's interval keeps
  its own values, a channel sampled finer than the mean is averaged into the bin and a min
  or max channel is smoothed by that; a member in another unit skips the group; the
  tolerance guards against rounding in stored aggregates and is a relative share of the
  mean, so a mean of 0 allows no deviation.
- **Sources:** IEC 61400-12-1 clause 8.4 statistics consistency; research 02 §5 (wind);
  ADR-0028.

---

### 40. `tby.choke_flow` — Choke open with no flow, or flow with the choke closed
- **Dim:** consistency. **Sev:** medium. **Needs:** series group (`well`) with a `choke`
  member (opening, %) and a `flow` member (the flow the choke controls: gas-lift or
  production, its own unit) beside the group's `state` (spec 073); both optional in the kind,
  at most one each (spec 077). A group without both is not judged and not skipped.
- **Algorithm:** the choke and the flow are aligned on the common grid (the coarsest expected
  interval, spec 008); bins in a shut-in window of the group's `state` member are left out.
  In a bin with both values: `flow_while_closed` when the choke is at or below `closed_at`
  and |flow| is above `zero_flow`; `choke_open_no_flow` when the choke is above `open_at` and
  |flow| is at or below `zero_flow`; opening between the two (throttled) is no verdict and
  ends a run, as a bin without both values and a shut-in bin do. Consecutive bins of one rule
  for at least `min_duration` are one finding on the choke's series, with the bin violating
  the rule most as its worst.
- **Params:** `open_at` 0.5 (%), `closed_at` 0.0 (%), `zero_flow` 0.0, `min_duration` `"1h"`,
  `severity` medium.
- **Evidence:** the group's base keys, `partner` (the flow's id), `rule`
  (`choke_open_no_flow`, `flow_while_closed`), `samples`, `choke`, `flow`, `open_at`,
  `closed_at`, `zero_flow`, `worst_ts`, `from`, `to`.
- **Metrics:** per UTC day on the choke's series `choke_open_no_flow_samples` and
  `flow_while_closed_samples`.
- **Limits:** one choke and one flow per group, so a well with a gas-lift and a production
  pair uses two groups; the opening is read in %, not from a valve state; the shut-in mask
  is the group's own `state` (a well shut in by a downhole valve may keep its gas-lift choke
  open with no flow).
- **Sources:** research 05 §1 ("Choke vs flow"); Petrobras 3W 2.0.0 (ABER-CKGL, QGL); spec
  077.

### 41. `tby.meter_factor_drift` — Meter factor from the proving history repeats, jumps or drifts beyond API MPMS Ch. 4
- **Dim:** accuracy. **Sev:** medium. **Needs:** series group (`proving`): one `factor`
  series (the meter factor of each proving, one sample per proving), one `min` and one `max`
  series (the lowest and highest factor of that proving's five prover runs), all in the
  factor's unit (a meter factor is dimensionless).
- **Algorithm:** the members are aligned on the common grid (spec 008); every bin where all
  three have a usable finite value is one **proving**, judged in proving order. Three rules:
  `repeatability` when (max − min) / |factor| exceeds `repeatability_pct` (0.05 % — the API
  MPMS Chapter 4 limit for five consecutive prover runs); `jump` when the factor changes
  from the previous proving by more than `jump_pct` (0.05 %) of the previous factor;
  `drift` when at least `drift_provings` (3) provings in a row move in one direction and
  their total change exceeds `drift_pct` (0.05 %); each directional run is its own finding.
  Consecutive flagged provings of a rule are one finding on the factor series; its window
  runs from the first to the last flagged proving plus one grid step. A proving missing any of
  its three values is not judged and breaks the sequence: it is skipped, not bridged (a jump
  or drift step is judged only between adjacent provings, and a run of flagged provings ends
  at the gap). When no grid can be chosen from the members, the three are joined on exact
  timestamps. A factor of 0 has no relative change.
- **Params:** `repeatability_pct` 0.05, `jump_pct` 0.05, `drift_provings` 3, `drift_pct`
  0.05, `grid` `auto`, `severity` medium.
- **Evidence:** the group's base keys, `rule` (`repeatability`, `jump`, `drift`); for
  `repeatability` `repeatability_pct`, `limit_pct`, `factor`, `min_factor`, `max_factor`; for
  `jump` `jump_pct`, `limit_pct`, `from_factor`, `to_factor`, `direction`; for `drift`
  `drift_pct`, `limit_pct`, `from_factor`, `to_factor`, `direction`; `n_provings`,
  `duration_ns`.
- **Metrics:** per UTC day on the factor series `meter_factor:<group>` (the day's mean
  factor).
- **Limits:** a proving is a sample, not an interval: `affected_fraction` is the span of the
  flagged provings over the evaluation window, so one proving's finding is small; the
  repeatability is the range of the runs over their mean (max − min) / |factor| — a standard
  repeatability definition, not a standard deviation; a factor of 0 has no relative change.
- **Sources:** API MPMS Chapter 4 (proving: five consecutive runs within 0.05 %
  repeatability, meter factor uncertainty ±0.027 % at 95 %); research 05 §3; ADR-0032.

---

### 42. `tby.alarm_kpis` — Alarm flood, chattering and stale alarms (EEMUA 191 / ISA-18.2)
- **Dim:** plausibility. **Sev:** medium. **Needs:** series group (`alarm`): the alarm state
  series of one operator area, one series per alarm point (`member` role), each a usable
  sample at or below `active_above` (0.5) being inactive and above it active.
- **Algorithm:** the members are aligned on the common grid (spec 008). A bin is active,
  inactive or unknown (no usable sample); an **activation** is an active bin whose previous
  bin is not known to be active. `flood`: more than `flood_count` (10) activations of any
  members within any `flood_window` (10m) — marked activations closer than the window merge
  into one episode, reported on the member with the most of them, its window from the first
  to the last activation plus one grid step. `chattering`: per member, `chatter_repeats` (3)
  or more activations each within `chatter_interval` (1m) of the previous one. `stale`: per
  member, active without a break for longer than `stale_after` (24h). An unknown bin breaks
  a stale run and a sequence of chatter gaps.
- **Params:** `active_above` 0.5, `flood_count` 10, `flood_window` `10m`, `chatter_repeats`
  3, `chatter_interval` `1m`, `stale_after` `24h`, `grid` `auto`, `severity` medium.
- **Evidence:** the group's base keys, `rule` (`flood`, `chattering`, `stale`); for `flood`
  `alarms`, `series`, `flood_count`, `flood_window_ns`, `duration_ns`, `lead`; for
  `chattering` `activations`, `chatter_repeats`, `chatter_interval_ns`, `duration_ns`; for
  `stale` `duration_ns`, `stale_after_ns`.
- **Metrics:** per UTC day on the first member `alarm_count:<group>` (activations of all
  members that day).
- **Limits:** flood, chattering and stale are independent and may all fire for one area; a
  state series sampled coarser than the alarm's pulse can miss an activation (the grid is the
  coarsest expected interval); an alarm active at the start of the window counts its first
  active bin as an activation; the KPIs look at the alarm states, not at acknowledgements.
- **Sources:** EEMUA 191 and ISA-18.2 (about one alarm per 10 minutes per operator in steady
  state, alarm flood > 10 in 10 minutes, chattering, stale and fleeting alarms as KPIs);
  research 05 §7; ADR-0032.

---
---

## Suggested repair per check

Each finding offers the repair operations that make sense for it; the user or a RepairFlow
chooses. Operations are implemented in `core::repair` and always produce lineage.

| Finding from | Offered operations (default first) |
|---|---|
| 1 completeness, 4 timestamp_integrity | `impute.linear` (gaps ≤ 2 h), `impute.like_day` (longer gaps, metering), `impute.seasonal` (strong seasonality), `impute.kalman`; a PV plant's power or an irradiance: `impute.clear_sky`; a turbine's power with a wind speed at it: `impute.power_curve`; duplicates: `dedupe.keep_first` / `dedupe.mean` |
| 5 sampling_regularity, 28 pv.time_shift | `align.resample` to expected interval; `align.shift` by detected offset; `align.timezone` reassign |
| 6 quality_flags | `mask.by_quality` (drop bad/uncertain), then imputation as above |
| 7 value_type, 9 physical_range, 11 non_negative, 27 pv.irradiance_limits, 31 pv.clearsky, 33 wind.speed_limits | `mask.window` (drop), `clamp` to limits, `impute.*` |
| 8 flatline, 17 interpolation_artifacts | `mask.window`, `impute.*` (never keep the flat run as real data) |
| 12 scale_shift | `transform.scale` / `transform.affine` (undo ×1000, °F→°C) on the affected segment |
| 13 spikes, 14 rate_of_change | `mask.points` then `impute.linear`; `filter.hampel` for automated flows |
| 15 noise_level | `filter.median` / `filter.savgol` (produces a smoothed layer, raw kept) |
| 18 level_drift, 23 redundant_disagreement | `transform.offset` (bias removal vs reference), `replace.with_reference` (use redundant sensor) |
| 20 changepoint, 32 pv.capacity_shift | no repair; triage decides "accept and re-baseline" or "mask segment" |
| 24 balance_residual, 25 register_reconciliation | `reconcile.balance` (data reconciliation distributing the residual by measurement uncertainty), `replace.with_register_apportionment` |
| 29 pv.clipping, 30 wind.power_curve_outlier | `mask.window` tagged as curtailment/clipping (excluded from performance KPIs, not treated as missing) |
| 35 pv.reference_ratio, 36 pv.performance_ratio, 37 pv.performance_trend, 39 wind.event_log | no repair; triage decides (clean the sensor, recalibrate or accept) |
| 38 statistics_channels | no repair; the statistics themselves are unusable, triage decides (mask the interval or fix the aggregation at the source) |
| 40 choke_flow | no repair; triage decides (fix the tag mapping, the choke position or the meter at the source) |
| 41 meter_factor_drift, 42 alarm_kpis | no repair; triage decides (re-prove or recalibrate the meter, clean the alarm configuration) |

Implemented in `core::repair` so far: `mask`, `clamp`, `dedupe`, `impute.linear`,
`impute.like_day` (spec 034), `impute.seasonal` and `impute.kalman` (spec 061),
`impute.clear_sky` and `impute.power_curve` (spec 066), `impute.zero`,
`impute.previous_year` and `impute.precedence` (spec 057), `align.resample` and
`transform.affine`. `impute.seasonal` takes the period as a parameter (a
day by default) and shifts the rhythm to the level at the edges of the gap; `impute.kalman`
smooths a local level between the samples around the gap, with the rhythm added when a period
is given, and does not extrapolate. `impute.clear_sky` fills a series that has a location
with the site's clear-sky curve: zero at night, by day the curve times the ratio the series
had to it at the same time on the neighbouring days, at the level of the rest of the same
day when enough of that day is there. `impute.power_curve` fills a turbine's power from the
wind speed of its `turbine` group, on the median power per wind-speed bin of the turbine's
own data, and does not extend that curve beyond its bins. The other names in the table are
planned.

## Implementation order (R1)

| Sprint | Checks | Why first |
|---|---|---|
| 1 | 1, 2, 4, 5, 7, 8, 9, 11 | Structural checks; no baseline needed; catch the majority of real incidents |
| 2 | baseline profile; 6, 10, 13, 14, 16, 17 | Profile unlocks adaptive thresholds |
| 3 | 3, 12, 15, 18, 19, 20 | Drift/change family |
| 4 | 21, 22, 23, 24 | Cross-series; needs related-series metadata |
| 5 | 25–30 | Energy pack; needs asset metadata (lat/lon, capacity, registers). |
| 6 | repair ops: mask, clamp, dedupe, impute.linear, impute.like_day, align.resample, transform.affine | Manual corrections from the chart with lineage, corrected layer, re-scoring |

## Deferred to R2+ (from the research list)

Forecast-residual anomalies (foundation models), subsequence/pattern anomalies (Matrix
Profile), soft-sensor residuals, calibration-event detection, fleet/population baselines,
digital-tag chattering, metadata validity (catalogue-level), row-count anomalies (source
level), PMU STAT-word decoding and TVE, CGMES SHACL validation, BESS SOC/cell-spread checks,
district-heating supply/return consistency, market-data interval count per delivery day.
