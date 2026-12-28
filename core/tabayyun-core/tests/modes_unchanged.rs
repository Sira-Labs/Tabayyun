//! Spec 090, behaviour 8: without `operating_modes` a run gives exactly what it gave before
//! the spec. The expected output in `tests/data/run_without_modes.json` was written by the
//! code as it was before operating modes existed (commit 7368195): this test compares every
//! finding, metric and skip of the default checks with it, as JSON text.
//!
//! The signals use no `sin` or `ln` (a triangle wave and uniform noise), so the expected
//! values do not depend on the platform's maths library.

use std::collections::BTreeMap;

use serde_json::{json, Value};
use tabayyun_core::synth::{inject, Rng};
use tabayyun_core::time::NS_PER_MIN;
use tabayyun_core::{CheckContext, Profile, Registry, SeriesFrame, SeriesMeta};

const EXPECTED: &str = include_str!("data/run_without_modes.json");
const DAY: usize = 1440;

/// A 1-minute series: a triangle wave of period one day around 50 with uniform noise.
fn base(days: usize, seed: u64) -> SeriesFrame {
    let mut rng = Rng::new(seed);
    let n = days * DAY;
    let ts: Vec<i64> = (0..n as i64).map(|i| 1_700_000_000_000_000_000 + i * NS_PER_MIN).collect();
    let values: Vec<f64> = (0..n)
        .map(|i| {
            let phase = (i % DAY) as f64 / DAY as f64;
            let triangle = if phase < 0.5 { 4.0 * phase - 1.0 } else { 3.0 - 4.0 * phase };
            50.0 + 10.0 * triangle + (rng.uniform() - 0.5)
        })
        .collect();
    let meta = SeriesMeta { expected_interval_ns: Some(NS_PER_MIN), ..SeriesMeta::new("s") };
    SeriesFrame::with_default_quality(meta, ts, values).expect("lengths match")
}

/// Series the default checks have something to say about, by name.
fn scenarios() -> Vec<(&'static str, SeriesFrame, Option<Profile>)> {
    let clean = base(3, 42);
    let profile = Profile::compute(&clean);
    let mut typical = base(3, 42);
    assert!(inject::typical(&mut typical, &mut Rng::new(7), 50.0));
    // A pump that stops for six hours on two nights and for the whole of the last two days.
    let mut stops = base(10, 42);
    inject::set(&mut stops, 2 * DAY + 60, 360, 0.2);
    inject::set(&mut stops, 5 * DAY + 60, 360, 0.2);
    inject::set(&mut stops, 8 * DAY, 2 * DAY, 0.2);
    // Physical limits, a fault code and an excursion.
    let mut limits = base(3, 42);
    limits.meta.unit = Some("bar".into());
    limits.meta.physical_min = Some(0.0);
    limits.meta.physical_max = Some(200.0);
    inject::set(&mut limits, 700, 30, -9999.0);
    inject::set(&mut limits, 2000, 60, 120.0);
    vec![
        ("clean", clean.clone(), None),
        ("clean_with_profile", clean, Some(profile.clone())),
        ("typical", typical.clone(), None),
        ("typical_with_profile", typical, Some(profile.clone())),
        ("stops", stops.clone(), None),
        ("stops_with_profile", stops, Some(profile.clone())),
        ("limits_with_profile", limits, Some(profile)),
    ]
}

/// Findings, metrics and skips of the default checks on `frame`, as JSON.
fn outputs(frame: &SeriesFrame, profile: Option<&Profile>) -> Value {
    let ctx = match profile {
        Some(p) => CheckContext::from_frame(frame).with_profile(p.clone()),
        None => CheckContext::from_frame(frame),
    };
    let out = Registry::run(&Registry::default_configs(), frame, &ctx).expect("the checks run");
    json!({"findings": out.findings, "metrics": out.metrics, "skipped": out.skipped})
}

fn all_outputs(prepare: impl Fn(&mut SeriesFrame)) -> String {
    let mut by_scenario = BTreeMap::new();
    for (name, mut frame, profile) in scenarios() {
        prepare(&mut frame);
        by_scenario.insert(name, outputs(&frame, profile.as_ref()));
    }
    let mut text = serde_json::to_string_pretty(&by_scenario).expect("serialises");
    text.push('\n');
    text
}

#[test]
fn without_modes_a_run_gives_what_it_gave_before() {
    let got = all_outputs(|_| {});
    assert!(got == EXPECTED, "the outputs differ from tests/data/run_without_modes.json:\n{got}");
    // The scenarios do exercise the mode-aware checks: most of them report something.
    let expected: Value = serde_json::from_str(EXPECTED).expect("valid JSON");
    let reported = |id: &str| {
        let findings = expected.as_object().expect("an object").values().flat_map(|s| {
            s["findings"]
                .as_array()
                .expect("a list")
                .iter()
                .filter(|f| f["check_id"] == id)
                .collect::<Vec<_>>()
        });
        findings.count() > 0
    };
    for id in ["tby.flatline", "tby.operational_range", "tby.spikes", "tby.rate_of_change", "tby.level_drift"]
    {
        assert!(reported(id), "{id} has no finding in any scenario");
    }
    assert!(!EXPECTED.contains("\"mode\"") && !EXPECTED.contains("tby.operating_modes"));
}
