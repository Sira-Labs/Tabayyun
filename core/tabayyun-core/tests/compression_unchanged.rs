//! Spec 075, behaviour 11: without compression metadata the three compression-aware checks
//! give exactly what they gave before the spec. The expected output in
//! `tests/data/checks_without_compression.json` was written by the code as it was before the
//! compression rules existed, with spec 074's episodes of `tby.interpolation_artifacts`
//! (merged after spec 075): this test compares every finding and metric with it, as JSON
//! text.
//!
//! The base signal uses no `sin` or `ln` (a triangle wave and uniform noise), so the expected
//! values do not depend on the platform's maths library.

use std::collections::BTreeMap;

use serde_json::{json, Value};
use tabayyun_core::checks::flatline::Flatline;
use tabayyun_core::checks::interpolation_artifacts::InterpolationArtifacts;
use tabayyun_core::checks::resolution_loss::ResolutionLoss;
use tabayyun_core::frame::Compression;
use tabayyun_core::synth::{inject, Rng};
use tabayyun_core::time::NS_PER_MIN;
use tabayyun_core::{Check, CheckContext, Profile, SeriesFrame, SeriesMeta};

const EXPECTED: &str = include_str!("data/checks_without_compression.json");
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

/// The existing synthetic faults the three checks are tested with, by name.
fn scenarios() -> Vec<(&'static str, SeriesFrame, Option<Profile>)> {
    let clean = base(3, 42);
    let mut flat = base(3, 42);
    inject::flatline(&mut flat, 300, 120);
    let mut frozen = base(1, 42);
    inject::flatline(&mut frozen, 0, DAY);
    let mut resting = base(7, 42);
    for v in resting.values.iter_mut() {
        *v = (*v - 50.0).max(0.0).round();
    }
    let mut long_floor = resting.clone();
    inject::set(&mut long_floor, 3 * DAY, 3 * DAY, 0.0);
    let mut interpolated = base(3, 42);
    let (a, b) = (interpolated.values[500], interpolated.values[2000]);
    for (k, v) in interpolated.values[500..2000].iter_mut().enumerate() {
        *v = a + (b - a) * k as f64 / 1500.0;
    }
    let mut rounded = base(3, 42);
    for v in rounded.values.iter_mut().skip(2 * DAY) {
        *v = (*v / 5.0).round() * 5.0;
    }
    let mut typical = base(3, 42);
    assert!(inject::typical(&mut typical, &mut Rng::new(7), 50.0));
    let mut nans = base(3, 42);
    inject::nans(&mut nans, 700, 90);
    inject::flatline(&mut nans, 2000, 400);
    let profile = Profile::compute(&clean);
    vec![
        ("clean", clean.clone(), None),
        ("clean_with_profile", clean, Some(profile.clone())),
        ("flatline", flat.clone(), None),
        ("flatline_with_profile", flat, Some(profile.clone())),
        ("frozen", frozen, None),
        ("resting_floor", resting, None),
        ("long_floor_run", long_floor, None),
        ("interpolated", interpolated.clone(), None),
        ("interpolated_with_profile", interpolated, Some(profile.clone())),
        ("rounded_day", rounded.clone(), None),
        ("rounded_day_with_profile", rounded, Some(profile.clone())),
        ("typical", typical, Some(profile)),
        ("nans_and_flatline", nans, None),
    ]
}

/// Findings and metrics of the three checks on `frame`, as JSON.
fn outputs(frame: &SeriesFrame, profile: Option<&Profile>) -> Value {
    let ctx = match profile {
        Some(p) => CheckContext::from_frame(frame).with_profile(p.clone()),
        None => CheckContext::from_frame(frame),
    };
    let checks: [(&str, Box<dyn Check>); 3] = [
        ("tby.flatline", Box::new(Flatline::default())),
        ("tby.interpolation_artifacts", Box::new(InterpolationArtifacts::default())),
        ("tby.resolution_loss", Box::new(ResolutionLoss::default())),
    ];
    let mut by_check = BTreeMap::new();
    for (id, check) in checks {
        let out = check.run(frame, &ctx).expect("the check runs");
        assert!(out.skipped.is_empty());
        by_check.insert(id, json!({"findings": out.findings, "metrics": out.metrics}));
    }
    json!(by_check)
}

fn all_outputs(compression: Option<Compression>) -> String {
    let mut by_scenario = BTreeMap::new();
    for (name, mut frame, profile) in scenarios() {
        frame.meta.compression = compression;
        by_scenario.insert(name, outputs(&frame, profile.as_ref()));
    }
    let mut text = serde_json::to_string_pretty(&by_scenario).expect("serialises");
    text.push('\n');
    text
}

#[test]
fn without_compression_the_three_checks_give_what_they_gave_before() {
    let got = all_outputs(None);
    assert!(got == EXPECTED, "the outputs differ from tests/data/checks_without_compression.json:\n{got}");
    // The scenarios do exercise the checks: each of the three reports something somewhere.
    let expected: Value = serde_json::from_str(EXPECTED).expect("valid JSON");
    let scenarios = expected.as_object().expect("an object");
    for id in ["tby.flatline", "tby.interpolation_artifacts", "tby.resolution_loss"] {
        let reports = |s: &Value| !s[id]["findings"].as_array().expect("a list").is_empty();
        assert!(scenarios.values().any(reports), "{id} has no finding in any scenario");
    }
}

#[test]
fn a_compression_that_does_not_compress_changes_nothing() {
    // No deviation above 0: an empty object, zero dead bands, CompMax alone.
    for idle in [
        Compression::default(),
        Compression { exc_dev: Some(0.0), comp_dev: Some(0.0), comp_max_ns: None },
        Compression { exc_dev: None, comp_dev: None, comp_max_ns: Some(8 * 60 * NS_PER_MIN) },
    ] {
        assert!(all_outputs(Some(idle)) == EXPECTED, "{idle:?} changed an output");
    }
}
