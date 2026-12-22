//! Spec 075, the acceptance scenario: a wellhead pressure as a PI tag with default compression
//! stores it and a client retrieves it. With the compression in the series' metadata the three
//! compression-aware checks say once each what the compression explains and still report the
//! one real freeze; without it they report the archive's texture run by run.

use tabayyun_core::checks::flatline::Flatline;
use tabayyun_core::checks::interpolation_artifacts::InterpolationArtifacts;
use tabayyun_core::checks::resolution_loss::ResolutionLoss;
use tabayyun_core::synth::{inject, Rng};
use tabayyun_core::time::{NS_PER_HOUR, NS_PER_MIN, NS_PER_SEC};
use tabayyun_core::{
    Check, CheckConfig, CheckContext, Compression, Finding, Registry, SeriesFrame, SeriesMeta, Severity,
};

const COMP_DEV: f64 = 0.2;
const COMP_MAX_NS: i64 = 8 * NS_PER_HOUR;

/// What the pressure does for a number of hours.
#[derive(Clone, Copy)]
enum Stretch {
    /// Flowing: noise well above the dead band.
    Active(f64),
    /// Steady: noise below the transmitter's resolution, so below the dead band; the reading
    /// does not change.
    Quiet(f64),
    /// A slow rise and fall of 3 bar every two hours, with little noise (whole periods, so
    /// the next stretch starts with a step).
    Drift(f64),
    /// The transmitter stops updating.
    Freeze(f64),
}

/// Three days: steady stretches of 2 to 3 h between operations, slow drifts, and one freeze
/// of 10 h (longer than CompMax).
const TIMELINE: [Stretch; 18] = [
    Stretch::Active(4.0),
    Stretch::Quiet(2.0),
    Stretch::Drift(6.0),
    Stretch::Quiet(2.0),
    Stretch::Active(4.0),
    Stretch::Quiet(3.0),
    Stretch::Drift(4.0),
    Stretch::Quiet(2.5),
    Stretch::Active(5.0),
    Stretch::Quiet(3.0),
    Stretch::Drift(6.0),
    Stretch::Quiet(2.0),
    Stretch::Freeze(10.0),
    Stretch::Active(4.0),
    Stretch::Quiet(2.0),
    Stretch::Drift(6.0),
    Stretch::Quiet(2.5),
    Stretch::Active(4.0),
];

/// The true pressure at 1 s, in bar, as a transmitter with a resolution of 0.01 reads it.
/// Each stretch starts with a step of 3 bar (a choke is moved), up and down in turn.
fn truth() -> SeriesFrame {
    let mut rng = Rng::new(75);
    let mut values: Vec<f64> = Vec::new();
    for (k, stretch) in TIMELINE.iter().enumerate() {
        let level = if k % 2 == 0 { 180.0 } else { 183.0 };
        let (hours, noise) = match *stretch {
            Stretch::Active(h) => (h, 0.5),
            Stretch::Quiet(h) => (h, 0.002),
            Stretch::Drift(h) => (h, 0.02),
            Stretch::Freeze(h) => (h, 0.0),
        };
        let seconds = (hours * 3600.0) as usize;
        values.extend((0..seconds).map(|i| {
            let bump = match stretch {
                Stretch::Drift(_) => {
                    let u = (i % 7200) as f64 / 7200.0;
                    3.0 * (1.0 - (2.0 * u - 1.0).powi(2))
                }
                _ => 0.0,
            };
            ((level + bump + noise * rng.normal()) * 100.0).round() / 100.0
        }));
    }
    let ts: Vec<i64> =
        (0..values.len() as i64).map(|i| 1_700_000_000 * NS_PER_SEC + i * NS_PER_SEC).collect();
    let meta = SeriesMeta {
        unit: Some("bar".into()),
        expected_interval_ns: Some(NS_PER_SEC),
        ..SeriesMeta::new("wellhead-pressure")
    };
    SeriesFrame::with_default_quality(meta, ts, values).expect("lengths match")
}

/// The tag as a client gets it: archived with CompDev 0.2 and CompMax 8 h, retrieved
/// interpolated at one minute.
fn retrieved() -> SeriesFrame {
    let mut f = truth();
    assert_eq!(f.len(), 72 * 3600);
    let kept = inject::compress(&mut f, COMP_DEV, COMP_MAX_NS);
    assert!(kept.len() < 72 * 3600 / 2, "{} points archived", kept.len());
    inject::interpolate(&mut f, NS_PER_MIN);
    assert_eq!(f.len(), 72 * 60);
    f
}

fn with_compression(mut f: SeriesFrame) -> SeriesFrame {
    f.meta.compression =
        Some(Compression { exc_dev: Some(0.1), comp_dev: Some(COMP_DEV), comp_max_ns: Some(COMP_MAX_NS) });
    f
}

/// The findings of the three checks, each run on its own as the registry runs them.
fn findings(f: &SeriesFrame) -> [Vec<Finding>; 3] {
    let ctx = CheckContext::from_frame(f);
    [
        Flatline::default().run(f, &ctx).expect("flatline runs").findings,
        InterpolationArtifacts::default().run(f, &ctx).expect("interpolation_artifacts runs").findings,
        ResolutionLoss::default().run(f, &ctx).expect("resolution_loss runs").findings,
    ]
}

#[test]
fn a_compressed_pressure_tag_gives_one_low_finding_per_check_and_the_real_freeze() {
    let plain = retrieved();

    // Without the metadata: the archive's texture, run by run.
    let [flatline, interpolation, resolution] = findings(&plain);
    assert_eq!(flatline.len(), 9, "{flatline:#?}");
    assert!(flatline.iter().all(|f| f.severity == Severity::High));
    // Spec 074 groups the runs that sit within `merge_gap` into episodes: more than one
    // finding, but no longer one per straight line.
    assert!(interpolation.len() > 1, "{} findings", interpolation.len());
    assert!(interpolation.iter().all(|f| f.severity == Severity::Medium));
    assert!(resolution.is_empty(), "{resolution:#?}");

    // With it: one low finding per check at most, and the freeze.
    let compressed = with_compression(plain.clone());
    let [flatline, interpolation, resolution] = findings(&compressed);
    for of_check in [&flatline, &interpolation, &resolution] {
        assert!(of_check.iter().filter(|f| f.severity == Severity::Low).count() <= 1, "{of_check:#?}");
        for f in of_check.iter().filter(|f| f.severity == Severity::Low) {
            assert_eq!(f.evidence["explained_by_compression"], true);
            assert_eq!(f.evidence["compression"]["comp_dev"], COMP_DEV);
            assert!(f.summary.contains("CompDev 0.2"), "{}", f.summary);
        }
    }
    assert_eq!(flatline.len(), 2, "{flatline:#?}");
    let stuck: Vec<&Finding> = flatline.iter().filter(|f| f.severity == Severity::High).collect();
    assert_eq!(stuck.len(), 1, "{flatline:#?}");
    // The freeze: ten hours at one value, 43 h 30 m into the series.
    let freeze_start = plain.ts[0] + (43 * NS_PER_HOUR + 30 * NS_PER_MIN);
    assert!((stuck[0].window.start - freeze_start).abs() <= NS_PER_MIN, "{:?}", stuck[0].window);
    assert!((stuck[0].window.duration() - 10 * NS_PER_HOUR).abs() <= 2 * NS_PER_MIN, "{:?}", stuck[0].window);
    assert!(stuck[0].summary.contains("longer than CompMax"), "{}", stuck[0].summary);
    assert_eq!(stuck[0].evidence["compression"]["comp_max_ns"], COMP_MAX_NS);
    let held_back = flatline.iter().find(|f| f.severity == Severity::Low).expect("the compressed finding");
    assert_eq!(
        (&held_back.evidence["rule"], &held_back.evidence["compressed_runs"]),
        (&"compressed".into(), &8.into())
    );
    assert_eq!(interpolation.len(), 1, "{interpolation:#?}");
    assert_eq!(interpolation[0].severity, Severity::Low);
    assert!(interpolation[0].evidence["linear_share"].as_f64().expect("a share") > 0.2);
    assert!(resolution.is_empty(), "{resolution:#?}");

    // The same through the registry, as a run does it (the profile is the series' own).
    let configs: Vec<CheckConfig> = Registry::default_configs();
    let of_three = |f: &SeriesFrame| {
        let ctx = CheckContext::from_frame(f).with_profile(tabayyun_core::Profile::compute(f));
        let out = Registry::run(&configs, f, &ctx).expect("the checks run");
        let count = |id: &str, low: bool| {
            out.findings.iter().filter(|f| f.check_id == id && (f.severity == Severity::Low) == low).count()
        };
        ["tby.flatline", "tby.interpolation_artifacts", "tby.resolution_loss"]
            .map(|id| (count(id, true), count(id, false)))
    };
    assert_eq!(of_three(&compressed), [(1, 1), (1, 0), (0, 0)]);
    let [(_, stuck), (_, lines), _] = of_three(&plain);
    assert_eq!(stuck, 9);
    assert!(lines > 1, "{lines}");
}
