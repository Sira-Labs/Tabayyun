//! Spec 090: operating modes through the registry. The acceptance scenario (a pump with
//! nightly stops), one synthetic-fault test per mode-aware check (an idle stretch that raises
//! a finding without modes raises none with, and a fault in a running stretch is still
//! found), and what every finding and run of a series with modes carries.

use serde_json::json;
use tabayyun_core::modes::{IdleSpec, MaintenanceWindow, ModeSpec};
use tabayyun_core::synth::{inject, Rng};
use tabayyun_core::time::{NS_PER_DAY, NS_PER_MIN};
use tabayyun_core::{
    CheckConfig, CheckContext, ExtraFinding, Finding, Profile, Registry, SeriesFrame, SeriesMeta,
};

const DAY: usize = 1440;
const START: i64 = 1_700_006_400_000_000_000; // 2023-11-15T00:00:00Z

/// A 1-minute series around `level` with uniform noise of ±0.5: an asset that runs evenly.
fn plant(days: usize, level: f64, seed: u64) -> SeriesFrame {
    let mut rng = Rng::new(seed);
    let n = days * DAY;
    let ts: Vec<i64> = (0..n as i64).map(|i| START + i * NS_PER_MIN).collect();
    let values: Vec<f64> = (0..n).map(|_| level + rng.uniform() - 0.5).collect();
    let meta = SeriesMeta { expected_interval_ns: Some(NS_PER_MIN), ..SeriesMeta::new("pump") };
    SeriesFrame::with_default_quality(meta, ts, values).expect("lengths match")
}

fn ts_of(index: usize) -> i64 {
    START + index as i64 * NS_PER_MIN
}

/// Idle at or below `threshold` for at least `minutes`.
fn idle_below(threshold: f64, minutes: i64) -> ModeSpec {
    ModeSpec {
        idle: Some(IdleSpec { below: Some(threshold), above: None, min_duration_ns: minutes * NS_PER_MIN }),
        maintenance: Vec::new(),
    }
}

fn with_modes(frame: &SeriesFrame, spec: &ModeSpec) -> SeriesFrame {
    let mut f = frame.clone();
    f.meta.operating_modes = Some(spec.clone());
    f
}

/// The findings of one check with default parameters, run through the registry.
fn findings(id: &str, frame: &SeriesFrame, profile: Option<&Profile>) -> Vec<Finding> {
    let configs = [CheckConfig { id: id.to_string(), params: serde_json::Value::Null, enabled: true }];
    let ctx = CheckContext::from_frame(frame);
    let ctx = match profile {
        Some(p) => ctx.with_profile(p.clone()),
        None => ctx,
    };
    let out = Registry::run(&configs, frame, &ctx).expect("the check runs");
    out.findings.into_iter().filter(|f| f.check_id == id).collect()
}

/// The three claims of a mode-aware check's test: `stopped` (a series with an idle stretch)
/// raises a finding of `id` without modes and none with them, and `faulty` (the same series
/// with a fault in the running samples `fault`, an index range) still raises one there.
fn judge(
    id: &str,
    stopped: &SeriesFrame,
    faulty: &SeriesFrame,
    fault: (usize, usize),
    profile: Option<&Profile>,
    spec: &ModeSpec,
) {
    assert!(Registry::is_mode_aware(id), "{id} is not mode-aware");
    let without = findings(id, stopped, profile);
    assert!(!without.is_empty(), "{id}: the idle stretch raises nothing without modes");
    assert!(without.iter().all(|f| f.evidence.get("mode").is_none()), "{id}: a mode without modes");
    let with = findings(id, &with_modes(stopped, spec), profile);
    assert!(with.is_empty(), "{id}: findings on the idle stretch with modes: {with:?}");
    let found = findings(id, &with_modes(faulty, spec), profile);
    let (from, to) = (ts_of(fault.0), ts_of(fault.1));
    let on_fault: Vec<&Finding> =
        found.iter().filter(|f| f.window.start < to && f.window.end > from).collect();
    assert!(!on_fault.is_empty(), "{id}: the fault in a running stretch is not found: {found:?}");
    assert!(found.iter().all(|f| f.evidence["mode"].is_string()), "{id}: a finding without a mode");
}

/// The acceptance scenario: a pump that runs around the clock for two weeks and then stops
/// every night from 18:00 to 07:00 for two weeks. At standstill the pressure holds whatever
/// the static head is that night (0.20 to 0.33 bar), so the stops share no floor value.
fn pump() -> SeriesFrame {
    let mut f = plant(28, 50.0, 42);
    for (i, value) in f.values.iter_mut().enumerate().take(28 * DAY).skip(14 * DAY) {
        let minute = i % DAY;
        if !(420..1080).contains(&minute) {
            // The night belongs to the day its evening is on.
            let night = if minute < 420 { i / DAY - 1 } else { i / DAY };
            *value = 0.20 + 0.01 * (night as f64 - 13.0);
        }
    }
    f
}

fn count(found: &[Finding], id: &str) -> usize {
    found.iter().filter(|f| f.check_id == id).count()
}

#[test]
fn a_pump_with_nightly_stops_is_judged_while_it_runs() {
    let baseline = Profile::compute(&plant(14, 50.0, 7));
    let ctx = |f: &SeriesFrame, p: &Profile| CheckContext::from_frame(f).with_profile(p.clone());
    let configs = Registry::default_configs();
    let stops = pump();
    let trio = ["tby.operational_range", "tby.flatline", "tby.changepoint"];

    // Without modes every stop is a finding of the three checks.
    let plain = Registry::run(&configs, &stops, &ctx(&stops, &baseline)).unwrap();
    for id in trio {
        assert!(count(&plain.findings, id) > 0, "{id} is silent without modes");
    }
    assert!(plain.findings.iter().all(|f| f.evidence.get("mode").is_none()));
    assert!(plain.metrics.iter().all(|m| m.check_id != "tby.operating_modes"));

    // With idle defined none of the mode-aware checks reports anything.
    let spec = idle_below(0.5, 10);
    let idle = with_modes(&stops, &spec);
    let quiet = Registry::run(&configs, &idle, &ctx(&idle, &baseline)).unwrap();
    let mode_aware: Vec<&Finding> =
        quiet.findings.iter().filter(|f| Registry::is_mode_aware(&f.check_id)).collect();
    assert!(mode_aware.is_empty(), "{mode_aware:?}");
    let metric = |name: &str| {
        let found = quiet.metrics.iter().find(|m| m.check_id == "tby.operating_modes" && m.name == name);
        found.unwrap_or_else(|| panic!("no {name} metric")).value
    };
    // 13 of 24 hours on 14 of 28 days.
    assert_eq!(metric("idle_fraction"), (14 * 13 * 60) as f64 / (28 * DAY) as f64);
    assert_eq!(metric("maintenance_fraction"), 0.0);

    // An excursion in a running stretch (noon of day 20) is found against the band of the
    // running samples: a baseline computed with the modes carries the running profile, and
    // the idle hours near zero do not widen its band.
    let learned = Profile::compute(&idle);
    let running = &learned.by_mode["running"];
    assert!(learned.p001.unwrap() < 1.0 && running.p001.unwrap() > 49.0);
    let mut excursion = idle.clone();
    let at = 20 * DAY + 720;
    for v in &mut excursion.values[at..at + 240] {
        *v += 45.0;
    }
    let out = Registry::run(&configs, &excursion, &ctx(&excursion, &learned)).unwrap();
    let range: Vec<&Finding> =
        out.findings.iter().filter(|f| f.check_id == "tby.operational_range").collect();
    assert_eq!(range.len(), 1, "{range:?}");
    assert_eq!(range[0].window.start, ts_of(at));
    assert_eq!(range[0].evidence["count"], 240);
    assert_eq!(range[0].evidence["mode"], "running");
    assert_eq!(range[0].evidence["baseline"], "baseline");
    let margin = 1.4826 * running.mad.unwrap();
    assert_eq!(range[0].evidence["band_min"], json!(running.p001.unwrap() - margin));
    assert_eq!(range[0].evidence["band_max"], json!(running.p999.unwrap() + margin));
    for id in ["tby.flatline", "tby.changepoint"] {
        assert_eq!(count(&out.findings, id), 0, "{id}");
    }

    // A baseline stored before the modes were defined has no running profile: the checks
    // then take the running profile of the frame itself, not the mixed baseline. A step of
    // the running level is found against it.
    let mut step = idle.clone();
    inject::set(&mut step, at, 30, 80.0);
    let out = Registry::run(&configs, &step, &ctx(&step, &baseline)).unwrap();
    let rate: Vec<&Finding> = out.findings.iter().filter(|f| f.check_id == "tby.rate_of_change").collect();
    assert_eq!(rate.len(), 2, "{rate:?}"); // up and down
    assert!(rate.iter().all(|f| f.evidence["limit_source"] == "self" && f.evidence["mode"] == "running"));
    // So does a baseline learned with another definition than the series has now, while one
    // learned with this definition gives its running profile.
    let source = |frame: &SeriesFrame| {
        let out = Registry::run(&configs, frame, &ctx(frame, &learned)).unwrap();
        let rate: Vec<&Finding> =
            out.findings.iter().filter(|f| f.check_id == "tby.rate_of_change").collect();
        assert_eq!(rate.len(), 2, "{rate:?}");
        rate[0].evidence["limit_source"].clone()
    };
    assert_eq!(source(&step), "baseline");
    let redefined = with_modes(&step, &idle_below(0.5, 20));
    assert_eq!(source(&redefined), "self");
}

#[test]
fn a_dip_shorter_than_the_minimum_duration_stays_running_and_is_judged() {
    // A baseline learned with the modes defined: it holds the running profile.
    let baseline = Profile::compute(&with_modes(&plant(14, 50.0, 7), &idle_below(0.5, 60)));
    let mut f = with_modes(&plant(3, 50.0, 42), &idle_below(0.5, 60));
    // Forty minutes at zero: below the threshold, shorter than the hour that makes it idle.
    inject::set(&mut f, DAY + 600, 40, 0.0);
    let found = findings("tby.operational_range", &f, Some(&baseline));
    assert_eq!(found.len(), 1, "{found:?}");
    assert_eq!(found[0].evidence["count"], 40);
    assert_eq!(found[0].evidence["mode"], "running");
    // With ten minutes as the minimum the same stretch is idle and not judged.
    f.meta.operating_modes = Some(idle_below(0.5, 10));
    assert!(findings("tby.operational_range", &f, Some(&baseline)).is_empty());
}

#[test]
fn maintenance_hides_the_value_checks_but_not_the_physical_limits() {
    let baseline = Profile::compute(&plant(14, 50.0, 7));
    let mut f = plant(14, 50.0, 42);
    f.meta.physical_min = Some(0.0);
    f.meta.physical_max = Some(200.0);
    // A seal change on day 6: the sensor is disconnected and reads a fault code, then a
    // test pressure well above the usual band.
    let (from, to) = (6 * DAY + 360, 6 * DAY + 1080);
    inject::set(&mut f, from, 360, -9999.0);
    inject::set(&mut f, from + 360, 360, 120.0);
    let configs = Registry::default_configs();
    let run = |frame: &SeriesFrame| {
        Registry::run(&configs, frame, &CheckContext::from_frame(frame).with_profile(baseline.clone()))
            .unwrap()
    };
    let plain = run(&f);
    let inside = |f: &Finding| f.window.start >= ts_of(from) && f.window.start < ts_of(to);
    assert!(plain.findings.iter().any(|f| Registry::is_mode_aware(&f.check_id) && inside(f)));
    assert_eq!(count(&plain.findings, "tby.physical_range"), 1);

    let spec = ModeSpec {
        idle: None,
        maintenance: vec![MaintenanceWindow { from_ns: ts_of(from), to_ns: ts_of(to) }],
    };
    let out = run(&with_modes(&f, &spec));
    let mode_aware: Vec<&Finding> =
        out.findings.iter().filter(|f| Registry::is_mode_aware(&f.check_id)).collect();
    assert!(mode_aware.is_empty(), "{mode_aware:?}");
    // The physical limits hold in every mode, and the finding says where it lies.
    let physical: Vec<&Finding> =
        out.findings.iter().filter(|f| f.check_id == "tby.physical_range").collect();
    assert_eq!(physical.len(), 1);
    assert_eq!(physical[0].evidence["mode"], "maintenance");
    assert_eq!(physical[0].window.start, ts_of(from));
    let maintenance = out.metrics.iter().find(|m| m.name == "maintenance_fraction").unwrap();
    assert_eq!(maintenance.value, 720.0 / (14 * DAY) as f64);
}

#[test]
fn a_series_that_never_runs_raises_no_mode_aware_finding() {
    // Frozen at standstill for a week: without modes a frozen series, with them all idle.
    let mut f = plant(7, 50.0, 42);
    f.values.fill(0.2);
    let configs = Registry::default_configs();
    let plain = Registry::run(&configs, &f, &CheckContext::from_frame(&f)).unwrap();
    assert!(count(&plain.findings, "tby.flatline") > 0);
    let idle = with_modes(&f, &idle_below(0.5, 10));
    let out = Registry::run(&configs, &idle, &CheckContext::from_frame(&idle)).unwrap();
    assert!(out.findings.iter().all(|f| !Registry::is_mode_aware(&f.check_id)), "{:?}", out.findings);
    assert_eq!(out.metrics.iter().find(|m| m.name == "idle_fraction").unwrap().value, 1.0);
    // In maintenance for the whole window: the same.
    let spec = ModeSpec {
        idle: None,
        maintenance: vec![MaintenanceWindow { from_ns: START - 1, to_ns: START + 8 * NS_PER_DAY }],
    };
    let down = with_modes(&f, &spec);
    let out = Registry::run(&configs, &down, &CheckContext::from_frame(&down)).unwrap();
    assert!(out.findings.iter().all(|f| !Registry::is_mode_aware(&f.check_id)), "{:?}", out.findings);
}

#[test]
fn every_finding_of_a_series_with_modes_says_its_mode() {
    let mut f = pump();
    // A gap while running, a gap during a stop and bad quality during a stop: findings of
    // checks that are not mode-aware.
    inject::quality(&mut f, 16 * DAY - 300, 600, tabayyun_core::Quality::Bad);
    inject::gap(&mut f, 17 * DAY + 100, 90);
    inject::gap(&mut f, 3 * DAY, 90);
    let idle = with_modes(&f, &idle_below(0.5, 10));
    let configs = Registry::default_configs();
    let out = Registry::run(&configs, &idle, &CheckContext::from_frame(&idle)).unwrap();
    assert!(!out.findings.is_empty());
    for finding in &out.findings {
        let mode = finding.evidence["mode"].as_str().unwrap_or_else(|| panic!("no mode: {finding:?}"));
        assert!(["running", "idle", "maintenance"].contains(&mode));
    }
    let modes_of = |id: &str| -> Vec<&str> {
        let of_check = out.findings.iter().filter(|f| f.check_id == id);
        of_check.map(|f| f.evidence["mode"].as_str().unwrap()).collect()
    };
    let gaps = modes_of("tby.completeness");
    assert!(gaps.contains(&"running") && gaps.contains(&"idle"), "{gaps:?}");
    assert!(modes_of("tby.quality_flags").contains(&"idle"));
    // The multi run gives the same output for the series.
    let multi = Registry::run_multi(
        &configs,
        std::slice::from_ref(&idle),
        &Default::default(),
        &[],
        &CheckContext::from_frame(&idle),
    )
    .unwrap();
    assert_eq!(multi.per_series["pump"], out);
    // A plugin's finding added after the run says its mode too (it may bring none itself).
    let mut multi = multi;
    let extra = |start: usize| ExtraFinding {
        check_id: "plugin.acme.vibration".into(),
        dimension: tabayyun_core::Dimension::Plausibility,
        severity: tabayyun_core::Severity::Low,
        window: tabayyun_core::Window::new(ts_of(start), ts_of(start + 10)),
        affected_fraction: 0.01,
        summary: "Vibration".into(),
        evidence: serde_json::Value::Null,
    };
    // Midnight of day 20 lies in a stop, noon in a running stretch.
    let added = [("pump".to_string(), vec![extra(20 * DAY), extra(20 * DAY + 720)])];
    multi.add_extra(&added.into_iter().collect()).unwrap();
    let plugin: Vec<&Finding> =
        multi.per_series["pump"].findings.iter().filter(|f| f.check_id.starts_with("plugin.")).collect();
    assert_eq!(plugin[0].evidence, json!({"mode": "idle"}));
    assert_eq!(plugin[1].evidence, json!({"mode": "running"}));
}

#[test]
fn an_empty_definition_is_no_definition() {
    let f = pump();
    let configs = Registry::default_configs();
    let plain = Registry::run(&configs, &f, &CheckContext::from_frame(&f)).unwrap();
    let empty = with_modes(&f, &ModeSpec::default());
    assert_eq!(Registry::run(&configs, &empty, &CheckContext::from_frame(&empty)).unwrap(), plain);
    assert!(Profile::compute(&empty).by_mode.is_empty());
}

#[test]
fn the_catalogue_names_the_mode_aware_checks() {
    let aware: Vec<String> =
        Registry::catalogue().into_iter().filter(|c| c.mode_aware).map(|c| c.id).collect();
    assert_eq!(
        aware,
        [
            "tby.flatline",
            "tby.operational_range",
            "tby.spikes",
            "tby.rate_of_change",
            "tby.resolution_loss",
            "tby.interpolation_artifacts",
            "tby.scale_shift",
            "tby.noise_level",
            "tby.level_drift",
            "tby.distribution_drift",
            "tby.changepoint",
            "tby.seasonality_break",
        ]
    );
}

// One test per mode-aware check.

/// A stop of `len` samples from `from` at the standstill reading 0.2.
fn stop(f: &mut SeriesFrame, from: usize, len: usize) {
    inject::set(f, from, len, 0.2);
}

#[test]
fn flatline() {
    let mut stopped = plant(7, 50.0, 42);
    stop(&mut stopped, 2 * DAY, 360);
    let mut faulty = stopped.clone();
    let fault = inject::flatline(&mut faulty, 4 * DAY, 180);
    judge("tby.flatline", &stopped, &faulty, fault, None, &idle_below(0.5, 10));
}

#[test]
fn operational_range() {
    // The baseline was learned with the modes defined: it holds the running profile, whose
    // band the excursion is judged against.
    let spec = idle_below(0.5, 10);
    let baseline = Profile::compute(&with_modes(&plant(7, 50.0, 7), &spec));
    assert!(baseline.by_mode.contains_key("running"));
    let mut stopped = plant(7, 50.0, 42);
    stop(&mut stopped, 2 * DAY, 360);
    let mut faulty = stopped.clone();
    let fault = inject::set(&mut faulty, 4 * DAY, 60, 80.0);
    judge("tby.operational_range", &stopped, &faulty, fault, Some(&baseline), &spec);
}

#[test]
fn spikes() {
    // The pump trips for three minutes: three samples at zero are an isolated outlier
    // without modes, and an idle stretch when idle may be as short as two minutes.
    let mut stopped = plant(3, 50.0, 42);
    inject::set(&mut stopped, DAY, 3, 0.0);
    let mut faulty = stopped.clone();
    faulty.values[2 * DAY] += 30.0;
    judge("tby.spikes", &stopped, &faulty, (2 * DAY, 2 * DAY + 1), None, &idle_below(0.5, 2));
}

#[test]
fn rate_of_change() {
    let baseline = Profile::compute(&plant(7, 50.0, 7));
    let mut stopped = plant(7, 50.0, 42);
    stop(&mut stopped, 2 * DAY, 360);
    let mut faulty = stopped.clone();
    let fault = inject::set(&mut faulty, 4 * DAY, 30, 80.0);
    judge("tby.rate_of_change", &stopped, &faulty, fault, Some(&baseline), &idle_below(0.5, 10));
}

#[test]
fn resolution_loss() {
    let baseline = Profile::compute(&plant(7, 50.0, 7));
    // Stopped for the whole of day 2: one value all day reads as lost resolution.
    let mut stopped = plant(7, 50.0, 42);
    stop(&mut stopped, 2 * DAY, DAY);
    let mut faulty = stopped.clone();
    for v in &mut faulty.values[4 * DAY..5 * DAY] {
        *v = v.round();
    }
    let fault = (4 * DAY, 5 * DAY);
    judge("tby.resolution_loss", &stopped, &faulty, fault, Some(&baseline), &idle_below(0.5, 10));
}

/// Replace `[from, from + len)` by the straight line from `a` to `b`.
fn line(f: &mut SeriesFrame, from: usize, len: usize, a: f64, b: f64) -> (usize, usize) {
    for (k, v) in f.values[from..from + len].iter_mut().enumerate() {
        *v = a + (b - a) * k as f64 / len as f64;
    }
    (from, from + len)
}

#[test]
fn interpolation_artifacts() {
    // At standstill the pressure bleeds off slowly and the historian stores two points a
    // day: retrieval draws straight lines for a day and a half out of three.
    let mut stopped = plant(3, 50.0, 42);
    line(&mut stopped, DAY, DAY + 720, 0.45, 0.05);
    let spec = idle_below(0.5, 10);
    let id = "tby.interpolation_artifacts";
    assert!(!findings(id, &stopped, None).is_empty());
    assert!(findings(id, &with_modes(&stopped, &spec), None).is_empty());
    // A line through running samples is found; it takes a longer series for the share of
    // the running samples in linear runs to pass the check's limit.
    let mut faulty = plant(3, 50.0, 42);
    stop(&mut faulty, 0, 300);
    let fault = line(&mut faulty, DAY, DAY + 720, 48.0, 52.0);
    let found = findings(id, &with_modes(&faulty, &spec), None);
    assert_eq!(found.len(), 1, "{found:?}");
    assert_eq!(found[0].window.start, ts_of(fault.0));
    assert_eq!(found[0].evidence["mode"], "running");
}

#[test]
fn scale_shift() {
    let baseline = Profile::compute(&plant(7, 50.0, 7));
    // Stopped for day 2 at a thousandth of the usual reading, noise and all: a unit error
    // by the numbers.
    let mut stopped = plant(7, 50.0, 42);
    for v in &mut stopped.values[2 * DAY..3 * DAY] {
        *v /= 1000.0;
    }
    let mut faulty = stopped.clone();
    for v in &mut faulty.values[4 * DAY..5 * DAY] {
        *v *= 10.0;
    }
    let fault = (4 * DAY, 5 * DAY);
    judge("tby.scale_shift", &stopped, &faulty, fault, Some(&baseline), &idle_below(0.5, 10));
}

#[test]
fn noise_level() {
    let baseline = Profile::compute(&plant(7, 50.0, 7));
    // Stopped for day 2: the reading barely moves, which reads as suspiciously smooth.
    let mut rng = Rng::new(3);
    let mut stopped = plant(7, 50.0, 42);
    for v in &mut stopped.values[2 * DAY..3 * DAY] {
        *v = 0.2 + 0.001 * rng.uniform();
    }
    let mut faulty = stopped.clone();
    for v in &mut faulty.values[4 * DAY..5 * DAY] {
        *v += 10.0 * (rng.uniform() - 0.5);
    }
    let fault = (4 * DAY, 5 * DAY);
    judge("tby.noise_level", &stopped, &faulty, fault, Some(&baseline), &idle_below(0.5, 10));
}

#[test]
fn level_drift() {
    let baseline = Profile::compute(&plant(14, 50.0, 7));
    // The pump runs fewer hours every day: the daily median falls to the standstill reading
    // from day 8 on, which a trend estimator reads as a falling level.
    let mut stopped = plant(14, 50.0, 42);
    for day in 0..14 {
        stop(&mut stopped, day * DAY, (day * 100).min(DAY));
    }
    let spec = idle_below(0.5, 10);
    let id = "tby.level_drift";
    assert!(!findings(id, &stopped, Some(&baseline)).is_empty());
    assert!(findings(id, &with_modes(&stopped, &spec), Some(&baseline)).is_empty());
    // A real drift of the running level is found whatever the stops.
    let mut faulty = plant(14, 50.0, 42);
    for (i, v) in faulty.values.iter_mut().enumerate() {
        *v += 0.6 * i as f64 / DAY as f64;
    }
    for day in 0..14 {
        stop(&mut faulty, day * DAY, 300);
    }
    let found = findings(id, &with_modes(&faulty, &spec), Some(&baseline));
    assert_eq!(found.len(), 1, "{found:?}");
    assert!(found[0].evidence["slope_per_day"].as_f64().unwrap() > 0.5);
}

#[test]
fn distribution_drift() {
    let baseline = Profile::compute(&plant(14, 50.0, 7));
    let mut stopped = plant(14, 50.0, 42);
    stop(&mut stopped, 5 * DAY, DAY);
    let mut faulty = stopped.clone();
    for v in &mut faulty.values[9 * DAY..10 * DAY] {
        *v += 3.0;
    }
    let fault = (9 * DAY, 10 * DAY);
    judge("tby.distribution_drift", &stopped, &faulty, fault, Some(&baseline), &idle_below(0.5, 10));
}

#[test]
fn changepoint() {
    // Stopped for the last eight of 24 days: the daily level falls to the standstill reading.
    let mut stopped = plant(24, 50.0, 42);
    stop(&mut stopped, 16 * DAY, 8 * DAY);
    let spec = idle_below(0.5, 10);
    let id = "tby.changepoint";
    assert!(!findings(id, &stopped, None).is_empty());
    assert!(findings(id, &with_modes(&stopped, &spec), None).is_empty());
    // A step of the running level is found: here with a stop every night around it.
    let mut faulty = plant(24, 50.0, 42);
    for v in &mut faulty.values[12 * DAY..] {
        *v += 5.0;
    }
    for day in 0..24 {
        stop(&mut faulty, day * DAY, 300);
    }
    let found = findings(id, &with_modes(&faulty, &spec), None);
    assert_eq!(found.len(), 1, "{found:?}");
    assert_eq!(found[0].window.start, ts_of(12 * DAY));
    assert!((found[0].evidence["jump"].as_f64().unwrap() - 5.0).abs() < 0.2);
}

/// Six weeks at five minutes with a daily cycle, from a Monday 00:00 UTC of the epoch's
/// seven-day grid.
fn cyclic(weeks: usize) -> SeriesFrame {
    let step = 5 * NS_PER_MIN;
    let start = 19_684 * NS_PER_DAY; // 2023-11-23, a multiple of seven days since the epoch
    let per_day = 288usize;
    let mut rng = Rng::new(42);
    let n = weeks * 7 * per_day;
    let ts: Vec<i64> = (0..n as i64).map(|i| start + i * step).collect();
    let values: Vec<f64> = (0..n)
        .map(|i| {
            let phase = (i % per_day) as f64 / per_day as f64;
            let triangle = if phase < 0.5 { 4.0 * phase - 1.0 } else { 3.0 - 4.0 * phase };
            50.0 + 10.0 * triangle + rng.uniform() - 0.5
        })
        .collect();
    let meta = SeriesMeta { expected_interval_ns: Some(step), ..SeriesMeta::new("pump") };
    SeriesFrame::with_default_quality(meta, ts, values).expect("lengths match")
}

#[test]
fn seasonality_break() {
    let week = 7 * 288;
    // Stopped for the whole of week 5: the daily cycle is gone.
    let mut stopped = cyclic(6);
    inject::set(&mut stopped, 5 * week, week, 0.2);
    let spec = idle_below(0.5, 10);
    let id = "tby.seasonality_break";
    assert!(!findings(id, &stopped, None).is_empty());
    assert!(findings(id, &with_modes(&stopped, &spec), None).is_empty());
    // The cycle is lost while the asset runs (week 5 is noise around 50), with a stop in
    // week 2: the break is found.
    let mut faulty = cyclic(6);
    let mut rng = Rng::new(5);
    for v in &mut faulty.values[5 * week..] {
        *v = 50.0 + rng.uniform() - 0.5;
    }
    inject::set(&mut faulty, 2 * week, 100, 0.2);
    let found = findings(id, &with_modes(&faulty, &spec), None);
    assert_eq!(found.len(), 1, "{found:?}");
    assert_eq!(found[0].evidence["mode"], "running");
}
