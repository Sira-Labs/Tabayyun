//! `tabayyun bench detect` (spec 052): the detection benchmark.
//!
//! For each built-in single-series check that has a scenario here: generate a synthetic
//! series with one injected fault of the kind that check exists for, run the check, and
//! count the series where a finding overlaps the fault; then run the same check on clean
//! series of the same shape and count where it fires. The rates per check are the
//! benchmark's answer to "≥95 % detection at ≤2 % false positives per check".
//!
//! The scenario table is plain Rust: a check id, a fault name, and a builder that returns
//! the frame and the window the fault occupies. The published table lives in
//! `docs/detection-benchmark.md`; a check that has no scenario is printed as not covered
//! with the reason, so a partial pass is never read as all checks.

use clap::{Args, ValueEnum};
use serde::Serialize;
use std::time::Instant;
use tabayyun_core::synth::{self, inject, Rng, SynthSpec};
use tabayyun_core::time::{NS_PER_DAY, NS_PER_HOUR, NS_PER_MIN, NS_PER_SEC};
use tabayyun_core::{
    Check, CheckContext, Error, Profile, Quality, Registry, SeriesFrame, SeriesMeta, Window,
};

/// The criterion the roadmap names for every check (story S13-6).
pub const MIN_DETECTION: f64 = 0.95;
pub const MAX_FALSE_POSITIVE: f64 = 0.02;

const SAMPLES_PER_DAY: usize = 1440;

#[derive(Clone, Copy, Debug, PartialEq, Eq, ValueEnum)]
pub enum Format {
    Text,
    Markdown,
    Json,
}

#[derive(Args, Clone, Debug)]
pub struct BenchDetectArgs {
    /// Synthetic series per scenario: N with the injected fault and N clean.
    #[arg(long, default_value_t = 100)]
    pub series: usize,
    /// Series `i` of every scenario is generated from `seed + i`.
    #[arg(long, default_value_t = 42)]
    pub seed: u64,
    /// Run only the scenario of this check id.
    #[arg(long)]
    pub check: Option<String>,
    /// Table format.
    #[arg(long, value_enum, default_value_t = Format::Text)]
    pub format: Format,
    /// Alias of `--format json`.
    #[arg(long)]
    pub json: bool,
}

/// The window a scenario's fault occupies, in ns since the epoch.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Mark {
    pub start: i64,
    pub end: i64,
}

impl Mark {
    fn new(start: i64, end: i64) -> Self {
        Self { start: start.max(i64::MIN + 1), end: end.max(start.saturating_add(1)) }
    }

    /// Half-open overlap with a finding's window.
    fn overlaps(&self, w: &Window) -> bool {
        w.start < self.end && self.start < w.end
    }
}

/// One built frame: the series the check sees, the fault's window (faulted half only) and
/// an explicit `now` when the scenario moves it.
struct Built {
    frame: SeriesFrame,
    mark: Option<Mark>,
    now_ns: Option<i64>,
}

impl Built {
    fn new(frame: SeriesFrame, mark: Option<Mark>) -> Self {
        Self { frame, mark, now_ns: None }
    }

    fn with_now(mut self, now_ns: i64) -> Self {
        self.now_ns = Some(now_ns);
        self
    }
}

/// A scenario: one check, one injected fault, and how to build either half.
pub struct Scenario {
    pub check: &'static str,
    pub fault: &'static str,
    build: fn(u64, bool) -> Built,
}

#[derive(Debug, Clone, Serialize)]
pub struct ScenarioReport {
    pub check: String,
    pub fault: String,
    pub series: usize,
    pub injected: u64,
    pub detected: u64,
    pub detection_rate: f64,
    pub clean_series: usize,
    pub false_positives: u64,
    /// Findings of the check on the clean series, summed (a series may have more than one).
    pub findings_on_clean: u64,
    pub false_positive_rate: f64,
    pub meets_criterion: bool,
    pub seconds: f64,
}

#[derive(Debug, Clone, Serialize)]
pub struct Criteria {
    pub min_detection: f64,
    pub max_false_positive: f64,
}

#[derive(Debug, Clone, Serialize)]
pub struct NotCovered {
    pub check: String,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct DetectReport {
    pub series_per_scenario: usize,
    pub seed: u64,
    pub criteria: Criteria,
    pub scenarios: Vec<ScenarioReport>,
    pub not_covered: Vec<NotCovered>,
    pub all_meet: bool,
}

// ---------------------------------------------------------------------------------------
// Frames and injectors the scenarios share
// ---------------------------------------------------------------------------------------

/// A clean synthetic series of `days` days at one sample per minute; `seed` varies the
/// noise and the injected positions.
fn base(days: usize, seed: u64, id: &str) -> SeriesFrame {
    synth::generate(&SynthSpec {
        series_id: id.into(),
        n: days * SAMPLES_PER_DAY,
        seed,
        ..SynthSpec::default()
    })
}

/// `len` samples from `from` reach the historian `lag_ns` late (latency).
fn late(f: &SeriesFrame, lag_ns: i64) -> SeriesFrame {
    let ingest: Vec<i64> = f.ts.iter().map(|t| t.saturating_add(lag_ns)).collect();
    f.clone().with_ingest_ts(ingest).expect("ingest length matches the frame")
}

/// Drop samples from index `from` on except every `step`-th (interval change).
fn thin(f: &mut SeriesFrame, from: usize, step: usize) {
    let keep: Vec<usize> = (0..f.len()).filter(|i| *i < from || (*i - from).is_multiple_of(step)).collect();
    f.ts = keep.iter().map(|&i| f.ts[i]).collect();
    f.values = keep.iter().map(|&i| f.values[i]).collect();
    f.quality = keep.iter().map(|&i| f.quality[i]).collect();
    if let Some(ingest) = &f.ingest_ts {
        f.ingest_ts = Some(keep.iter().map(|&i| ingest[i]).collect());
    }
}

/// Round values from `from` on to a multiple of `factor` (resolution loss).
fn quantize(f: &mut SeriesFrame, from: usize, factor: f64) {
    for v in f.values.iter_mut().skip(from) {
        *v = (*v / factor).round() * factor;
    }
}

/// A window the fault occupies, from the first to the last timestamp it touches.
fn mark_of(f: &SeriesFrame, from: usize, len: usize) -> Mark {
    let to = (from + len).min(f.len()) - 1;
    Mark::new(f.ts[from], f.ts[to].saturating_add(NS_PER_MIN))
}

// ---------------------------------------------------------------------------------------
// The scenario table
// ---------------------------------------------------------------------------------------

/// Every scenario of this pass, in the order the rows are printed.
pub fn scenarios() -> Vec<Scenario> {
    vec![
        Scenario {
            check: "tby.completeness",
            fault: "30-minute gap",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-completeness");
                let mut mark = None;
                if faulted {
                    let (s, e) = inject::gap(&mut f, 200, 30);
                    mark = Some(Mark::new(s, e));
                }
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.staleness",
            fault: "series ends 2 h before now",
            build: |seed, faulted| {
                let f = base(1, seed, "detect-staleness");
                let last = f.last_ts().unwrap_or(0);
                if faulted {
                    let now = last + 2 * NS_PER_HOUR;
                    Built::new(f, Some(Mark::new(last, now))).with_now(now)
                } else {
                    Built::new(f, None)
                }
            },
        },
        Scenario {
            check: "tby.latency",
            fault: "every sample 5 min late",
            build: |seed, faulted| {
                let f = base(1, seed, "detect-latency");
                let lag = if faulted { 5 * NS_PER_MIN } else { 0 };
                let f = late(&f, lag);
                let mark =
                    faulted.then(|| Mark::new(f.ts[0], f.last_ts().unwrap_or(0).saturating_add(NS_PER_MIN)));
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.timestamp_integrity",
            fault: "conflicting duplicate of one sample",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-timestamp-integrity");
                let mut mark = None;
                if faulted {
                    let t = f.ts[10];
                    inject::conflicting_duplicate(&mut f, 10, 1.0);
                    mark = Some(Mark::new(t, t.saturating_add(NS_PER_MIN)));
                }
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.sampling_regularity",
            fault: "last day at 5-minute interval",
            build: |seed, faulted| {
                let mut f = base(3, seed, "detect-sampling");
                let cut = 2 * SAMPLES_PER_DAY;
                let mut mark = None;
                if faulted {
                    thin(&mut f, cut, 5);
                    mark = Some(Mark::new(f.ts[cut], f.last_ts().unwrap_or(0).saturating_add(NS_PER_MIN)));
                }
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.value_type",
            fault: "run of 50 NaNs",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-value-type");
                let mark = faulted.then(|| {
                    inject::nans(&mut f, 100, 50);
                    mark_of(&f, 100, 50)
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.flatline",
            fault: "2-hour flatline",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-flatline");
                let mark = faulted.then(|| {
                    inject::flatline(&mut f, 300, 120);
                    mark_of(&f, 300, 120)
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.physical_range",
            fault: "5 values at 250 %",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-physical-range");
                f.meta.unit = Some("%".into());
                let mark = faulted.then(|| {
                    inject::set(&mut f, 300, 5, 250.0);
                    mark_of(&f, 300, 5)
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.non_negative",
            fault: "3 values at -5 m3/h",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-non-negative");
                f.meta.unit = Some("m3/h".into());
                let mark = faulted.then(|| {
                    inject::set(&mut f, 400, 3, -5.0);
                    mark_of(&f, 400, 3)
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.quality_flags",
            fault: "20 bad-quality samples",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-quality-flags");
                let mark = faulted.then(|| {
                    inject::quality(&mut f, 100, 20, Quality::Bad);
                    mark_of(&f, 100, 20)
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.operational_range",
            fault: "40 values at 95 against the baseline",
            build: |seed, faulted| {
                let mut f = base(2, seed, "detect-operational-range");
                let mark = faulted.then(|| {
                    inject::set(&mut f, 1000, 40, 95.0);
                    mark_of(&f, 1000, 40)
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.spikes",
            fault: "one spike of 10",
            build: |seed, faulted| {
                let mut f = base(2, seed, "detect-spikes");
                let mut mark = None;
                if faulted {
                    let mut rng = Rng::new(seed ^ 0x5EED);
                    let idx = inject::spikes(&mut f, &mut rng, 1, 10.0);
                    let i = idx[0];
                    mark = Some(Mark::new(f.ts[i], f.ts[i].saturating_add(1)));
                }
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.rate_of_change",
            fault: "step of 30 units in one minute",
            build: |seed, faulted| {
                let mut f = base(2, seed, "detect-rate-of-change");
                let mut mark = None;
                if faulted {
                    inject::set(&mut f, 1000, 30, 80.0);
                    mark = Some(Mark::new(f.ts[999], f.ts[1031.min(f.len() - 1)].saturating_add(NS_PER_MIN)));
                }
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.resolution_loss",
            fault: "last day rounded to 5 units",
            build: |seed, faulted| {
                let mut f = base(3, seed, "detect-resolution-loss");
                let from = 2 * SAMPLES_PER_DAY;
                let mark = faulted.then(|| {
                    quantize(&mut f, from, 5.0);
                    Mark::new(f.ts[from], f.last_ts().unwrap_or(0).saturating_add(NS_PER_MIN))
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.interpolation_artifacts",
            fault: "500 samples replaced by a straight line",
            build: |seed, faulted| {
                let mut f = base(1, seed, "detect-interpolation");
                let mut mark = None;
                if faulted {
                    let (a, b) = (f.values[500], f.values[1000]);
                    for (k, v) in f.values[500..1000].iter_mut().enumerate() {
                        *v = a + (b - a) * k as f64 / 500.0;
                    }
                    mark = Some(Mark::new(f.ts[500], f.ts[1000]));
                }
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.scale_shift",
            fault: "last day multiplied by 1000",
            build: |seed, faulted| {
                let mut f = base(3, seed, "detect-scale-shift");
                let from = 2 * SAMPLES_PER_DAY;
                let mark = faulted.then(|| {
                    inject::scale(&mut f, from, SAMPLES_PER_DAY, 1000.0);
                    Mark::new(f.ts[from], f.last_ts().unwrap_or(0).saturating_add(NS_PER_MIN))
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.noise_level",
            fault: "day 3 four times noisier",
            build: |seed, faulted| {
                let mut f = base(4, seed, "detect-noise-level");
                let from = 2 * SAMPLES_PER_DAY;
                let mark = faulted.then(|| {
                    let mut rng = Rng::new(seed ^ 0x11);
                    for v in f.values.iter_mut().skip(from).take(SAMPLES_PER_DAY) {
                        *v += 2.0 * rng.normal();
                    }
                    Mark::new(f.ts[from], f.ts[from + SAMPLES_PER_DAY])
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.level_drift",
            fault: "0.6 units per day of trend over 14 days",
            build: |seed, faulted| {
                let mut f = base(14, seed, "detect-level-drift");
                let mut mark = None;
                if faulted {
                    for (k, v) in f.values.iter_mut().enumerate() {
                        *v += 0.01 * k as f64 / SAMPLES_PER_DAY as f64 * 60.0;
                    }
                    mark = Some(Mark::new(f.ts[0], f.last_ts().unwrap_or(0).saturating_add(NS_PER_MIN)));
                }
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.distribution_drift",
            fault: "last day shifted by 6 units",
            build: |seed, faulted| {
                let mut f = base(3, seed, "detect-distribution-drift");
                let from = 2 * SAMPLES_PER_DAY;
                let mark = faulted.then(|| {
                    for v in f.values.iter_mut().skip(from) {
                        *v += 6.0;
                    }
                    Mark::new(f.ts[from], f.last_ts().unwrap_or(0).saturating_add(NS_PER_MIN))
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.changepoint",
            fault: "step of 8 units after day 12",
            build: |seed, faulted| {
                let mut f = base(20, seed, "detect-changepoint");
                let from = 12 * SAMPLES_PER_DAY;
                let mark = faulted.then(|| {
                    for v in f.values.iter_mut().skip(from) {
                        *v += 8.0;
                    }
                    Mark::new(f.ts[from], f.ts[from].saturating_add(NS_PER_DAY))
                });
                Built::new(f, mark)
            },
        },
        Scenario {
            check: "tby.seasonality_break",
            fault: "week 5 flat in a 6-week hourly load series",
            build: |seed, faulted| {
                let weeks = 6usize;
                let hours = 24 * 7;
                let t0 = 1_700_000_000 * NS_PER_SEC;
                let mut rng = Rng::new(seed);
                let mut ts = Vec::with_capacity(weeks * hours);
                let mut values = Vec::with_capacity(weeks * hours);
                for i in 0..weeks * hours {
                    let week = i / hours;
                    let flat = faulted && week == 4;
                    let base = if flat {
                        50.0
                    } else {
                        50.0 + 10.0 * (i as f64 / 24.0 * std::f64::consts::TAU).sin()
                    };
                    ts.push(t0 + i as i64 * NS_PER_HOUR);
                    values.push(base + 0.5 * rng.normal());
                }
                let mark = faulted.then(|| Mark::new(t0 + 4 * 7 * NS_PER_DAY, t0 + 5 * 7 * NS_PER_DAY));
                let f = SeriesFrame::with_default_quality(SeriesMeta::new("detect-seasonality"), ts, values)
                    .expect("hourly frame lengths match");
                Built::new(f, mark)
            },
        },
    ]
}

/// The checks of the catalogue that have no scenario in this pass, with the reason.
/// Derived from the registry so that a check added to the core cannot quietly stay out
/// of either the table or this list: the test `every_builtin_is_covered_or_listed` fails
/// until a scenario or a reason is added.
pub fn not_covered(covered: &[Scenario]) -> Vec<NotCovered> {
    let ids = Registry::builtin_ids().iter().chain(Registry::cross_builtin_ids().iter());
    let mut out = Vec::new();
    for id in ids {
        if covered.iter().any(|s| scenario_covers(s, id)) {
            continue;
        }
        out.push(NotCovered { check: (*id).to_string(), reason: reason(id).into() });
    }
    out
}

/// A scenario covers its check id; the jitter scenario is a second scenario of the same
/// check as the interval-change one.
fn scenario_covers(s: &Scenario, id: &str) -> bool {
    s.check == id
}

fn reason(id: &str) -> &'static str {
    match id {
        "energy.metering.usage_plausibility" => {
            "needs a metering series (energy unit, kind not counter); follow-up in TASKS.md"
        }
        "energy.pv.irradiance_limits" => {
            "needs PV metadata (W/m², latitude and longitude); follow-up in TASKS.md"
        }
        "energy.pv.time_shift" => {
            "needs PV metadata (power or W/m², latitude and longitude); follow-up in TASKS.md"
        }
        "energy.pv.clipping" => "needs PV metadata (ac_capacity, power series); follow-up in TASKS.md",
        "energy.pv.clearsky" => "needs PV metadata (W/m² GHI, latitude and longitude); follow-up in TASKS.md",
        "energy.pv.capacity_shift" => "needs PV metadata (ac_capacity, power series); follow-up in TASKS.md",
        "energy.wind.speed_limits" => "needs a wind-speed series (m/s); follow-up in TASKS.md",
        "energy.wind.icing" => "needs a turbine group with a temperature series; follow-up in TASKS.md",
        "energy.wind.event_log" => "needs a turbine group with an event log; follow-up in TASKS.md",
        "tby.statistics_channels" => {
            "needs a statistics group (a mean with a min, max or std channel); follow-up in TASKS.md"
        }
        _ if Registry::cross_builtin_ids().contains(&id) => {
            "needs a series group (two or more series); group scenarios are a follow-up in TASKS.md"
        }
        _ => "no scenario in this pass; follow-up in TASKS.md",
    }
}

// ---------------------------------------------------------------------------------------
// Running the benchmark
// ---------------------------------------------------------------------------------------

fn ctx(frame: &SeriesFrame, profile: &Profile, now_ns: Option<i64>) -> CheckContext {
    let c = CheckContext::from_frame(frame).with_profile(profile.clone());
    match now_ns {
        Some(t) => c.with_now(t),
        None => c,
    }
}

fn skipped_error(check: &str, out: &tabayyun_core::CheckOutput) -> Option<String> {
    out.skipped.first().map(|(_, field)| format!("check {check} was skipped: missing metadata `{field}`"))
}

/// Run the check on one frame; a check that reports it cannot judge is an error of the
/// scenario, never a silent zero.
fn run_one(
    check: &dyn Check,
    frame: &SeriesFrame,
    ctx: &CheckContext,
    id: &str,
    half: &str,
    seed: u64,
) -> Result<tabayyun_core::CheckOutput, String> {
    match check.run(frame, ctx) {
        Ok(out) => match skipped_error(id, &out) {
            Some(msg) => Err(msg),
            None => Ok(out),
        },
        Err(Error::MissingMetadata { field, .. }) => {
            Err(format!("check {id} was skipped on {half} series {seed}: missing metadata `{field}`"))
        }
        Err(e) => Err(format!("check {id} on {half} series {seed}: {e}")),
    }
}

/// Run one scenario: `series` faulted series and the same number of clean ones.
pub fn run_scenario(s: &Scenario, series: usize, seed_base: u64) -> Result<ScenarioReport, String> {
    let started = Instant::now();
    let check = Registry::build(s.check, &serde_json::Value::Null)
        .map_err(|e| format!("cannot build check {}: {e}", s.check))?;
    let mut detected = 0u64;
    let mut false_positives = 0u64;
    let mut findings_on_clean = 0u64;
    for i in 0..series {
        let seed = seed_base.wrapping_add(i as u64);
        let clean = (s.build)(seed, false);
        let profile = Profile::compute(&clean.frame);
        let clean_ctx = ctx(&clean.frame, &profile, clean.now_ns);
        let out = run_one(check.as_ref(), &clean.frame, &clean_ctx, s.check, "clean", seed)?;
        if out.findings.iter().any(|f| f.check_id == s.check) {
            false_positives += 1;
        }
        findings_on_clean += out.findings.iter().filter(|f| f.check_id == s.check).count() as u64;
        let faulted = (s.build)(seed, true);
        let mark = faulted
            .mark
            .ok_or_else(|| format!("scenario {} has no fault mark on its faulted half", s.check))?;
        let faulted_ctx = ctx(&faulted.frame, &profile, faulted.now_ns);
        let out = run_one(check.as_ref(), &faulted.frame, &faulted_ctx, s.check, "faulted", seed)?;
        if out.findings.iter().any(|f| f.check_id == s.check && mark.overlaps(&f.window)) {
            detected += 1;
        }
    }
    let detection_rate = detected as f64 / series as f64;
    let false_positive_rate = false_positives as f64 / series as f64;
    Ok(ScenarioReport {
        check: s.check.to_string(),
        fault: s.fault.to_string(),
        series,
        injected: series as u64,
        detected,
        detection_rate,
        clean_series: series,
        false_positives,
        findings_on_clean,
        false_positive_rate,
        meets_criterion: detection_rate >= MIN_DETECTION && false_positive_rate <= MAX_FALSE_POSITIVE,
        seconds: started.elapsed().as_secs_f64(),
    })
}

/// Run the benchmark. Errors are sentences for the user (exit code 2 in `main`).
pub fn run(args: &BenchDetectArgs) -> Result<DetectReport, String> {
    if args.series == 0 {
        return Err("--series must be at least 1".into());
    }
    let all = scenarios();
    let chosen: Vec<Scenario> = match &args.check {
        Some(id) => {
            let found: Vec<Scenario> = all.into_iter().filter(|s| s.check == id).collect();
            if found.is_empty() {
                let mut ids: Vec<&str> = scenarios().iter().map(|s| s.check).collect();
                ids.sort_unstable();
                ids.dedup();
                return Err(format!(
                    "--check {id}: no scenario for that check; scenarios exist for {}",
                    ids.join(", ")
                ));
            }
            found
        }
        None => all,
    };
    let covered: Vec<Scenario> = scenarios();
    let mut reports = Vec::with_capacity(chosen.len());
    for s in &chosen {
        reports.push(run_scenario(s, args.series, args.seed)?);
    }
    let all_meet = reports.iter().all(|r| r.meets_criterion);
    Ok(DetectReport {
        series_per_scenario: args.series,
        seed: args.seed,
        criteria: Criteria { min_detection: MIN_DETECTION, max_false_positive: MAX_FALSE_POSITIVE },
        scenarios: reports,
        not_covered: if args.check.is_some() { Vec::new() } else { not_covered(&covered) },
        all_meet,
    })
}

impl DetectReport {
    /// The fixed-width table of `--format text`.
    pub fn text(&self) -> String {
        let mut s = String::new();
        s.push_str(&format!(
            "Detection benchmark: {} series per scenario (faulted and clean), seed {}\n\
             Criterion: detection ≥ {:.0} %, false positives ≤ {:.0} %\n\n",
            self.series_per_scenario,
            self.seed,
            self.criteria.min_detection * 100.0,
            self.criteria.max_false_positive * 100.0,
        ));
        s.push_str(&format!(
            "{:<38} {:<44} {:>8} {:>8} {:>9} {:>6} {:>6} {:>8}  {}\n",
            "check", "fault", "injected", "detected", "detection", "clean", "fp", "fp rate", "meets"
        ));
        for r in &self.scenarios {
            s.push_str(&format!(
                "{:<38} {:<44} {:>8} {:>8} {:>8.1}% {:>6} {:>6} {:>7.1}%  {}\n",
                r.check,
                r.fault,
                r.injected,
                r.detected,
                r.detection_rate * 100.0,
                r.clean_series,
                r.false_positives,
                r.false_positive_rate * 100.0,
                if r.meets_criterion { "yes" } else { "NO" },
            ));
        }
        if !self.not_covered.is_empty() {
            s.push_str("\nNot covered in this pass:\n");
            for n in &self.not_covered {
                s.push_str(&format!("- {} — {}\n", n.check, n.reason));
            }
        }
        s
    }

    /// The Markdown table of `--format markdown` (for `docs/detection-benchmark.md`).
    pub fn markdown(&self) -> String {
        let mut s = String::new();
        s.push_str("| Check | Injected fault | Injected | Detected | Detection | Clean | False positives | FP rate | Meets |\n");
        s.push_str("|---|---|---:|---:|---:|---:|---:|---:|---|\n");
        for r in &self.scenarios {
            s.push_str(&format!(
                "| `{}` | {} | {} | {} | {:.1} % | {} | {} | {:.1} % | {} |\n",
                r.check,
                r.fault,
                r.injected,
                r.detected,
                r.detection_rate * 100.0,
                r.clean_series,
                r.false_positives,
                r.false_positive_rate * 100.0,
                if r.meets_criterion { "yes" } else { "**no**" },
            ));
        }
        if !self.not_covered.is_empty() {
            s.push_str("\nNot covered in this pass:\n\n");
            for n in &self.not_covered {
                s.push_str(&format!("- `{}` — {}\n", n.check, n.reason));
            }
        }
        s
    }

    /// One JSON object (the `--format json` output).
    pub fn json(&self) -> String {
        serde_json::to_string(self).unwrap_or_else(|e| format!("{{\"error\":\"{e}\"}}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row<'a>(r: &'a DetectReport, check: &str) -> &'a ScenarioReport {
        r.scenarios.iter().find(|s| s.check == check).expect("a row for the check")
    }

    #[test]
    fn flatline_scenario_detects_and_is_clean_on_clean_series() {
        let args = BenchDetectArgs {
            series: 5,
            seed: 42,
            check: Some("tby.flatline".into()),
            format: Format::Text,
            json: false,
        };
        let r = run(&args).unwrap();
        let row = row(&r, "tby.flatline");
        assert_eq!(row.detected, 5, "{}", r.text());
        assert_eq!(row.false_positives, 0, "{}", r.text());
        assert!(row.meets_criterion);
    }

    #[test]
    fn a_scenario_whose_fault_the_check_cannot_see_detects_nothing() {
        fn build(seed: u64, faulted: bool) -> Built {
            let f = base(1, seed, "no-fault");
            let last = f.last_ts().unwrap_or(0);
            let mark = faulted.then(|| Mark::new(last + 10 * NS_PER_HOUR, last + 11 * NS_PER_HOUR));
            Built::new(f, mark)
        }
        let s = Scenario { check: "tby.completeness", fault: "none", build };
        let r = run_scenario(&s, 4, 42).unwrap();
        assert_eq!(r.detected, 0);
        assert_eq!(r.false_positives, 0);
        assert!(!r.meets_criterion);
    }

    #[test]
    fn a_skipped_check_is_an_error() {
        fn build(seed: u64, faulted: bool) -> Built {
            // No unit: non_negative refuses to judge and reports MissingMetadata.
            let f = base(1, seed, "no-unit");
            let mut f = f;
            let mark = faulted.then(|| {
                inject::set(&mut f, 400, 3, -5.0);
                mark_of(&f, 400, 3)
            });
            Built::new(f, mark)
        }
        let s = Scenario { check: "tby.non_negative", fault: "negative without unit", build };
        let err = run_scenario(&s, 2, 42).unwrap_err();
        assert!(err.contains("skipped"), "{err}");
    }

    #[test]
    fn unknown_check_is_an_error_listing_the_scenarios() {
        let args = BenchDetectArgs {
            series: 2,
            seed: 42,
            check: Some("tby.nope".into()),
            format: Format::Text,
            json: false,
        };
        let err = run(&args).unwrap_err();
        assert!(err.contains("tby.flatline"), "{err}");
    }

    #[test]
    fn every_builtin_is_covered_or_listed() {
        let all = scenarios();
        let listed = not_covered(&all);
        for id in Registry::builtin_ids().iter().chain(Registry::cross_builtin_ids().iter()) {
            let covered = all.iter().any(|s| s.check == *id);
            let in_list = listed.iter().any(|n| n.check == *id);
            assert!(covered || in_list, "{id} is neither a row nor in the not-covered list");
            assert!(!(covered && in_list), "{id} is both a row and not covered");
        }
    }

    #[test]
    fn table_prints_every_row_and_the_not_covered_list() {
        let args = BenchDetectArgs { series: 1, seed: 42, check: None, format: Format::Text, json: false };
        let r = run(&args).unwrap();
        let text = r.text();
        for s in &r.scenarios {
            assert!(text.contains(&s.check), "{} missing from the table", s.check);
        }
        assert!(text.contains("Not covered in this pass"));
        assert!(text.contains("tby.correlation_break"));
        let md = r.markdown();
        assert!(md.lines().count() > r.scenarios.len());
        let j = r.json();
        assert!(j.contains("\"meets_criterion\""));
    }
}
