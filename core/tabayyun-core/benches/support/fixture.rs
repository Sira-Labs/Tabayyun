//! The fixtures of the kernel benchmarks and the list of checks that have none (spec 050).
//!
//! Included by `benches/kernels.rs` and by `tests/kernel_bench_coverage.rs`, which fails when
//! a built-in check is neither benchmarked nor listed in [`NOT_BENCHMARKED`].

use tabayyun_core::cross::{GroupKind, GroupMember, MemberRole, SeriesGroup};
use tabayyun_core::synth::{self, inject, Rng, SynthSpec};
use tabayyun_core::time::NS_PER_SEC;
use tabayyun_core::{CheckContext, CheckOutput, Profile, Registry, Result, SeriesFrame};

/// One year at 15 minutes.
pub const SAMPLES: usize = 35_040;
const INTERVAL_NS: i64 = 900 * NS_PER_SEC;
const PER_DAY: f64 = 96.0;
/// 2026-01-01T00:00:00Z.
const START_NS: i64 = 1_767_225_600 * NS_PER_SEC;
/// Where the PV fixtures stand: the daily sinusoid peaks at 06:00 UTC, solar noon at 90° E.
const SITE: (f64, f64) = (20.0, 90.0);

/// Built-in checks without a benchmark, each with the reason. A check that is not listed
/// here is benchmarked: single-series checks on [`series`] without a line anywhere, the
/// others on the fixture [`case`] names for them.
pub const NOT_BENCHMARKED: &[(&str, &str)] = &[];

/// What a check is benchmarked on: the frames (one for a single-series check, the members of
/// the group otherwise) and the group of a cross-series check.
pub struct Case {
    pub frames: Vec<SeriesFrame>,
    pub group: Option<SeriesGroup>,
}

/// The daily sinusoid with noise of the performance run, with its typical faults, and with
/// the metadata that lets the checks run which a bare series skips: limits and a unit for the
/// range checks, arrival times for the latency check.
pub fn series(id: &str, seed: u64) -> SeriesFrame {
    let mut f = clean(id, seed);
    inject::typical(&mut f, &mut Rng::new(seed ^ 0xABCD), 80.0);
    f.meta.unit = Some("m3/h".into());
    f.meta.physical_min = Some(0.0);
    f.meta.physical_max = Some(200.0);
    f.meta.non_negative = Some(true);
    let arrived = f.ts.iter().map(|t| t + 2 * NS_PER_SEC).collect();
    f.with_ingest_ts(arrived).expect("one arrival time per sample")
}

fn clean(id: &str, seed: u64) -> SeriesFrame {
    synth::generate(&SynthSpec {
        series_id: id.into(),
        start_ns: START_NS,
        n: SAMPLES,
        interval_ns: INTERVAL_NS,
        period: PER_DAY,
        seed,
        ..SynthSpec::default()
    })
}

/// One year at five minutes (105 120 samples). A 15-minute day holds 96 samples, under the
/// default `min_samples` of 100 that `tby.distribution_drift` needs per segment: on the
/// 15-minute fixture every segment was skipped before the kernel ran.
fn dense(id: &str, seed: u64) -> SeriesFrame {
    synth::generate(&SynthSpec {
        series_id: id.into(),
        start_ns: START_NS,
        n: 365 * 288,
        interval_ns: 300 * NS_PER_SEC,
        period: 288.0,
        seed,
        ..SynthSpec::default()
    })
}

/// `series` with its values replaced by `value(sample index, original value)`.
fn shaped(id: &str, seed: u64, unit: &str, value: impl Fn(usize, f64) -> f64) -> SeriesFrame {
    let mut f = clean(id, seed);
    for (i, v) in f.values.iter_mut().enumerate() {
        *v = value(i, *v);
    }
    f.meta.unit = Some(unit.into());
    f
}

/// The sun of the fixtures: 0 at night, 1 at 06:00 UTC.
fn daylight(i: usize) -> f64 {
    (2.0 * std::f64::consts::PI * i as f64 / PER_DAY).sin().max(0.0)
}

fn at_site(mut f: SeriesFrame) -> SeriesFrame {
    (f.meta.latitude, f.meta.longitude) = (Some(SITE.0), Some(SITE.1));
    f
}

fn group(kind: GroupKind, members: &[(&SeriesFrame, MemberRole)]) -> SeriesGroup {
    SeriesGroup {
        id: "bench".into(),
        name: "bench".into(),
        kind,
        members: members
            .iter()
            .map(|(f, role)| GroupMember { series_id: f.meta.id.clone(), role: *role })
            .collect(),
        params: serde_json::Value::Null,
    }
}

/// The fixture of check `id`, or `None` when it has none (it must then be in
/// [`NOT_BENCHMARKED`]). Single-series checks without an arm of their own run on [`series`],
/// so a new one is benchmarked without a line here; a cross-series check needs its group.
pub fn case(id: &str) -> Option<Case> {
    use MemberRole::*;
    let single = |f: SeriesFrame| Some(Case { frames: vec![f], group: None });
    let grouped = |kind: GroupKind, members: Vec<(SeriesFrame, MemberRole)>| {
        let refs: Vec<(&SeriesFrame, MemberRole)> = members.iter().map(|(f, r)| (f, *r)).collect();
        let group = group(kind, &refs);
        Some(Case { frames: members.into_iter().map(|(f, _)| f).collect(), group: Some(group) })
    };
    // Irradiance in W/m² and a plant's power in kW, both following the fixtures' sun.
    let ghi = || at_site(shaped("ghi", 1, "W/m2", |i, v| daylight(i) * (900.0 + 4.0 * (v - 50.0))));
    let dhi = || at_site(shaped("dhi", 2, "W/m2", |i, v| daylight(i) * (150.0 + (v - 50.0))));
    let dni = || at_site(shaped("dni", 3, "W/m2", |i, v| daylight(i).sqrt() * (750.0 + 3.0 * (v - 50.0))));
    let usage = || shaped("usage", 4, "kWh", |_, v| v / 10.0);
    match id {
        "energy.metering.usage_plausibility" => single(usage()),
        "tby.distribution_drift" => single(dense("drift", 7)),
        "energy.pv.irradiance_limits" | "energy.pv.time_shift" => single(ghi()),
        "energy.pv.clearsky" => single(ghi()),
        "energy.pv.capacity_shift" => {
            let mut power = shaped("pv", 5, "kW", |i, v| daylight(i) * (900.0 + 3.0 * (v - 50.0)));
            power.meta.ac_capacity = Some(1000.0);
            single(at_site(power))
        }
        "energy.pv.clipping" => {
            // A plant of 1 000 kW behind an 800 kW inverter: clipped around noon.
            let mut power =
                shaped("pv", 5, "kW", |i, v| (daylight(i) * (1000.0 + 3.0 * (v - 50.0))).min(800.0));
            power.meta.ac_capacity = Some(800.0);
            single(at_site(power))
        }
        "tby.correlation_break" => {
            grouped(GroupKind::Related, vec![(series("a", 11), Member), (series("b", 12), Member)])
        }
        "tby.redundant_disagreement" => {
            grouped(GroupKind::Redundant, vec![(series("a", 11), Member), (series("b", 12), Member)])
        }
        "tby.balance_residual" => {
            grouped(GroupKind::Balance, vec![(series("in", 11), Input), (series("out", 12), Output)])
        }
        "energy.metering.register_reconciliation" => {
            // The register is the running sum of the interval energy.
            let interval = usage();
            let mut total = 0.0;
            let mut register = interval.clone();
            register.meta.id = "register".into();
            register.meta.kind = tabayyun_core::SeriesKind::Counter;
            for v in register.values.iter_mut() {
                total += *v;
                *v = total;
            }
            grouped(GroupKind::Metering, vec![(interval, Interval), (register, Register)])
        }
        "energy.metering.reactive_without_active" => {
            let reactive = shaped("reactive", 6, "kvarh", |_, v| v / 40.0);
            grouped(GroupKind::Metering, vec![(usage(), Interval), (reactive, Reactive)])
        }
        "energy.pv.irradiance_consistency" => {
            grouped(GroupKind::Irradiance, vec![(ghi(), Ghi), (dni(), Dni), (dhi(), Dhi)])
        }
        "energy.wind.power_curve_outlier" => {
            // Wind between 0 and 20 m/s and a cubic power curve up to the rated 2 000 kW.
            let wind = shaped("wind", 7, "m/s", |_, v| (v - 30.0).clamp(0.0, 25.0) / 2.0);
            let mut power = wind.clone();
            power.meta.id = "power".into();
            power.meta.unit = Some("kW".into());
            power.meta.ac_capacity = Some(2000.0);
            for v in power.values.iter_mut() {
                *v = (2000.0 * (*v / 12.0).powi(3)).min(2000.0);
            }
            grouped(GroupKind::Turbine, vec![(power, Power), (wind, WindSpeed)])
        }
        "energy.wind.speed_limits" => {
            single(shaped("wind", 7, "m/s", |_, v| (v - 30.0).clamp(0.0, 25.0) / 2.0))
        }
        "energy.wind.icing" => {
            // The same turbine with an ambient temperature that dips below freezing.
            let wind = shaped("wind", 7, "m/s", |_, v| (v - 30.0).clamp(0.0, 25.0) / 2.0);
            let mut power = wind.clone();
            power.meta.id = "power".into();
            power.meta.unit = Some("kW".into());
            power.meta.ac_capacity = Some(2000.0);
            for v in power.values.iter_mut() {
                *v = (2000.0 * (*v / 12.0).powi(3)).min(2000.0);
            }
            let temp = shaped("temp", 8, "°C", |i, v| {
                -1.0 + 0.05 * (v - 50.0) + 4.0 * (2.0 * std::f64::consts::PI * i as f64 / PER_DAY).sin()
            });
            grouped(GroupKind::Turbine, vec![(power, Power), (wind, WindSpeed), (temp, Temperature)])
        }
        "energy.wind.event_log" => {
            // The same turbine with an event log (spec 072): one event a day at noon.
            let wind = shaped("wind", 7, "m/s", |_, v| (v - 30.0).clamp(0.0, 25.0) / 2.0);
            let mut power = wind.clone();
            power.meta.id = "power".into();
            power.meta.unit = Some("kW".into());
            power.meta.ac_capacity = Some(2000.0);
            for v in power.values.iter_mut() {
                *v = (2000.0 * (*v / 12.0).powi(3)).min(2000.0);
            }
            let temp = shaped("temp", 8, "°C", |i, v| {
                -1.0 + 0.05 * (v - 50.0) + 4.0 * (2.0 * std::f64::consts::PI * i as f64 / PER_DAY).sin()
            });
            let log =
                shaped(
                    "log",
                    9,
                    "",
                    |i, _| {
                        if (i as f64 % PER_DAY - 48.0).abs() < 1.0 {
                            12.0
                        } else {
                            f64::NAN
                        }
                    },
                );
            grouped(
                GroupKind::Turbine,
                vec![(power, Power), (wind, WindSpeed), (temp, Temperature), (log, EventLog)],
            )
        }
        "energy.pv.reference_ratio" => {
            // The plant's sensor at 97 % of the reference, both on the fixtures' sun.
            let reference = ghi();
            let mut plant = reference.clone();
            plant.meta.id = "plant".into();
            for v in plant.values.iter_mut() {
                *v *= 0.97;
            }
            let mut reference = reference;
            reference.meta.id = "reference".into();
            grouped(GroupKind::Reference, vec![(plant, Plant), (reference, Reference)])
        }
        "energy.pv.performance_ratio" => {
            // The plant's sensor at 98 % of the reference and its power at PR 0.8 of it.
            let reference = ghi();
            let mut plant = reference.clone();
            plant.meta.id = "plant".into();
            for v in plant.values.iter_mut() {
                *v *= 0.98;
            }
            let mut reference = reference;
            reference.meta.id = "reference".into();
            let mut power = reference.clone();
            power.meta.id = "power".into();
            power.meta.name = Some("Plant power".into());
            power.meta.unit = Some("kW".into());
            power.meta.ac_capacity = Some(1000.0);
            for v in power.values.iter_mut() {
                *v *= 0.8;
            }
            grouped(GroupKind::Reference, vec![(plant, Plant), (reference, Reference), (power, Power)])
        }
        "energy.pv.performance_trend" => {
            // The same reference group with the power's PR falling 0.9 → 0.7 over the year.
            let reference = ghi();
            let mut plant = reference.clone();
            plant.meta.id = "plant".into();
            for v in plant.values.iter_mut() {
                *v *= 0.98;
            }
            let mut reference = reference;
            reference.meta.id = "reference".into();
            let mut power = reference.clone();
            power.meta.id = "power".into();
            power.meta.name = Some("Plant power".into());
            power.meta.unit = Some("kW".into());
            power.meta.ac_capacity = Some(1000.0);
            for (i, v) in power.values.iter_mut().enumerate() {
                let day = i as f64 / PER_DAY;
                *v *= 0.9 - 0.2 * day / 365.0;
            }
            grouped(GroupKind::Reference, vec![(plant, Plant), (reference, Reference), (power, Power)])
        }
        "tby.statistics_channels" => {
            // Wind speed and its minimum channel; four 15-minute bins where the minimum is
            // above the mean.
            let mean = shaped("wind", 7, "m/s", |_, v| (v - 30.0).clamp(0.0, 25.0) / 2.0);
            let mut min = mean.clone();
            min.meta.id = "wind-min".into();
            min.meta.name = Some("wind min".into());
            for (k, v) in min.values.iter_mut().enumerate() {
                *v -= 0.5;
                if (4000..4004).contains(&k) {
                    *v = mean.values[k] + 0.5;
                }
            }
            grouped(GroupKind::Statistics, vec![(mean, Mean), (min, Min)])
        }
        "tby.meter_factor_drift" => {
            // A meter factor near 1 with a 0.04 % run spread and a slow walk over the year.
            let factor =
                shaped("factor", 5, "", |i, v| 1.0 + 0.0001 * i as f64 / 80.0 + 0.00001 * (v - 50.0));
            let mut min = factor.clone();
            min.meta.id = "factor-min".into();
            let mut max = factor.clone();
            max.meta.id = "factor-max".into();
            for i in 0..factor.len() {
                let half = 0.0002 * factor.values[i];
                min.values[i] = factor.values[i] - half;
                max.values[i] = factor.values[i] + half;
            }
            grouped(GroupKind::Proving, vec![(factor, Factor), (min, Min), (max, Max)])
        }
        "tby.alarm_kpis" => {
            // Two alarm points of one operator area: one silent, one pulsing every 1200 samples.
            let quiet = shaped("alarm-a", 11, "", |_, _| 0.0);
            let mut busy = shaped("alarm-b", 12, "", |_, _| 0.0);
            for k in (500..busy.values.len()).step_by(1200) {
                busy.values[k] = 1.0;
            }
            grouped(GroupKind::Alarm, vec![(quiet, Member), (busy, Member)])
        }
        "tby.choke_flow" => {
            // A well with the gas-lift choke open at 30 % and its flow at 0 for the year, the
            // well itself open: one long `choke_open_no_flow` finding (spec 077).
            let choke = shaped("choke", 4, "%", |_, _| 30.0);
            let flow = shaped("flow", 5, "m3/h", |_, _| 0.0);
            let state = shaped("state", 6, "", |_, _| 1.0);
            grouped(GroupKind::Well, vec![(choke, Choke), (flow, Flow), (state, State)])
        }
        _ if Registry::builtin_ids().contains(&id) => single(series("bench", 42)),
        _ => None,
    }
}

/// Every built-in check, single-series first.
pub fn all_check_ids() -> Vec<&'static str> {
    Registry::builtin_ids().iter().chain(Registry::cross_builtin_ids()).copied().collect()
}

/// The reason `id` has no benchmark, when it is listed.
pub fn not_benchmarked(id: &str) -> Option<&'static str> {
    NOT_BENCHMARKED.iter().find(|(listed, _)| *listed == id).map(|(_, reason)| *reason)
}

/// The context a run gives a check: the frame's own extent and its profile as the baseline.
pub fn context(frame: &SeriesFrame) -> CheckContext {
    CheckContext::from_frame(frame).with_profile(Profile::compute(frame))
}

/// A check ready to run on its fixture; `run` is what the benchmark times.
pub struct Prepared {
    frames: Vec<SeriesFrame>,
    ctx: CheckContext,
    check: Built,
}

enum Built {
    Single(Box<dyn tabayyun_core::Check>),
    Cross(Box<dyn tabayyun_core::CrossCheck>, SeriesGroup),
}

impl Prepared {
    pub fn new(id: &str, case: Case) -> Result<Prepared> {
        let ctx = context(&case.frames[0]);
        let null = serde_json::Value::Null;
        let check = match case.group {
            Some(group) => Built::Cross(Registry::build_cross(id, &null)?, group),
            None => Built::Single(Registry::build(id, &null)?),
        };
        Ok(Prepared { frames: case.frames, ctx, check })
    }

    pub fn samples(&self) -> usize {
        self.frames.iter().map(SeriesFrame::len).sum()
    }

    pub fn run(&self) -> Result<CheckOutput> {
        match &self.check {
            Built::Single(check) => check.run(&self.frames[0], &self.ctx),
            Built::Cross(check, group) => {
                let frames: Vec<&SeriesFrame> = self.frames.iter().collect();
                check.run(&frames, group, &self.ctx)
            }
        }
    }
}
